"""PostgreSQL-style init must key off users, not a SQLite file."""

from __future__ import annotations

from pathlib import Path

from octop.infra.db.bootstrap import control_plane_has_user
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.users import UserRepo


def test_missing_schema_is_not_initialized(tmp_path: Path) -> None:
    db = SqlitePool(tmp_path / "fresh.db")
    assert control_plane_has_user(db) is False
    db.close()


def test_migrated_database_without_users_is_not_initialized(tmp_path: Path) -> None:
    db = SqlitePool(tmp_path / "mosswork.db")
    run_migrations(db)
    assert control_plane_has_user(db) is False
    db.close()


def test_existing_user_counts_as_initialized(tmp_path: Path) -> None:
    db = SqlitePool(tmp_path / "mosswork.db")
    run_migrations(db)
    UserRepo(db).create(username="admin", password_hash="x", role="admin")
    assert control_plane_has_user(db) is True
    db.close()


def test_postgres_entrypoint_does_not_treat_missing_sqlite_file_as_first_boot() -> None:
    script = (Path(__file__).resolve().parents[3] / "docker" / "docker-entrypoint.sh").read_text(
        encoding="utf-8"
    )
    assert "MOSSWORK_DATABASE_URL" in script
    assert "control_plane_has_user" in script
    assert '[ ! -f "$DB_FILE" ]' in script
