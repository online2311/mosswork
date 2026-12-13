"""First-boot probes shared by the container entrypoint."""

from __future__ import annotations

from typing import Any


def control_plane_has_user(db: Any) -> bool:
    """True when the control-plane database already has an account.

    A missing ``users`` table, an empty table, or a database that cannot be
    reached all count as not initialized. PostgreSQL installs never create
    ``mosswork.db``, so the entrypoint uses this instead of that file.
    """
    try:
        with db.connect() as conn:
            row = conn.execute("SELECT 1 FROM users LIMIT 1").fetchone()
    except Exception:
        return False
    return row is not None
