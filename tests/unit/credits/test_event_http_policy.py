"""Agent-session writes stay outside the external event HTTP allowlist."""

from __future__ import annotations

from octop.infra.credits.guards import external_event_http_denied

_ROLE = "external_event_user"


def test_event_user_cannot_mark_agent_read_or_rebind_session() -> None:
    assert external_event_http_denied(_ROLE, "/api/agents/agt_1/read", "POST")
    assert external_event_http_denied(_ROLE, "/api/agents/agt_1/session", "PATCH")


def test_event_user_chat_and_own_thread_routes_stay_open() -> None:
    assert not external_event_http_denied(_ROLE, "/api/agents/agt_1/threads", "GET")
    assert not external_event_http_denied(_ROLE, "/api/agents/agt_1/threads/thr_1/read", "POST")
    assert not external_event_http_denied(_ROLE, "/api/agents/agt_1/chat", "POST")


def test_other_roles_can_write_their_agent_session() -> None:
    assert not external_event_http_denied("user", "/api/agents/agt_1/read", "POST")
    assert not external_event_http_denied("admin", "/api/agents/agt_1/session", "PATCH")
