"""Scoped company runtime transport. Never authenticated by browser cookies."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import AsyncIterator
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from octop.api.deps import get_server
from octop.infra.company_runtime import (
    CHECKPOINT_FORMAT,
    PROTOCOL_VERSION,
    SNAPSHOT_PROTOCOL_HEADER,
)
from octop.infra.company_runtime.connector_broker import ConnectorBroker
from octop.infra.company_runtime.service import (
    CompanyRuntimeService,
    authenticate_company_device,
    denied,
    model_failure,
)
from octop.infra.company_runtime.skill_services import SkillRequest, call_task_service, task_grants
from octop.infra.connectors.service import ConnectorService
from octop.infra.credentials.broker import ScriptGrant, ServiceReply
from octop.infra.credits.guards import guard_company_capability
from octop.infra.credits.holds import (
    assert_video_units,
    begin_plugin_hold,
    release_hold,
    settle_hold,
)
from octop.infra.db.repos.company_runtime import RuntimeConflict
from octop.infra.error_diagnostics import log_exception
from octop.infra.utils.asyncio import offload
from octop.infra.utils.error_context import error_scope, request_id
from octop.infra.utils.stream_timeout import StreamTimeout, bounded_stream

router = APIRouter(prefix="/company-runtime")
logger = logging.getLogger(__name__)
ID = r"^[A-Za-z0-9_-]{1,128}$"
_SAFE_MODEL_FAILURE_CODES = frozenset(
    {
        "company_model_failed",
        "company_model_timeout",
        "company_model_connection_lost",
        "company_model_context_overflow",
        "company_model_empty_response",
        "company_model_output_truncated",
    }
)


class Document(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Capabilities(Document):
    protocol_version: int = PROTOCOL_VERSION
    checkpoint_format: str = CHECKPOINT_FORMAT
    execution: str = "desktop"
    task_features: list[str] = ["connector_tools", "skill_services"]
    features: list[str] = [
        "model_stream",
        "remote_checkpoints",
        "checkpoint_batches",
        "memory",
        "knowledge",
        "events",
    ]


async def service(request: Request, server: Any = Depends(get_server)) -> CompanyRuntimeService:
    if not server.services.config.company_runtime_enabled:
        raise denied("company_runtime_disabled", 404)
    identity = await offload(
        authenticate_company_device,
        server.services,
        request.headers.get("x-mosswork-device-credential", ""),
        request.headers.get("origin"),
    )
    return CompanyRuntimeService(server, identity)


@router.get(
    "/capabilities",
    response_model=Capabilities,
    summary="Negotiate company desktop runtime capabilities",
)
async def capabilities(
    svc: CompanyRuntimeService = Depends(service),
    snapshot_protocol: str | None = Header(default=None, alias=SNAPSHOT_PROTOCOL_HEADER),
) -> Capabilities:
    del svc
    if snapshot_protocol is not None and snapshot_protocol != str(PROTOCOL_VERSION):
        raise denied("company_protocol_incompatible")
    return Capabilities()


class StartTask(Document):
    task_id: str = Field(pattern=ID)
    thread_id: str = Field(pattern=ID)
    agent_id: str = Field(pattern=ID)
    text: str = Field(min_length=1, max_length=1000000)
    edit_message_id: str | None = Field(default=None, max_length=256)
    model: str | None = None
    reasoning_mode: Literal["auto", "enabled", "disabled"] | None = None
    reasoning_effort: str | None = Field(default=None, max_length=64)
    conversation_mode: Literal["ask", "plan", "craft"] | None = None
    hitl_policy: dict[str, Any] | None = None
    knowledge_base_ids: list[str] = Field(default_factory=list, max_length=100)
    installation_token: str = Field(min_length=32, max_length=256)
    recovery_token: str = Field(min_length=32, max_length=256)
    mcp_servers: list[str] = Field(default_factory=list, max_length=100)


class TaskStarted(Document):
    task_id: str
    status: str
    expert: dict[str, Any]
    project_name: str


@router.post(
    "/tasks",
    response_model=TaskStarted,
    summary="Acquire a single desktop execution for an empty or local thread",
)
async def start(
    body: StartTask,
    svc: CompanyRuntimeService = Depends(service),
    snapshot_protocol: str | None = Header(default=None, alias=SNAPSHOT_PROTOCOL_HEADER),
) -> Any:
    return await svc.start(body.model_dump(), snapshot_protocol=snapshot_protocol)


def _connector_broker(svc: CompanyRuntimeService) -> ConnectorBroker:
    cache = getattr(svc.server, "_company_connector_broker_cache", None)
    if cache is None:
        cache = {}
        svc.server._company_connector_broker_cache = cache
    return ConnectorBroker(
        credential_dialog=getattr(getattr(svc.server, "credential_broker", None), "dialog", None),
        service=ConnectorService(
            repo=svc.services.repos.connector_repo,
            secret_repo=svc.services.secret_repo,
            settings_repo=svc.services.settings_repo,
            config=svc.services.config,
        ),
        audit_repo=svc.services.audit_repo,
        owner=svc.owner,
        actor=str(svc.identity.get("owner_username") or svc.owner),
        cache=cache,
    )


class ConnectorCall(Document):
    server_name: str = Field(min_length=1, max_length=256)
    tool_name: str = Field(min_length=1, max_length=256)
    arguments: dict[str, Any] = Field(default_factory=dict)
    tool_call_id: str = Field(min_length=1, max_length=256)
    idempotency_key: str = Field(min_length=1, max_length=512)
    confirmed: bool = False


@router.get(
    "/tasks/{task_id}/skill-services/{slug}",
    response_model=list[ScriptGrant],
    summary="List external services granted to a desktop task skill",
)
async def skill_services(
    task_id: str, slug: str, svc: CompanyRuntimeService = Depends(service)
) -> list[ScriptGrant]:
    _, grants = await task_grants(svc, task_id, slug)
    return grants


@router.post(
    "/tasks/{task_id}/skill-services/{slug}",
    response_model=ServiceReply,
    summary="Call one bound service for a desktop skill",
    description="Rechecks the device, running task, granted skill and live credential policy. The reply carries the upstream HTTP status.",
)
async def skill_service_call(
    task_id: str, slug: str, body: SkillRequest, svc: CompanyRuntimeService = Depends(service)
) -> ServiceReply:
    return await call_task_service(svc, task_id, slug, body)


@router.get(
    "/tasks/{task_id}/connectors/tools",
    response_model=list[dict[str, Any]],
    summary="List the selected desktop task connector tools",
    description="Returns tool schemas and availability reasons without returning connector credentials.",
)
async def connector_tools(
    task_id: str,
    servers: str | None = Query(default=None, description="Comma-separated MCP server names."),
    svc: CompanyRuntimeService = Depends(service),
) -> Any:
    task = await svc.task(task_id)
    names = (
        None if servers is None else [item.strip() for item in servers.split(",") if item.strip()]
    )
    return await _connector_broker(svc).list_task_tools(task, names)


@router.post(
    "/tasks/{task_id}/connectors/call",
    response_model=dict[str, Any],
    summary="Call one selected desktop task connector tool",
    description="Executes a connector tool under task ownership, side-effect policy, idempotency and audit checks.",
)
async def connector_call(
    task_id: str,
    body: ConnectorCall,
    svc: CompanyRuntimeService = Depends(service),
) -> Any:
    await guard_company_capability(svc, "connector")
    task = await svc.task(task_id, active=True)
    return await _connector_broker(svc).call_tool(
        task,
        server_name=body.server_name,
        tool_name=body.tool_name,
        arguments=body.arguments,
        tool_call_id=body.tool_call_id,
        idempotency_key=body.idempotency_key,
        confirmed=body.confirmed,
    )


class TaskStatus(Document):
    task_id: str
    thread_id: str
    status: str
    updated_at: int


@router.get(
    "/tasks/{task_id}",
    response_model=TaskStatus,
    summary="Read authoritative cancellation and task status",
)
async def status(task_id: str, svc: CompanyRuntimeService = Depends(service)) -> Any:
    task = await svc.task(task_id)
    return {k: task[k] for k in TaskStatus.model_fields}


class Transition(Document):
    status: Literal["completed", "failed", "cancelled", "unknown", "cancel_requested"]


@router.post(
    "/tasks/{task_id}/status",
    response_model=Transition,
    summary="Finish or cancel a desktop execution without replay",
)
async def transition(
    task_id: str, body: Transition, svc: CompanyRuntimeService = Depends(service)
) -> Transition:
    await svc.task(task_id)
    try:
        await offload(svc.repo.transition, task_id, body.status)
    except RuntimeConflict as exc:
        raise denied(str(exc)) from exc
    _connector_broker(svc).clear_task(task_id)
    return body


class Event(Document):
    event_id: str = Field(pattern=ID)
    seq: int = Field(ge=1)
    payload: dict[str, Any]


@router.post(
    "/tasks/{task_id}/events",
    response_model=dict[str, Any],
    summary="Append an ordered idempotent execution event and project messages",
)
async def event(task_id: str, body: Event, svc: CompanyRuntimeService = Depends(service)) -> Any:
    return await svc.event(task_id, body.model_dump())


@router.get(
    "/tasks/{task_id}/events",
    response_model=list[dict[str, Any]],
    summary="Reconcile acknowledged events after reconnect",
)
async def events(
    task_id: str, after: int = 0, svc: CompanyRuntimeService = Depends(service)
) -> Any:
    await svc.task(task_id)
    return await offload(svc.repo.events, task_id, after)


class CheckpointRequest(Document):
    namespace: str = Field(default="", max_length=512)
    checkpoint_id: str | None = Field(default=None, max_length=128)
    payload: dict[str, Any] | None = None
    task_key: str = Field(default="", max_length=256)
    writes: list[dict[str, Any]] = Field(default_factory=list, max_length=1000)


class CheckpointOperation(CheckpointRequest):
    action: Literal["put", "writes"]


class CheckpointBatch(Document):
    operations: list[CheckpointOperation] = Field(min_length=1, max_length=64)


@router.post(
    "/tasks/{task_id}/checkpoint-batch",
    response_model=dict[str, int],
    summary="Synchronize durable desktop checkpoints without running tools",
    description="Accepts ordered, idempotent graph writes from the owning device. Recovery may deliver writes for an unknown task; finished tasks reject new writes.",
)
async def checkpoint_batch(
    task_id: str, body: CheckpointBatch, svc: CompanyRuntimeService = Depends(service)
) -> Any:
    return await svc.checkpoints(task_id, [item.model_dump() for item in body.operations])


@router.post(
    "/tasks/{task_id}/checkpoint/{action}",
    response_model=dict[str, Any] | None,
    summary="Read or persist an opaque scoped LangGraph checkpoint",
)
async def checkpoint(
    task_id: str,
    action: Literal["get", "put", "writes"],
    body: CheckpointRequest,
    svc: CompanyRuntimeService = Depends(service),
) -> Any:
    task = await svc.task(task_id, active=action != "get")
    args = (task["thread_id"], body.namespace, body.checkpoint_id)
    if action == "get":
        return await offload(svc.repo.checkpoint, *args)
    if not body.checkpoint_id:
        raise denied("checkpoint_id_required", 422)
    try:
        if action == "put":
            if body.payload is None:
                raise denied("checkpoint_payload_required", 422)
            await offload(svc.repo.put_checkpoint, *args, body.payload)
        else:
            if any(
                set(w) != {"idx", "value"} or not isinstance(w["idx"], int) for w in body.writes
            ):
                raise denied("invalid_checkpoint_writes", 422)
            await offload(svc.repo.put_writes, *args, body.task_key, body.writes)
    except RuntimeConflict as exc:
        raise denied(str(exc)) from exc
    return {"saved": True}


class ModelRequest(Document):
    model: str = Field(max_length=512)
    messages: list[dict[str, Any]] = Field(max_length=10000)
    tools: list[dict[str, Any]] = Field(default_factory=list, max_length=200)


@router.post(
    "/tasks/{task_id}/model",
    response_class=StreamingResponse,
    summary="Stream company model output; supplier credentials remain server-side",
)
async def model(
    task_id: str, body: ModelRequest, svc: CompanyRuntimeService = Depends(service)
) -> StreamingResponse:
    task = await svc.task(task_id, active=True)

    async def stream() -> AsyncIterator[str]:
        with error_scope(task=task_id, thread=task.get("thread_id")):
            async for chunk in stream_task():
                yield chunk

    async def stream_task() -> AsyncIterator[str]:
        emitted = False
        try:
            async for chunk in bounded_stream(
                svc.model(task_id, body.model_dump()),
                stage="model.server",
                first=210,
                idle=120,
            ):
                emitted = True
                yield chunk
        except Exception as exc:
            failure = model_failure(exc)
            log_exception(logger, f"Company model stream failed emitted={emitted}", exc)
            if identifier := request_id.get():
                failure["request_id"] = identifier
            if isinstance(exc, StreamTimeout):
                failure.update(stage=exc.stage, timeout_seconds=exc.seconds)
            elif failure["error"] in ("company_model_timeout", "company_model_connection_lost"):
                failure["stage"] = "model.provider.idle" if emitted else "model.provider.first_byte"
            failure_code = failure["error"]
            if not isinstance(failure_code, str) or not (
                failure_code in _SAFE_MODEL_FAILURE_CODES
                or (
                    failure_code.startswith("company_model_http_")
                    and failure_code.removeprefix("company_model_http_").isdigit()
                )
            ):
                failure_code = "unclassified"
            status = getattr(getattr(exc, "response", None), "status_code", None)
            status = status if status is not None else getattr(exc, "status_code", None)
            logger.warning(
                "Company model stream failed task=%s code=%s exception=%s status=%s emitted=%s",
                task_id,
                failure_code,
                type(exc).__name__,
                status,
                emitted,
            )
            yield json.dumps(failure) + "\n"

    return StreamingResponse(
        stream(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store"}
    )


class MemoryRequest(Document):
    query: str = Field(default="", max_length=10000)
    max_results: int = Field(default=5, ge=1, le=20)
    path: str = Field(default="", max_length=512)
    assertion: str = Field(default="", max_length=10000)
    operation_id: str = Field(default="", max_length=128)


@router.post(
    "/tasks/{task_id}/memory/{action}",
    response_model=dict[str, Any],
    summary="Recall or update the employee expert's company memory",
)
async def memory(
    task_id: str,
    action: Literal["search", "get", "remember", "recall"],
    body: MemoryRequest,
    svc: CompanyRuntimeService = Depends(service),
) -> Any:
    if action == "remember" and (not body.operation_id or not body.assertion.strip()):
        raise denied("memory_operation_required", 422)
    return await svc.memory(task_id, action, body.model_dump())


class KnowledgeRequest(Document):
    query: str = Field(min_length=1, max_length=10000)
    k: int = Field(default=8, ge=1, le=20)


@router.post(
    "/tasks/{task_id}/knowledge",
    response_model=dict[str, str],
    summary="Search selected company knowledge bases under employee permissions",
)
async def knowledge(
    task_id: str, body: KnowledgeRequest, svc: CompanyRuntimeService = Depends(service)
) -> Any:
    await guard_company_capability(svc, "knowledge")
    return {"content": await svc.knowledge(task_id, body.model_dump())}


class ImageRequest(Document):
    operation_id: str = Field(pattern=ID)
    prompt: str = Field(min_length=1, max_length=20000)
    size: str | None = Field(default=None, max_length=32)
    reference_images: list[str] = Field(default_factory=list, max_length=4)


class VideoRequest(Document):
    operation_id: str = Field(pattern=ID)
    prompt: str = Field(min_length=1, max_length=20000)
    first_frame: str | None = None
    last_frame: str | None = None
    reference_images: list[str] = Field(default_factory=list, max_length=4)
    duration: int = Field(default=5, ge=1, le=30)
    aspect_ratio: str = Field(default="16:9", max_length=16)
    resolution: str = Field(default="720p", max_length=16)
    generate_audio: bool = False


class SpeechRequest(Document):
    operation_id: str = Field(pattern=ID)
    text: str = Field(min_length=1, max_length=8000)
    voice_id: str | None = Field(default=None, max_length=128)
    speed: float = Field(default=1, ge=0.5, le=2)


class TranscribeRequest(Document):
    audio_base64: str = Field(min_length=1, max_length=35 * 1024 * 1024)
    media_type: str = Field(pattern=r"^audio/[a-zA-Z0-9.+-]+$", max_length=100)
    language: str = Field(default="zh-CN", max_length=32)


class WebSearchRequest(Document):
    query: str = Field(min_length=1, max_length=4000)


@router.post(
    "/tasks/{task_id}/speech", summary="Synthesize speech once with the assigned company service"
)
async def synthesize_speech(
    task_id: str, body: SpeechRequest, svc: CompanyRuntimeService = Depends(service)
) -> Any:
    from octop.infra.company_runtime.company_tools import synthesize

    return await synthesize(svc, task_id, body.model_dump())


@router.post(
    "/tasks/{task_id}/transcribe", summary="Transcribe an employee-selected local audio file"
)
async def transcribe_audio(
    task_id: str, body: TranscribeRequest, svc: CompanyRuntimeService = Depends(service)
) -> Any:
    from octop.infra.company_runtime.company_tools import transcribe

    return await transcribe(svc, task_id, body.model_dump())


@router.post(
    "/tasks/{task_id}/search", summary="Search the web using an assigned company search service"
)
async def web_search(
    task_id: str, body: WebSearchRequest, svc: CompanyRuntimeService = Depends(service)
) -> Any:
    from octop.infra.company_runtime.company_tools import search

    return await search(svc, task_id, body.model_dump())


@router.post("/tasks/{task_id}/videos", summary="Generate a video once using company configuration")
async def generate_video(
    task_id: str, body: VideoRequest, svc: CompanyRuntimeService = Depends(service)
) -> Any:
    from octop.infra.company_runtime.media import generate

    await guard_company_capability(svc, "video")
    seconds = assert_video_units(body.duration if hasattr(body, "duration") else None)
    hold_id = await offload(begin_plugin_hold, svc.services.db, svc.owner, "video", seconds)
    try:
        result = await generate(svc, task_id, body.model_dump(), kind="video")
    except Exception:
        if hold_id is not None:
            await offload(release_hold, svc.services.db, hold_id)
        raise
    if hold_id is not None:
        actual = int(result.get("duration") or seconds) if isinstance(result, dict) else seconds
        await offload(settle_hold, svc.services.db, hold_id, {"units": actual})
    return result


@router.post(
    "/tasks/{task_id}/images",
    response_model=dict[str, Any],
    summary="Generate an image once using company configuration",
)
async def generate_image(
    task_id: str, body: ImageRequest, svc: CompanyRuntimeService = Depends(service)
) -> Any:
    from octop.infra.company_runtime.media import generate

    await guard_company_capability(svc, "image")
    hold_id = await offload(begin_plugin_hold, svc.services.db, svc.owner, "image", 1)
    try:
        result = await generate(svc, task_id, body.model_dump())
    except Exception:
        if hold_id is not None:
            await offload(release_hold, svc.services.db, hold_id)
        raise
    if hold_id is not None:
        await offload(settle_hold, svc.services.db, hold_id, {"units": 1})
    return result


@router.get(
    "/tasks/{task_id}/images/{operation}/{file_id}",
    summary="Download an owned generated output with a SHA-256 checksum",
)
@router.get(
    "/tasks/{task_id}/videos/{operation}/{file_id}", summary="Download an owned generated video"
)
@router.get(
    "/tasks/{task_id}/speech/{operation}/{file_id}", summary="Download owned synthesized speech"
)
async def image_file(
    task_id: str, operation: str, file_id: str, svc: CompanyRuntimeService = Depends(service)
) -> Any:
    from fastapi.responses import Response

    from octop.infra.company_runtime.media import download

    data, media_type = await download(svc, task_id, operation, file_id)
    return Response(
        data,
        media_type=media_type,
        headers={"X-Content-SHA256": hashlib.sha256(data).hexdigest(), "Cache-Control": "no-store"},
    )


class RecoveryRequest(Document):
    installation_token: str = Field(min_length=32, max_length=256)
    recovery_token: str = Field(min_length=32, max_length=256)


@router.post(
    "/tasks/{task_id}/recover",
    response_model=TaskStatus,
    summary="Reconcile owned receipts after login without resuming side effects",
)
async def recover(
    task_id: str, body: RecoveryRequest, svc: CompanyRuntimeService = Depends(service)
) -> Any:
    try:
        task = await offload(
            svc.repo.recover,
            task_id,
            owner=svc.owner,
            device_id=svc.identity["device_id"],
            installation_hash=hashlib.sha256(body.installation_token.encode()).hexdigest(),
            recovery_hash=hashlib.sha256(body.recovery_token.encode()).hexdigest(),
        )
    except RuntimeConflict as exc:
        raise denied(str(exc), 404 if str(exc) == "task_not_found" else 409) from exc
    return {key: task[key] for key in TaskStatus.model_fields}


@router.get(
    "/tasks/{task_id}/skills/{digest}",
    summary="Download one immutable asset from this task's granted skill version",
)
async def skill_asset(
    task_id: str, digest: str, svc: CompanyRuntimeService = Depends(service)
) -> Any:
    from fastapi.responses import Response

    task = await svc.task(task_id, active=True)
    assets = json.loads(task["expert_json"])["skills"]
    if not any(item["sha256"] == digest for item in assets):
        raise denied("skill_not_granted", 403)
    from octop.infra.company_runtime.skills import read_asset

    try:
        data = await offload(read_asset, svc.services.paths.root / "company-runtime-skills", digest)
    except ValueError as exc:
        raise denied("skill_checksum_mismatch", 409) from exc
    return Response(
        data,
        media_type="application/octet-stream",
        headers={"X-Content-SHA256": digest, "Cache-Control": "private, immutable"},
    )


class CreateThread(Document):
    execution_mode: Literal["local"] = "local"
    agent_id: str = Field(pattern=ID)
    title: str = Field(default="", max_length=200)


@router.post(
    "/threads",
    response_model=dict[str, str],
    summary="Create an employee-owned conversation for local execution",
)
async def create_thread(
    body: CreateThread,
    request_id: UUID | None = Query(
        None, description="Reuse this UUID when retrying the same creation."
    ),
    svc: CompanyRuntimeService = Depends(service),
) -> dict[str, str]:
    return await svc.create_thread(body.agent_id, body.title, request_id)
