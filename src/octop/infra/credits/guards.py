"""Runtime isolation and per-account stream slots for credit-billed users."""

from __future__ import annotations

import os
import threading
from typing import Any

from octop.infra.credits.billing import (
    PLUGIN_PREFIX,
    assert_credit_precheck,
    credit_billing_enabled,
    lookup_pricing,
)
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.utils.asyncio import offload

EXTERNAL_EVENT_ROLE = "external_event_user"

_SERVER_MARKERS = (
    "shell",
    "bash",
    "filesystem",
    "read_file",
    "write_file",
    "edit_file",
    "execute_command",
    "run_command",
    "terminal",
)
_PLUGIN_TOOLS = {
    "web_search": "web_search",
    "company_web_search": "web_search",
    "generate_image": "image",
    "generate_video": "image",
    "text_to_speech": "voice",
    "speech_to_text": "voice",
    "synthesize": "voice",
    "transcribe": "voice",
}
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
    if role != EXTERNAL_EVENT_ROLE:
        return False
    if "/terminal" in path:
        return True
    if path.rstrip("/") == "/api/agents":
        return method.upper() not in {"GET", "HEAD"}
    if path.startswith("/api/agents/"):
        return "/chat" not in path and "/threads" not in path
    return any(path.startswith(prefix) for prefix in _DENIED_PREFIXES)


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


def is_server_tool(name: str) -> bool:
    lowered = name.lower()
    return any(marker in lowered for marker in _SERVER_MARKERS)


def assert_server_tools(db: DatabasePool, user_id: int, tools: Any) -> None:
    names = _tool_names(tools)
    if not names:
        return
    with db.connect() as conn:
        if not is_external_event_user(conn, user_id):
            return
    if any(is_server_tool(name) for name in names):
        raise MossworkError(
            ErrorCode.FORBIDDEN,
            "server tool denied",
            details={"reason": "server_tool_denied"},
        )


def plugin_is_open(conn: Any, plugin: str, now: int) -> bool:
    ref = plugin if plugin.startswith(PLUGIN_PREFIX) else f"{PLUGIN_PREFIX}{plugin}"
    pricing = lookup_pricing(conn, ref, now)
    return pricing is not None and pricing.input_micro_cny_per_1m > 0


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
    if capability in {"web_search", "image", "voice"}:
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


def begin_billed_stream(db: DatabasePool, user_id: int, model_ref: str | None) -> bool:
    """Take one stream slot when credit billing is on. Caller must release it."""
    with db.connect() as conn:
        enabled = credit_billing_enabled(conn, user_id)
    if not enabled:
        return False
    assert_credit_precheck(db, user_id, model_ref=model_ref)
    acquire_stream(user_id)
    return True


async def guard_company_capability(svc: Any, capability: str) -> None:
    await offload(assert_runtime_capability, svc.services.db, svc.owner, capability)
