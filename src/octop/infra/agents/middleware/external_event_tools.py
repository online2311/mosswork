"""Block server-executed shell and filesystem tools for external event accounts."""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware import AgentMiddleware

from octop.infra.agents.middleware.token_quota import configurable_user_id
from octop.infra.credits.guards import assert_server_tools


def _tool_name(request: Any) -> str:
    call = getattr(request, "tool_call", None)
    if isinstance(call, dict):
        return str(call.get("name") or "")
    return str(getattr(call, "name", "") or "")


class ExternalEventToolMiddleware(AgentMiddleware[Any, Any]):
    """Refuse server shell / filesystem / command tools before they run."""

    def __init__(self, db: Any) -> None:
        super().__init__()
        self._db = db

    def _check(self, request: Any) -> None:
        user_id = configurable_user_id()
        name = _tool_name(request)
        if user_id is None or not name:
            return
        assert_server_tools(self._db, user_id, [{"name": name}])

    def wrap_tool_call(self, request: Any, handler: Any) -> Any:
        self._check(request)
        return handler(request)

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        self._check(request)
        return await handler(request)
