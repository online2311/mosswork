"""IM sync stays quiet when the communication service is not configured."""

from octop.api.routers.communication import disabled_sync_snapshot


def test_disabled_sync_snapshot_is_an_empty_cursor() -> None:
    payload = disabled_sync_snapshot()
    assert payload["enabled"] is False
    assert payload["chunk_count"] == 0
    assert payload["cursor"] == "0"
    assert payload["until_seq"] == "0"
