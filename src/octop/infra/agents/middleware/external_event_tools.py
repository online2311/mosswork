"""Block control-plane tools for external event accounts.

Sandbox workspace tools stay available only when ``MOSSWORK_AGENT_ISOLATION=docker``.
Host tools never run in that sandbox and stay denied.
"""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware import AgentMiddleware

from octop.infra.agents.middleware.token_quota import configurable_user_id
from octop.infra.credits.guards import (
    assert_server_tools,
    is_event_tool_allowed,
    is_external_event_user,
)


def _catalog_name(tool: Any) -> str:
    if isinstance(tool, dict):
        function = tool.get("function")
        raw = tool.get("name")
        if raw is None and isinstance(function, dict):
            raw = function.get("name")
        return str(raw or "")
    return str(getattr(tool, "name", "") or "")


def _tool_name(request: Any) -> str:
    call = getattr(request, "tool_call", None)
    if isinstance(call, dict):
        return str(call.get("name") or "")
    return str(getattr(call, "name", "") or "")


class ExternalEventToolMiddleware(AgentMiddleware[Any, Any]):
    """Hide and refuse tools an external event account must not run."""

    def __init__(self, db: Any) -> None:
        super().__init__()
        self._db = db

    def _check(self, request: Any) -> None:
        user_id = configurable_user_id()
        name = _tool_name(request)
        if user_id is None or not name:
            return
        assert_server_tools(self._db, user_id, [{"name": name}])

    def _narrow(self, request: Any) -> Any:
        user_id = configurable_user_id()
        tools = getattr(request, "tools", None)
        if user_id is None or not tools:
            return request
        with self._db.connect() as conn:
            external = is_external_event_user(conn, user_id)
        if not external:
            return request
        allowed = [tool for tool in tools if is_event_tool_allowed(_catalog_name(tool))]
        if len(allowed) == len(list(tools)):
            return request
        return request.override(tools=allowed)

    def wrap_model_call(self, request: Any, handler: Any) -> Any:
        return handler(self._narrow(request))

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        return await handler(self._narrow(request))

    def wrap_tool_call(self, request: Any, handler: Any) -> Any:
        self._check(request)
        return handler(request)

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        self._check(request)
        return await handler(request)
