"""Standalone phone verification codes stored in the product database."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from typing import Any, Literal

from octop.infra.auth.sms_delivery import SmsSender, get_sms_sender, load_sms_config
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.identity.phone_auth import normalize_phone

Purpose = Literal["login", "event_claim"]
_CODE_TTL = 300
_COOLDOWN = 60
_HOURLY_LIMIT = 5
_MAX_ATTEMPTS = 5
_IP_HOURLY_LIMIT = 30


def cooldown_seconds() -> int:
    return _positive_env("MOSSWORK_SMS_COOLDOWN_SECONDS", _COOLDOWN)


def hourly_limit() -> int:
    return _positive_env("MOSSWORK_SMS_HOURLY_LIMIT", _HOURLY_LIMIT)


def _positive_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def hash_code(code: str, secret: str) -> str:
    return hmac.new(
        secret.encode("utf-8"), f"phone-code:{code}".encode(), hashlib.sha256
    ).hexdigest()


class PhoneSmsService:
    def __init__(self, db: DatabasePool, *, secret: str, sender: SmsSender) -> None:
        self._db = db
        self._secret = secret
        self._sender = sender

    @classmethod
    def from_services(cls, services: Any) -> PhoneSmsService:
        config = load_sms_config(services.settings_repo, services.secret_repo)
        raw = services.secret_repo.get_or_create("sms.code_hmac", lambda: secrets.token_bytes(32))
        return cls(services.db, secret=raw.hex(), sender=get_sms_sender(config))

    def send_code(
        self,
        phone_raw: object,
        purpose: Purpose,
        *,
        client_ip: str,
        now: int | None = None,
        code_factory: Any | None = None,
    ) -> dict[str, int]:
        phone = normalize_phone(phone_raw)
        if phone is None:
            raise MossworkError(ErrorCode.PHONE_AUTH_FAILED, "invalid phone", status=400)
        if purpose not in {"login", "event_claim"}:
            raise MossworkError(
                ErrorCode.IDENTITY_REQUEST_INVALID, "invalid sms purpose", status=422
            )
        ts = now if now is not None else now_ts()
        code = str(
            code_factory() if code_factory is not None else f"{secrets.randbelow(1_000_000):06d}"
        )
        digest = hash_code(code, self._secret)
        expires = ts + _CODE_TTL
        with self._db.transaction() as conn:
            send_id = self._reserve(conn, phone, purpose, digest, ts, expires, client_ip or "")
        try:
            self._sender.send(phone, code)
        except MossworkError:
            self._mark_send(send_id, "failed")
            self._rollback_reservation(phone, purpose, digest)
            raise
        except Exception as exc:
            self._mark_send(send_id, "failed")
            self._rollback_reservation(phone, purpose, digest)
            raise MossworkError(ErrorCode.SMS_NOT_CONFIGURED, "sms delivery failed") from exc
        self._mark_send(send_id, "ok")
        return {"next_send_in": cooldown_seconds(), "expires_in": _CODE_TTL}

    def verify(
        self, phone_raw: object, purpose: Purpose, code: str, *, now: int | None = None
    ) -> str:
        phone = normalize_phone(phone_raw)
        if phone is None or not (isinstance(code, str) and code.isdigit() and len(code) == 6):
            raise MossworkError(ErrorCode.PHONE_AUTH_FAILED, "invalid phone code", status=400)
        ts = now if now is not None else now_ts()
        digest = hash_code(code, self._secret)
        outcome = "ok"
        with self._db.transaction() as conn:
            lock = " FOR UPDATE" if self._db.dialect == "postgresql" else ""
            if self._db.dialect == "postgresql":
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (f"sms:{phone}:{purpose}",))
            row = conn.execute(
                "SELECT code_hash, expires_at, attempts FROM phone_sms_codes "
                f"WHERE phone = ? AND purpose = ?{lock}",
                (phone, purpose),
            ).fetchone()
            if row is None or int(row["expires_at"]) <= ts:
                conn.execute(
                    "DELETE FROM phone_sms_codes WHERE phone = ? AND purpose = ?",
                    (phone, purpose),
                )
                outcome = "missing"
            elif int(row["attempts"]) >= _MAX_ATTEMPTS:
                conn.execute(
                    "DELETE FROM phone_sms_codes WHERE phone = ? AND purpose = ?",
                    (phone, purpose),
                )
                outcome = "locked"
            elif not hmac.compare_digest(digest, str(row["code_hash"])):
                attempts = int(row["attempts"]) + 1
                if attempts >= _MAX_ATTEMPTS:
                    conn.execute(
                        "DELETE FROM phone_sms_codes WHERE phone = ? AND purpose = ?",
                        (phone, purpose),
                    )
                    outcome = "locked"
                else:
                    conn.execute(
                        "UPDATE phone_sms_codes SET attempts = ? WHERE phone = ? AND purpose = ?",
                        (attempts, phone, purpose),
                    )
                    outcome = "bad"
            else:
                deleted = conn.execute(
                    "DELETE FROM phone_sms_codes WHERE phone = ? AND purpose = ? AND code_hash = ?",
                    (phone, purpose, str(row["code_hash"])),
                )
                if deleted.rowcount != 1:
                    outcome = "missing"
        if outcome == "locked":
            raise MossworkError(ErrorCode.SMS_RATE_LIMITED, "too many attempts", status=429)
        if outcome != "ok":
            raise MossworkError(ErrorCode.PHONE_AUTH_FAILED, "invalid phone code", status=400)
        return phone

    def _reserve(
        self,
        conn: Any,
        phone: str,
        purpose: str,
        digest: str,
        now: int,
        expires: int,
        client_ip: str,
    ) -> int:
        lock = " FOR UPDATE" if self._db.dialect == "postgresql" else ""
        if self._db.dialect == "postgresql":
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (f"sms:{phone}:{purpose}",))
        existing = conn.execute(
            "SELECT created_at FROM phone_sms_codes WHERE phone = ? AND purpose = ?" + lock,
            (phone, purpose),
        ).fetchone()
        if existing is not None:
            remaining = cooldown_seconds() - (now - int(existing["created_at"]))
            if remaining > 0:
                raise MossworkError(
                    ErrorCode.SMS_RATE_LIMITED,
                    "sms resend cooldown",
                    status=429,
                    details={"retry_after_seconds": remaining},
                )
        sends = conn.execute(
            """
            SELECT COUNT(*) AS n FROM phone_sms_sends
            WHERE phone = ? AND sent_at >= ? AND status IN ('ok', 'pending')
            """,
            (phone, now - 3600),
        ).fetchone()
        if int(sends["n"]) >= hourly_limit():
            raise MossworkError(ErrorCode.SMS_RATE_LIMITED, "sms hourly limit", status=429)
        if client_ip:
            ip_sends = conn.execute(
                """
                SELECT COUNT(*) AS n FROM phone_sms_sends
                WHERE client_ip = ? AND sent_at >= ? AND status IN ('ok', 'pending')
                """,
                (client_ip, now - 3600),
            ).fetchone()
            if int(ip_sends["n"]) >= _IP_HOURLY_LIMIT:
                raise MossworkError(ErrorCode.SMS_RATE_LIMITED, "sms ip limit", status=429)
        conn.execute(
            """
            INSERT INTO phone_sms_codes(phone, purpose, code_hash, created_at, expires_at, attempts)
            VALUES (?, ?, ?, ?, ?, 0)
            ON CONFLICT(phone, purpose) DO UPDATE SET
              code_hash = excluded.code_hash,
              created_at = excluded.created_at,
              expires_at = excluded.expires_at,
              attempts = 0
            """,
            (phone, purpose, digest, now, expires),
        )
        row = conn.execute(
            """
            INSERT INTO phone_sms_sends(phone, purpose, client_ip, sent_at, status)
            VALUES (?, ?, ?, ?, 'pending')
            RETURNING id
            """,
            (phone, purpose, client_ip, now),
        ).fetchone()
        assert row is not None
        return int(row["id"])

    def _mark_send(self, send_id: int, status: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE phone_sms_sends SET status = ? WHERE id = ?",
                (status, send_id),
            )

    def _rollback_reservation(self, phone: str, purpose: str, digest: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM phone_sms_codes WHERE phone = ? AND purpose = ? AND code_hash = ?",
                (phone, purpose, digest),
            )
