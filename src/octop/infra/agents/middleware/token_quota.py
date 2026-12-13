"""Reject agent turns when the acting user has exhausted their token quota."""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langgraph.config import get_config
from moss_harness.middleware.runtime import runtime_config

from octop.infra.credits.guards import begin_billed_stream, release_stream
from octop.infra.users.resource_policy import (
    assert_credit_precheck_available,
    assert_token_quota_available,
)


def _request_model_ref(request: Any, configured: object) -> str | None:
    """Prefer the priced catalog ref, then the bound chat model's id."""
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    model = getattr(request, "model", None)
    raw = getattr(model, "model_name", None) or getattr(model, "model", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def configurable_user_id() -> int | None:
    try:
        configurable = dict(get_config().get("configurable") or {})
    except RuntimeError:
        return None
    raw = configurable.get("user")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    return None


class TokenQuotaMiddleware(AgentMiddleware[Any, Any]):
    """Check the acting user's lifetime token total before an agent turn."""

    def __init__(self, *, policy_repo: Any, usage_repo: Any) -> None:
        super().__init__()
        self._policies = policy_repo
        self._usage = usage_repo

    def _enforce(self) -> None:
        user_id = configurable_user_id()
        if user_id is not None:
            assert_token_quota_available(self._policies, self._usage, user_id)
            assert_credit_precheck_available(self._policies, user_id, None)

    def before_agent(self, state: Any, runtime: Any) -> None:
        del state, runtime
        self._enforce()

    async def abefore_agent(self, state: Any, runtime: Any) -> None:
        del state, runtime
        self._enforce()

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        """Re-check balance and hold one stream slot for every model round."""
        configurable = runtime_config(request).get("configurable") or {}
        user_id = configurable_user_id()
        held = False
        db = getattr(self._policies, "_db", None)
        if user_id is not None and db is not None:
            assert_token_quota_available(self._policies, self._usage, user_id)
            held = begin_billed_stream(
                db,
                user_id,
                _request_model_ref(request, configurable.get("model")),
            )
        try:
            return await handler(request)
        finally:
            if held and user_id is not None:
                release_stream(user_id)


__all__ = ["TokenQuotaMiddleware", "configurable_user_id"]
