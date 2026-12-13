"""Runtime isolation and per-account stream slots for credit-billed users."""

from __future__ import annotations

import os
import threading
import uuid
from typing import Any

from octop.infra.agents.settings.tool_catalog import BUILTIN_TOOL_CATALOG
from octop.infra.backend.isolation import HOST_TOOLS, host_mcp, isolation_enabled
from octop.infra.credits.billing import (
    PLUGIN_PREFIX,
    assert_credit_precheck,
    credit_billing_enabled,
    lookup_pricing,
    min_balance_micro,
    plugin_unit_micro,
)
from octop.infra.credits.holds import place_hold, quote_model_hold
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.utils.asyncio import offload

EXTERNAL_EVENT_ROLE = "external_event_user"

# Pure conversation tools. They do not touch the control-plane filesystem or shell.
_CONVERSATION_TOOLS = frozenset({"ask_user_question", "current_time", "write_todos"})

# Workspace tools that run inside IsolatedDockerSandbox only.
# When isolation is off they must not fall back to the control-plane container.
_SANDBOX_WORKSPACE_TOOLS = frozenset(
    {
        "execute",
        "ls",
        "glob",
        "grep",
        "read_file",
        "write_file",
        "edit_file",
    }
)

# Host shell names. These are never the sandbox workspace tool (that name is execute).
_HOST_SHELL_ALIASES = frozenset({"shell", "bash", "terminal"})

# Tools the desktop client executes on the user's machine.
# Must stay equal to ReceiptMiddleware.ALLOWED in company_runtime/local.py.
# The web harness still refuses these names through assert_server_tools when
# isolation is off; this set only keeps them on the model catalog.
DESKTOP_LOCAL_TOOLS = frozenset(
    {
        "execute",
        "ls",
        "read_file",
        "write_file",
        "edit_file",
        "glob",
        "grep",
        "write_todos",
        "current_time",
        "memory_search",
        "memory_get",
        "remember",
        "search_knowledge",
        "company_generate_image",
        "company_generate_video",
        "company_synthesize_speech",
        "company_transcribe_audio",
        "company_web_search",
        "send_local_file",
        "load_company_skill",
        "company_connector_call",
    }
)
_PLUGIN_TOOLS = {
    "web_search": "web_search",
    "company_web_search": "web_search",
    "generate_image": "image",
    "generate_video": "video",
    "text_to_speech": "tts",
    "speech_to_text": "asr",
    "synthesize": "tts",
    "transcribe": "asr",
}
_EVENT_ALLOWED_PREFIXES = (
    "/api/credits",
    "/api/public/events",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/me",
    "/api/auth/refresh",
    "/api/auth/change-password",
    "/api/auth/captcha",
    "/api/auth/phone",
    "/api/i18n",
    "/api/health",
    "/api/settings/timezone",
    "/api/users/me",
    "/api/uploads",
    "/api/preferences",
    "/api/slash",
    "/api/executions",
    "/api/company-runtime",
)
_DENIED_PREFIXES = (
    "/api/admin",
    "/api/im",
    "/api/knowledge",
    "/api/filesystem",
    "/api/voice",
    "/api/plugins",
    "/api/cron",
    "/api/connectors",
    "/api/workspace",
)

_slot_lock = threading.Lock()
_slot_counts: dict[int, int] = {}


def max_concurrent_streams() -> int:
    raw = os.environ.get("MOSSWORK_CREDIT_MAX_CONCURRENT_STREAMS", "3")
    try:
        value = int(raw)
    except ValueError:
        return 3
    return min(3, max(2, value))


def user_role(conn: Any, user_id: int) -> str:
    row = conn.execute("SELECT role FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        return ""
    return str(row["role"])


def is_external_event_user(conn: Any, user_id: int) -> bool:
    return user_role(conn, user_id) == EXTERNAL_EVENT_ROLE


def external_event_http_denied(role: str, path: str, method: str = "GET") -> bool:
    """Allow chat, event claim, and the user wallet. Deny admin and other control routes."""
    if role != EXTERNAL_EVENT_ROLE:
        return False
    normalized = path.split("?", 1)[0]
    if normalized.startswith("/api/admin") or "/terminal" in normalized:
        return True
    if normalized.rstrip("/") == "/api/agents":
        return method.upper() not in {"GET", "HEAD"}
    if normalized.startswith("/api/agents/"):
        return "/chat" not in normalized and "/threads" not in normalized
    if any(normalized.startswith(prefix) for prefix in _EVENT_ALLOWED_PREFIXES):
        return False
    if any(normalized.startswith(prefix) for prefix in _DENIED_PREFIXES):
        return True
    return True


def _tool_names(tools: Any) -> list[str]:
    if not isinstance(tools, list):
        return []
    names: list[str] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function")
        raw = tool.get("name")
        if raw is None and isinstance(function, dict):
            raw = function.get("name")
        if isinstance(raw, str) and raw.strip():
            names.append(raw.strip())
    return names


def event_tool_base(name: str) -> str:
    raw = name.strip().lower()
    for separator in ("/", ".", ":"):
        if separator in raw:
            raw = raw.rsplit(separator, 1)[-1]
    return raw


def is_event_tool_allowed(name: str, *, isolated: bool | None = None) -> bool:
    """Fail closed. Sandbox workspace tools are allowed only when isolation is on.

    ``HOST_TOOLS`` and host shell aliases stay denied either way: they run in the
    control-plane process, not in ``IsolatedDockerSandbox``.
    """
    base = event_tool_base(name)
    if not base or base in HOST_TOOLS or base in _HOST_SHELL_ALIASES:
        return False
    if base in _CONVERSATION_TOOLS:
        return True
    sandbox = isolation_enabled() if isolated is None else isolated
    return sandbox and base in _SANDBOX_WORKSPACE_TOOLS


def is_server_tool(name: str) -> bool:
    """True when an external event account must not run this tool."""
    base = event_tool_base(name)
    return bool(base) and not is_event_tool_allowed(name)


def event_registration_denylist() -> frozenset[str]:
    """Builtin names to hide when an external event account's tools are registered."""
    denied = {entry.name for entry in BUILTIN_TOOL_CATALOG if not is_event_tool_allowed(entry.name)}
    return frozenset(denied | HOST_TOOLS | _HOST_SHELL_ALIASES)


def visible_event_tools(db: DatabasePool, user_id: int, tools: Any) -> list[Any]:
    """Filter the catalog the desktop client asked the model to see.

    External event accounts keep desktop-local tools (they run on the client)
    and conversation tools. Host tools and host stdio MCP stay off the catalog.
    Other roles keep the original list. This does not authorize server execution.
    """
    if not isinstance(tools, list):
        return []
    with db.connect() as conn:
        external = is_external_event_user(conn, user_id)
    if not external:
        return list(tools)
    visible: list[Any] = []
    for tool in tools:
        if host_mcp(tool):
            continue
        label = _tool_label(tool)
        if label in HOST_TOOLS or label in _HOST_SHELL_ALIASES:
            continue
        if label in DESKTOP_LOCAL_TOOLS or is_event_tool_allowed(label):
            visible.append(tool)
    return visible


def _tool_label(tool: Any) -> str:
    if isinstance(tool, dict):
        names = _tool_names([tool])
        return names[0] if names else ""
    return str(getattr(tool, "name", "") or "")


def assert_server_tools(db: DatabasePool, user_id: int, tools: Any) -> None:
    names = _tool_names(tools)
    if not names:
        return
    with db.connect() as conn:
        if not is_external_event_user(conn, user_id):
            return
    denied = [name for name in names if is_server_tool(name)]
    if denied:
        raise MossworkError(
            ErrorCode.FORBIDDEN,
            "server tool denied",
            details={"reason": "server_tool_denied", "tools": denied},
        )


def plugin_is_open(conn: Any, plugin: str, now: int) -> bool:
    names = [plugin]
    if plugin in {"asr", "tts", "voice"}:
        names = ["asr", "tts", "voice"]
    for name in names:
        ref = name if str(name).startswith(PLUGIN_PREFIX) else f"{PLUGIN_PREFIX}{name}"
        pricing = lookup_pricing(conn, ref, now)
        if pricing is not None and plugin_unit_micro(pricing) > 0:
            return True
    return False


def assert_plugin_allowed(db: DatabasePool, user_id: int, plugin: str) -> None:
    """External event users cannot call non-token plugins until a per-call price exists."""
    with db.connect() as conn:
        if not is_external_event_user(conn, user_id):
            return
        if plugin_is_open(conn, plugin, now_ts()):
            return
    raise MossworkError(
        ErrorCode.FORBIDDEN,
        "plugin disabled",
        details={"reason": "plugin_disabled", "plugin": plugin},
    )


def assert_runtime_capability(db: DatabasePool, user_id: int, capability: str) -> None:
    if capability in {"server_tool", "knowledge", "connector"}:
        with db.connect() as conn:
            external = is_external_event_user(conn, user_id)
        if external:
            raise MossworkError(
                ErrorCode.FORBIDDEN,
                "server tool denied",
                details={"reason": "server_tool_denied", "capability": capability},
            )
        return
    if capability in {"web_search", "image", "video", "voice", "asr", "tts"}:
        assert_plugin_allowed(db, user_id, capability)


def acquire_stream(user_id: int) -> None:
    limit = max_concurrent_streams()
    with _slot_lock:
        current = _slot_counts.get(user_id, 0)
        if current >= limit:
            raise MossworkError(
                ErrorCode.CREDIT_STREAM_LIMIT,
                "too many concurrent streams",
                details={"limit": limit},
            )
        _slot_counts[user_id] = current + 1


def release_stream(user_id: int) -> None:
    with _slot_lock:
        current = _slot_counts.get(user_id, 0)
        if current <= 1:
            _slot_counts.pop(user_id, None)
        else:
            _slot_counts[user_id] = current - 1


def reset_streams() -> None:
    with _slot_lock:
        _slot_counts.clear()


def begin_billed_stream(
    db: DatabasePool,
    user_id: int,
    model_ref: str | None,
    turn_key: str | None = None,
    *,
    prompt_tokens: int = 0,
    max_output_tokens: int = 0,
    request_id: str | None = None,
) -> int | None:
    """Reserve one model call. Returns the hold id, or None when billing is off."""
    with db.connect() as conn:
        enabled = credit_billing_enabled(conn, user_id)
        pricing = lookup_pricing(conn, model_ref, now_ts()) if model_ref else None
    if not enabled:
        return None
    assert_credit_precheck(db, user_id, model_ref=model_ref)
    amount = min_balance_micro()
    pricing_id = None
    if pricing is not None:
        amount = quote_model_hold(pricing, prompt_tokens, max_output_tokens)
        pricing_id = pricing.id
    return place_hold(
        db,
        user_id=user_id,
        request_id=request_id or uuid.uuid4().hex,
        kind="model",
        model_ref=model_ref or "unknown",
        amount=amount,
        turn_key=turn_key,
        pricing_id=pricing_id,
        max_slots=max_concurrent_streams(),
    )


async def guard_company_capability(svc: Any, capability: str) -> None:
    await offload(assert_runtime_capability, svc.services.db, svc.owner, capability)
