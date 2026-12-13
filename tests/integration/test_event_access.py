"""HTTP 403 boundaries for external event accounts."""

from __future__ import annotations

import httpx
import pytest

from octop.infra.server import MossworkServer
from tests.support.auth import TEST_PASSWORD, auth_header, create_user


@pytest.mark.asyncio
async def test_external_event_user_cannot_open_server_admin_paths(
    env: tuple[httpx.AsyncClient, MossworkServer, dict[str, str]],
) -> None:
    client, server, admin_auth = env
    await create_user(
        client,
        admin_auth,
        username="event-guest",
        password=TEST_PASSWORD,
        role="user",
        permissions=[],
    )
    with server.services.db.transaction() as conn:
        conn.execute(
            "UPDATE users SET role = 'external_event_user' WHERE username = ?",
            ("event-guest",),
        )
    guest = await auth_header(client, username="event-guest", password=TEST_PASSWORD)
    for path in (
        "/api/filesystem/defaults",
        "/api/cron/jobs",
        "/api/connectors",
        "/api/workspace",
        "/api/admin/promos/campaigns",
    ):
        response = await client.get(path, headers=guest)
        assert response.status_code == 403, path
        assert response.json()["error"]["details"]["reason"] == "server_tool_denied"
    chat = await client.get("/api/agents", headers=guest)
    assert chat.status_code != 403
