"""Schema 041 adds phone_sms_sends.status on both dialects without editing 040."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool

_ROOT = Path(__file__).resolve().parents[3]
_SQLITE = _ROOT / "src/octop/infra/db/migrations/041_sms_send_status.sql"
_POSTGRES = _ROOT / "src/octop/infra/db/migrations/041_sms_send_status.pg.sql"
_PREVIOUS = _ROOT / "src/octop/infra/db/migrations/040_promo_events_and_credits.sql"


def test_041_sql_adds_status_and_leaves_040_at_version_40() -> None:
    sqlite_sql = _SQLITE.read_text(encoding="utf-8")
    postgres_sql = _POSTGRES.read_text(encoding="utf-8")
    previous = _PREVIOUS.read_text(encoding="utf-8")
    assert "ADD COLUMN status TEXT NOT NULL DEFAULT 'ok'" in sqlite_sql
    assert "ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'ok'" in postgres_sql
    assert "UPDATE _schema_version SET version = 41;" in sqlite_sql
    assert "UPDATE _schema_version SET version = 41;" in postgres_sql
    assert "UPDATE _schema_version SET version = 40;" in previous
    assert "phone_sms_sends ADD COLUMN" not in previous


def test_sqlite_migration_adds_sms_status(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "sms.db")
    run_migrations(pool)
    with pool.connect() as conn:
        version = conn.execute("SELECT version FROM _schema_version").fetchone()[0]
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(phone_sms_sends)").fetchall()
        }
        conn.execute(
            "INSERT INTO phone_sms_sends(phone, purpose, sent_at) VALUES ('13800000000', 'login', 1)"
        )
        status = conn.execute("SELECT status FROM phone_sms_sends").fetchone()[0]
    assert version == 45
    assert "status" in columns
    assert status == "ok"


@pytest.mark.skipif(
    not os.getenv("MOSSWORK_TEST_DATABASE_URL"), reason="dedicated PostgreSQL required"
)
def test_postgres_migration_adds_sms_status() -> None:
    from tests.integration.test_postgresql_control_plane import _reset_public_schema

    from octop.infra.db.pool import PostgresPool

    pool = PostgresPool(os.environ["MOSSWORK_TEST_DATABASE_URL"])
    try:
        _reset_public_schema(pool)
        run_migrations(pool)
        with pool.connect() as conn:
            version = conn.execute("SELECT version FROM _schema_version").fetchone()[0]
            row = conn.execute(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_name = 'phone_sms_sends' AND column_name = 'status'
                """
            ).fetchone()
    finally:
        pool.close()
    assert version == 45
    assert row is not None
