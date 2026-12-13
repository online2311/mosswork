"""Reject agent turns when the acting user has exhausted their token quota."""

from __future__ import annotations

import json
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langgraph.config import get_config
from moss_harness.middleware.runtime import runtime_config
from moss_harness.usage import normalize_usage_metadata

from octop.infra.credits.guards import begin_billed_stream
from octop.infra.credits.holds import mark_settlement_failed, release_hold, settle_hold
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


def _chunk_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    content = getattr(value, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                parts.append(str(part.get("text") or ""))
        return "".join(parts)
    return str(value)


def _estimate_request_tokens(request: Any) -> tuple[int, int]:
    """Rough prompt size and the caller's max output, used only to size a hold."""
    messages = getattr(request, "messages", None) or []
    chunks: list[str] = [_chunk_text(message) for message in messages]
    system = getattr(request, "system_message", None)
    if system is None:
        system = getattr(request, "system_prompt", None)
    chunks.append(_chunk_text(system))
    tools = getattr(request, "tools", None) or []
    for tool in tools:
        schema = getattr(tool, "args_schema", None)
        if schema is None:
            schema = tool
        try:
            chunks.append(json.dumps(schema, default=str, ensure_ascii=False))
        except TypeError:
            chunks.append(str(schema))
    prompt_tokens = max(1, len("".join(chunks)) // 4)
    settings = getattr(request, "model_settings", None) or {}
    if not isinstance(settings, dict):
        settings = {}
    raw_output = settings.get("max_tokens") or settings.get("max_completion_tokens") or 1024
    try:
        max_output = max(1, int(raw_output))
    except (TypeError, ValueError):
        max_output = 1024
    return prompt_tokens, max_output


def _usage_from_model_response(response: Any) -> dict[str, int] | None:
    """Read token usage from a harness or LangChain model result. Missing usage is not zero."""
    raw = getattr(response, "usage_metadata", None)
    if raw is None and isinstance(response, dict):
        raw = response.get("usage_metadata")
    if raw is None:
        wrapped = getattr(response, "result", None) or getattr(response, "message", None)
        raw = getattr(wrapped, "usage_metadata", None)
    if not isinstance(raw, dict) or not raw:
        return None
    normalized = normalize_usage_metadata(raw)
    if not any(
        normalized.get(key)
        for key in (
            "uncached_input_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "output_tokens",
            "input_tokens",
        )
    ):
        return None
    return {
        "uncached_input_tokens": int(normalized["uncached_input_tokens"]),
        "cache_read_tokens": int(normalized["cache_read_tokens"]),
        "cache_write_tokens": int(normalized["cache_write_tokens"]),
        "output_tokens": int(normalized["output_tokens"]),
    }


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
        hold_id: int | None = None
        db = getattr(self._policies, "_db", None)
        model_ref = _request_model_ref(request, configurable.get("model"))
        turn_key = configurable.get("turn_key")
        prompt_tokens, max_output_tokens = _estimate_request_tokens(request)
        if user_id is not None and db is not None:
            assert_token_quota_available(self._policies, self._usage, user_id)
            hold_id = begin_billed_stream(
                db,
                user_id,
                model_ref,
                turn_key if isinstance(turn_key, str) else None,
                prompt_tokens=prompt_tokens,
                max_output_tokens=max_output_tokens,
            )
        settled = False
        try:
            response = await handler(request)
            if hold_id is not None and db is not None:
                usage = _usage_from_model_response(response)
                if usage is None:
                    mark_settlement_failed(
                        db, hold_id, usage={}, error="model usage metadata missing"
                    )
                else:
                    try:
                        settle_hold(db, hold_id, usage)
                    except Exception as exc:
                        mark_settlement_failed(db, hold_id, usage=usage, error=str(exc))
                settled = True
            return response
        finally:
            if hold_id is not None and db is not None and not settled:
                release_hold(db, hold_id)


__all__ = ["TokenQuotaMiddleware", "configurable_user_id"]
