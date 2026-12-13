"""PostgreSQL migration text matches v0.0.18 users/usage_log integer keys."""

from __future__ import annotations

from pathlib import Path

from octop.infra.credits.billing import for_update


def test_postgres_migration_uses_integer_user_keys_and_restrict() -> None:
    sql = (
        Path(__file__).resolve().parents[3]
        / "src/octop/infra/db/migrations/040_promo_events_and_credits.pg.sql"
    ).read_text(encoding="utf-8")
    assert "UPDATE _schema_version SET version = 40;" in sql
    assert "ON DELETE RESTRICT" in sql
    assert "REFERENCES users(id) ON DELETE RESTRICT" in sql
    assert "INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT" in sql
    assert "usage_log_id            INTEGER REFERENCES usage_log(id)" in sql
    assert "BIGINT NOT NULL REFERENCES users" not in sql
    assert "FOR UPDATE" not in sql
    assert for_update("postgresql") == " FOR UPDATE"
    assert for_update("sqlite") == ""
