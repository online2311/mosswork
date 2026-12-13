"""Campaign, voucher claim, and redeem transactions."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import secrets
import zipfile
from typing import Any
from urllib.parse import urlencode

import segno

from octop.infra.credits.billing import for_update, format_cny, grant_credit
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.db.repos.users import UserRepo
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.identity.phone_auth import normalize_phone
from octop.infra.utils.ulid import new_ulid

_QR_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
EXTERNAL_EVENT_ROLE = "external_event_user"


def allow_direct_code_redeem() -> bool:
    """Plaintext voucher_code may redeem an unclaimed card in one step.

    Default is on so existing hand-entry keeps working. Set
    ``MOSSWORK_PROMO_ALLOW_DIRECT_CODE_REDEEM=0`` to require a claim first.
    Claimed cards can still be redeemed by their owner.
    """
    raw = os.environ.get("MOSSWORK_PROMO_ALLOW_DIRECT_CODE_REDEEM", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _locked_event_role(value: object) -> str:
    role = EXTERNAL_EVENT_ROLE if value is None or str(value).strip() == "" else str(value).strip()
    if role != EXTERNAL_EVENT_ROLE:
        raise MossworkError(
            ErrorCode.FORBIDDEN,
            "grant role must be external_event_user",
            status=400,
            details={"reason": "grant_role_locked"},
        )
    return EXTERNAL_EVENT_ROLE


def mask_phone(phone: str | None) -> str | None:
    if phone is None:
        return None
    text = str(phone).strip()
    if not text:
        return None
    if len(text) < 7:
        return "*" * len(text)
    return f"{text[:3]}****{text[-4:]}"


_HANDOFF_TTL = 300


def _token(size: int, alphabet: str) -> str:
    return "".join(secrets.choice(alphabet) for _ in range(size))


def _audit(
    conn: Any, now: int, actor: str, action: str, target: str, payload: dict[str, Any]
) -> None:
    conn.execute(
        "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
        (now, actor, action, target, json.dumps(payload, ensure_ascii=False, sort_keys=True)),
    )


class PromoService:
    def __init__(self, db: DatabasePool, *, base_url: str = "", version: str = "0.0.18") -> None:
        self._db = db
        self._base_url = base_url.rstrip("/")
        self._version = version
        self._users = UserRepo(db)

    def create_campaign(
        self, actor_id: int, body: dict[str, Any], *, now: int | None = None
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        slug = str(body["slug"]).strip()
        name = str(body["name"]).strip()
        if not slug or not name:
            raise MossworkError(ErrorCode.FORBIDDEN, "slug and name are required", status=400)
        amount = int(body["amount_micro_cny"])
        auto = 1 if body.get("auto_redeem_on_claim", True) else 0
        billing = 1 if body.get("require_credit_billing", True) else 0
        role = _locked_event_role(body.get("grant_role_id"))
        refs = json.dumps(list(body.get("grant_model_refs") or []), ensure_ascii=False)
        with self._db.transaction() as conn:
            row = conn.execute(
                """
                INSERT INTO promo_campaigns(
                  slug, name, subtitle, amount_micro_cny, valid_days, grant_model_refs_json,
                  grant_role_id, max_claims_per_user, auto_redeem_on_claim, require_credit_billing,
                  status, starts_at, ends_at, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING id
                """,
                (
                    slug,
                    name,
                    body.get("subtitle"),
                    amount,
                    int(body.get("valid_days") or 365),
                    refs,
                    role,
                    int(body.get("max_claims_per_user") or 1),
                    auto,
                    billing,
                    str(body.get("status") or "draft"),
                    body.get("starts_at"),
                    body.get("ends_at"),
                    actor_id,
                    ts,
                    ts,
                ),
            ).fetchone()
            assert row is not None
            _audit(conn, ts, str(actor_id), "promo.campaign.create", slug, {"id": int(row["id"])})
        return self.campaign_detail(int(row["id"]))

    def update_campaign(
        self, campaign_id: int, body: dict[str, Any], *, actor_id: int
    ) -> dict[str, Any]:
        if "grant_role_id" in body:
            body = dict(body)
            body["grant_role_id"] = _locked_event_role(body.get("grant_role_id"))
        ts = now_ts()
        sets: list[str] = []
        params: list[Any] = []
        mapping = {
            "name": "name",
            "subtitle": "subtitle",
            "status": "status",
            "starts_at": "starts_at",
            "ends_at": "ends_at",
            "grant_role_id": "grant_role_id",
        }
        for key, column in mapping.items():
            if key in body:
                sets.append(f"{column} = ?")
                params.append(body[key])
        if "grant_model_refs" in body:
            sets.append("grant_model_refs_json = ?")
            params.append(json.dumps(list(body["grant_model_refs"]), ensure_ascii=False))
        if "auto_redeem_on_claim" in body:
            sets.append("auto_redeem_on_claim = ?")
            params.append(1 if body["auto_redeem_on_claim"] else 0)
        if "max_claims_per_user" in body:
            sets.append("max_claims_per_user = ?")
            params.append(int(body["max_claims_per_user"]))
        if not sets:
            return self.campaign_detail(campaign_id)
        sets.append("updated_at = ?")
        params.extend([ts, campaign_id])
        with self._db.transaction() as conn:
            updated = conn.execute(
                f"UPDATE promo_campaigns SET {', '.join(sets)} WHERE id = ?",
                params,
            )
            if updated.rowcount != 1:
                raise MossworkError(ErrorCode.NOT_FOUND, "campaign not found")
            _audit(conn, ts, str(actor_id), "promo.campaign.update", str(campaign_id), body)
        return self.campaign_detail(campaign_id)

    def list_campaigns(self) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            rows = conn.execute("SELECT id FROM promo_campaigns ORDER BY id DESC").fetchall()
        return [self.campaign_detail(int(row["id"])) for row in rows]

    def campaign_detail(self, campaign_id: int) -> dict[str, Any]:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM promo_campaigns WHERE id = ?", (campaign_id,)
            ).fetchone()
            if row is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "campaign not found")
            counts = {
                status: int(
                    conn.execute(
                        "SELECT COUNT(*) AS n FROM promo_vouchers WHERE campaign_id = ? AND status = ?",
                        (campaign_id, status),
                    ).fetchone()["n"]
                )
                for status in ("unclaimed", "claimed", "redeemed", "expired", "revoked")
            }
            consumed = conn.execute(
                """
                SELECT COALESCE(SUM(-delta_micro_cny), 0) AS total
                FROM credit_ledger
                WHERE campaign_id = ? AND kind = 'consume' AND delta_micro_cny < 0
                """,
                (campaign_id,),
            ).fetchone()
        payload = _campaign_json(row)
        payload["counts"] = counts
        payload["consumed_micro_cny"] = int(consumed["total"])
        payload["consumed_cny"] = format_cny(int(consumed["total"]))
        return payload

    def issue_batch(
        self,
        campaign_id: int,
        *,
        count: int,
        batch_no: str,
        code_prefix: str,
        actor_id: int,
    ) -> dict[str, Any]:
        if not 1 <= count <= 5000:
            raise MossworkError(ErrorCode.FORBIDDEN, "count must be between 1 and 5000", status=400)
        prefix = code_prefix.strip().upper()
        ts = now_ts()
        codes: list[str] = []
        with self._db.transaction() as conn:
            campaign = conn.execute(
                "SELECT id, status FROM promo_campaigns WHERE id = ?", (campaign_id,)
            ).fetchone()
            if campaign is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "campaign not found")
            if campaign["status"] == "ended":
                raise MossworkError(ErrorCode.CAMPAIGN_INACTIVE, "campaign ended")
            for seq in range(1, count + 1):
                qr_token, voucher_code = self._unique_pair(conn, prefix)
                conn.execute(
                    """
                    INSERT INTO promo_vouchers(
                      campaign_id, batch_no, qr_token, voucher_code, status, created_at
                    ) VALUES (?, ?, ?, ?, 'unclaimed', ?)
                    """,
                    (campaign_id, batch_no, qr_token, voucher_code, ts),
                )
                codes.append(voucher_code)
                del seq
            _audit(
                conn,
                ts,
                str(actor_id),
                "promo.vouchers.batch",
                str(campaign_id),
                {"batch_no": batch_no, "count": count},
            )
        return {"batch_no": batch_no, "count": len(codes), "voucher_codes": codes}

    def list_vouchers(self, campaign_id: int, *, limit: int = 200) -> list[dict[str, Any]]:
        bounded = min(500, max(1, limit))
        with self._db.connect() as conn:
            campaign = conn.execute(
                "SELECT id FROM promo_campaigns WHERE id = ?", (campaign_id,)
            ).fetchone()
            if campaign is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "campaign not found")
            rows = conn.execute(
                """
                SELECT id, batch_no, voucher_code, status, claimed_by_user_id,
                       claimed_at, redeemed_at
                FROM promo_vouchers
                WHERE campaign_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (campaign_id, bounded),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "batch_no": str(row["batch_no"]),
                "voucher_code": str(row["voucher_code"]),
                "status": str(row["status"]),
                "claimed_by_user_id": row["claimed_by_user_id"],
                "claimed_at": row["claimed_at"],
                "redeemed_at": row["redeemed_at"],
            }
            for row in rows
        ]

    def lookup_voucher(self, query: str) -> dict[str, Any]:
        raw = query.strip()
        if not raw:
            raise MossworkError(ErrorCode.VOUCHER_NOT_FOUND, "voucher not found")
        with self._db.connect() as conn:
            row = conn.execute(
                """
                SELECT v.voucher_code, v.status, v.claimed_at, v.redeemed_at,
                       c.id AS campaign_id, c.slug, c.name, u.phone
                FROM promo_vouchers v
                JOIN promo_campaigns c ON c.id = v.campaign_id
                LEFT JOIN users u ON u.id = v.claimed_by_user_id
                WHERE v.voucher_code = ? OR v.qr_token = ?
                """,
                (raw.upper(), raw),
            ).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.VOUCHER_NOT_FOUND, "voucher not found")
        return {
            "voucher_code": str(row["voucher_code"]),
            "campaign_id": int(row["campaign_id"]),
            "campaign_slug": str(row["slug"]),
            "campaign_name": str(row["name"]),
            "status": str(row["status"]),
            "claimed_phone_masked": mask_phone(None if row["phone"] is None else str(row["phone"])),
            "claimed_at": row["claimed_at"],
            "redeemed_at": row["redeemed_at"],
        }

    def export_rows(self, campaign_id: int, batch_no: str | None = None) -> list[dict[str, str]]:
        sql = "SELECT * FROM promo_vouchers WHERE campaign_id = ?"
        params: list[Any] = [campaign_id]
        if batch_no:
            sql += " AND batch_no = ?"
            params.append(batch_no)
        sql += " ORDER BY id ASC"
        with self._db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        exported: list[dict[str, str]] = []
        for index, row in enumerate(rows, start=1):
            code = str(row["voucher_code"])
            exported.append(
                {
                    "seq": f"{index:04d}",
                    "batch_no": str(row["batch_no"]),
                    "qr_url": self.qr_url(str(row["qr_token"])),
                    "voucher_code": code,
                    "qr_token": str(row["qr_token"]),
                    "tail": code.split("-")[-1],
                }
            )
        return exported

    def export_csv(self, campaign_id: int, batch_no: str | None = None) -> bytes:
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=["seq", "batch_no", "qr_url", "voucher_code"])
        writer.writeheader()
        for row in self.export_rows(campaign_id, batch_no):
            writer.writerow({key: row[key] for key in writer.fieldnames})
        return buffer.getvalue().encode("utf-8-sig")

    def export_zip(self, campaign_id: int, batch_no: str | None = None) -> bytes:
        rows = self.export_rows(campaign_id, batch_no)
        blob = io.BytesIO()
        with zipfile.ZipFile(blob, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("vouchers.csv", self.export_csv(campaign_id, batch_no))
            for row in rows:
                png = io.BytesIO()
                segno.make(row["qr_url"], error="m").save(png, kind="png", scale=8)
                name = f"{row['seq']}_{row['batch_no']}_{row['tail']}.png"
                archive.writestr(name, png.getvalue())
        return blob.getvalue()

    def revoke(self, voucher_id: int, *, actor_id: int, note: str | None = None) -> dict[str, Any]:
        ts = now_ts()
        with self._db.transaction() as conn:
            row = conn.execute(
                f"SELECT * FROM promo_vouchers WHERE id = ?{for_update(self._db.dialect)}",
                (voucher_id,),
            ).fetchone()
            if row is None:
                raise MossworkError(ErrorCode.VOUCHER_NOT_FOUND, "voucher not found")
            if row["status"] not in {"unclaimed", "claimed"}:
                raise MossworkError(
                    ErrorCode.VOUCHER_REVOKED,
                    "only unclaimed or claimed vouchers can be revoked",
                    status=409,
                )
            conn.execute(
                """
                UPDATE promo_vouchers
                SET status = 'revoked', revoked_at = ?, revoked_by = ?, note = ?
                WHERE id = ? AND status IN ('unclaimed', 'claimed')
                """,
                (ts, actor_id, note, voucher_id),
            )
            _audit(conn, ts, str(actor_id), "promo.voucher.revoke", str(voucher_id), {"note": note})
        return {"id": voucher_id, "status": "revoked"}

    def public_view(self, qr_token: str, *, now: int | None = None) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        with self._db.connect() as conn:
            voucher = conn.execute(
                "SELECT * FROM promo_vouchers WHERE qr_token = ?", (qr_token,)
            ).fetchone()
            if voucher is None:
                raise MossworkError(ErrorCode.VOUCHER_NOT_FOUND, "voucher not found")
            campaign = conn.execute(
                "SELECT * FROM promo_campaigns WHERE id = ?", (int(voucher["campaign_id"]),)
            ).fetchone()
        assert campaign is not None
        status = str(voucher["status"])
        open_for_claim = _campaign_open(campaign, ts) and status == "unclaimed"
        return {
            "campaign": _campaign_public(campaign),
            "voucher": {
                "status": status,
                "can_claim": open_for_claim,
                "can_recover": status in {"claimed", "redeemed"},
            },
        }

    def claim(
        self,
        *,
        qr_token: str,
        phone: str,
        display_name: str | None,
        now: int | None = None,
    ) -> dict[str, Any]:
        normalized = normalize_phone(phone)
        if normalized is None:
            raise MossworkError(ErrorCode.PHONE_AUTH_FAILED, "invalid phone", status=400)
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            voucher = self._lock_voucher(conn, "qr_token", qr_token)
            campaign = self._lock_campaign(conn, int(voucher["campaign_id"]))
            result = self._claim_locked(
                conn,
                voucher=voucher,
                campaign=campaign,
                phone=normalized,
                display_name=display_name,
                now=ts,
            )
        return result

    def redeem(
        self, *, user_id: int, voucher_code: str, phone: str | None, now: int | None = None
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            voucher = self._lock_voucher(conn, "voucher_code", voucher_code.strip().upper())
            campaign = self._lock_campaign(conn, int(voucher["campaign_id"]))
            status = str(voucher["status"])
            self._reject_dead(status)
            if status == "redeemed":
                raise MossworkError(ErrorCode.VOUCHER_ALREADY_REDEEMED, "voucher already redeemed")
            owner = voucher["claimed_by_user_id"]
            if status == "claimed" and owner is not None and int(owner) != user_id:
                raise MossworkError(ErrorCode.VOUCHER_OWNER_MISMATCH, "voucher owner mismatch")
            if status == "unclaimed":
                if not allow_direct_code_redeem():
                    raise MossworkError(
                        ErrorCode.DIRECT_CODE_REDEEM_DISABLED,
                        "direct code redeem is disabled",
                    )
                if not _campaign_open(campaign, ts):
                    raise MossworkError(ErrorCode.CAMPAIGN_INACTIVE, "campaign inactive")
                self._assert_claim_limit(conn, campaign, user_id, exclude_voucher_id=None)
                user = conn.execute("SELECT phone FROM users WHERE id = ?", (user_id,)).fetchone()
                claimed_phone = phone or (str(user["phone"]) if user and user["phone"] else "")
                conn.execute(
                    """
                    UPDATE promo_vouchers
                    SET status = 'claimed', claimed_by_user_id = ?, claimed_phone = ?, claimed_at = ?
                    WHERE id = ? AND status = 'unclaimed'
                    """,
                    (user_id, claimed_phone, ts, int(voucher["id"])),
                )
            elif status == "claimed" and not _campaign_open(campaign, ts):
                if campaign["ends_at"] is not None and ts > int(campaign["ends_at"]):
                    raise MossworkError(ErrorCode.VOUCHER_EXPIRED, "voucher expired")
                raise MossworkError(ErrorCode.CAMPAIGN_INACTIVE, "campaign inactive")
            self._redeem_locked(
                conn, voucher_id=int(voucher["id"]), user_id=user_id, campaign=campaign, now=ts
            )
            _audit(
                conn,
                ts,
                str(user_id),
                "promo.voucher.redeem",
                str(voucher["voucher_code"]),
                {"campaign_id": int(campaign["id"])},
            )
        return {
            "voucher_code": str(voucher["voucher_code"]),
            "status": "redeemed",
            "amount_cny": format_cny(int(campaign["amount_micro_cny"])),
            "valid_days": int(campaign["valid_days"]),
        }

    def consume_handoff(self, token: str, *, now: int | None = None) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._db.transaction() as conn:
            row = conn.execute(
                f"SELECT * FROM promo_handoff_tokens WHERE token_hash = ?{for_update(self._db.dialect)}",
                (digest,),
            ).fetchone()
            if row is None or row["consumed_at"] is not None or int(row["expires_at"]) <= ts:
                raise MossworkError(ErrorCode.HANDOFF_INVALID, "handoff token invalid")
            updated = conn.execute(
                """
                UPDATE promo_handoff_tokens
                SET consumed_at = ?
                WHERE token_hash = ? AND consumed_at IS NULL
                """,
                (ts, digest),
            )
            if updated.rowcount != 1:
                raise MossworkError(ErrorCode.HANDOFF_INVALID, "handoff token invalid")
        return {
            "phone": str(row["phone"]),
            "voucher_code": row["voucher_code"],
            "user_id": int(row["user_id"]),
        }

    def qr_url(self, qr_token: str) -> str:
        path = f"/e/{qr_token}"
        return f"{self._base_url}{path}" if self._base_url else path

    def _claim_locked(
        self,
        conn: Any,
        *,
        voucher: Any,
        campaign: Any,
        phone: str,
        display_name: str | None,
        now: int,
    ) -> dict[str, Any]:
        status = str(voucher["status"])
        self._reject_dead(status)
        if status in {"claimed", "redeemed"}:
            if str(voucher["claimed_phone"] or "") != phone:
                raise MossworkError(ErrorCode.VOUCHER_ALREADY_CLAIMED, "voucher already claimed")
            user_id = int(voucher["claimed_by_user_id"])
            is_new = False
            if (
                status == "claimed"
                and int(campaign["auto_redeem_on_claim"])
                and _campaign_open(campaign, now)
            ):
                self._redeem_locked(
                    conn,
                    voucher_id=int(voucher["id"]),
                    user_id=user_id,
                    campaign=campaign,
                    now=now,
                )
                status = "redeemed"
        else:
            if not _campaign_open(campaign, now):
                if campaign["ends_at"] is not None and now > int(campaign["ends_at"]):
                    conn.execute(
                        "UPDATE promo_vouchers SET status = 'expired' WHERE id = ? AND status = 'unclaimed'",
                        (int(voucher["id"]),),
                    )
                    raise MossworkError(ErrorCode.VOUCHER_EXPIRED, "voucher expired")
                raise MossworkError(ErrorCode.CAMPAIGN_INACTIVE, "campaign inactive")
            user_id, is_new = self._user_for_phone(
                conn,
                phone=phone,
                display_name=display_name,
                role=str(campaign["grant_role_id"] or EXTERNAL_EVENT_ROLE),
                now=now,
            )
            self._assert_claim_limit(conn, campaign, user_id, exclude_voucher_id=int(voucher["id"]))
            updated = conn.execute(
                """
                UPDATE promo_vouchers
                SET status = 'claimed', claimed_by_user_id = ?, claimed_phone = ?, claimed_at = ?
                WHERE id = ? AND status = 'unclaimed'
                """,
                (user_id, phone, now, int(voucher["id"])),
            )
            if updated.rowcount != 1:
                raise MossworkError(ErrorCode.VOUCHER_ALREADY_CLAIMED, "voucher already claimed")
            status = "claimed"
            if int(campaign["auto_redeem_on_claim"]):
                self._redeem_locked(
                    conn,
                    voucher_id=int(voucher["id"]),
                    user_id=user_id,
                    campaign=campaign,
                    now=now,
                )
                status = "redeemed"
            _audit(
                conn,
                now,
                str(user_id),
                "promo.voucher.claim",
                str(voucher["voucher_code"]),
                {"campaign_id": int(campaign["id"]), "is_new_user": is_new},
            )
        handoff = self._issue_handoff(
            conn,
            user_id=user_id,
            phone=phone,
            voucher_code=str(voucher["voucher_code"]),
            now=now,
        )
        return {
            "voucher_code": str(voucher["voucher_code"]),
            "status": status,
            "auto_redeemed": bool(int(campaign["auto_redeem_on_claim"])) and status == "redeemed",
            "amount_cny": format_cny(int(campaign["amount_micro_cny"])),
            "valid_days": int(campaign["valid_days"]),
            "is_new_user": is_new,
            "user_id": user_id,
            "web_login_url": self._login_url(handoff),
            "client_downloads": {
                "version": self._version,
                "macos_url": f"/api/auth/client-downloads/macos?version={self._version}",
                "windows_url": f"/api/auth/client-downloads/windows?version={self._version}",
            },
        }

    def _redeem_locked(
        self, conn: Any, *, voucher_id: int, user_id: int, campaign: Any, now: int
    ) -> None:
        current = conn.execute(
            "SELECT status FROM promo_vouchers WHERE id = ?", (voucher_id,)
        ).fetchone()
        if current is None or current["status"] == "redeemed":
            return
        updated = conn.execute(
            """
            UPDATE promo_vouchers
            SET status = 'redeemed', redeemed_at = ?
            WHERE id = ? AND status = 'claimed'
            """,
            (now, voucher_id),
        )
        if updated.rowcount != 1:
            raise MossworkError(ErrorCode.VOUCHER_ALREADY_REDEEMED, "voucher already redeemed")
        grant_credit(
            conn,
            user_id=user_id,
            amount=int(campaign["amount_micro_cny"]),
            expires_at=now + int(campaign["valid_days"]) * 86400,
            source="voucher",
            kind="redeem",
            now=now,
            campaign_id=int(campaign["id"]),
            voucher_id=voucher_id,
            meta={"voucher_id": voucher_id},
        )
        if int(campaign["require_credit_billing"]):
            _upsert_policy(conn, user_id, "credit_billing", "1", now)
        refs = json.loads(campaign["grant_model_refs_json"] or "[]")
        if isinstance(refs, list) and refs:
            _merge_model_access(conn, user_id, [str(ref) for ref in refs], now)

    def _user_for_phone(
        self,
        conn: Any,
        *,
        phone: str,
        display_name: str | None,
        role: str,
        now: int,
    ) -> tuple[int, bool]:
        del now
        existing = conn.execute("SELECT id FROM users WHERE phone = ?", (phone,)).fetchone()
        if existing is not None:
            return int(existing["id"]), False
        username = f"u_{phone}"
        taken = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if taken is not None:
            username = f"u_{phone}_{_token(4, _CODE_ALPHABET).lower()}"
        conn.execute("SAVEPOINT claim_phone_user")
        try:
            user_id = self._users.create_in_transaction(
                conn,
                username=username,
                password_hash=None,
                role=role or EXTERNAL_EVENT_ROLE,
                display_name=display_name or f"手机用户{phone[-4:]}",
                locale="zh",
                phone=phone,
                permissions=[],
            )
        except Exception as exc:
            conn.execute("ROLLBACK TO SAVEPOINT claim_phone_user")
            conn.execute("RELEASE SAVEPOINT claim_phone_user")
            message = str(exc).lower()
            if "idx_users_phone_unique" in message or "users.phone" in message:
                existing = conn.execute("SELECT id FROM users WHERE phone = ?", (phone,)).fetchone()
                if existing is not None:
                    return int(existing["id"]), False
            raise
        conn.execute("RELEASE SAVEPOINT claim_phone_user")
        return user_id, True

    def _assert_claim_limit(
        self, conn: Any, campaign: Any, user_id: int, *, exclude_voucher_id: int | None
    ) -> None:
        params: list[Any] = [int(campaign["id"]), user_id]
        sql = """
            SELECT COUNT(*) AS n FROM promo_vouchers
            WHERE campaign_id = ? AND claimed_by_user_id = ? AND status IN ('claimed', 'redeemed')
        """
        if exclude_voucher_id is not None:
            sql += " AND id <> ?"
            params.append(exclude_voucher_id)
        count = int(conn.execute(sql, params).fetchone()["n"])
        if count >= int(campaign["max_claims_per_user"]):
            raise MossworkError(
                ErrorCode.CAMPAIGN_CLAIM_LIMIT_REACHED,
                "campaign claim limit reached",
            )

    def _lock_voucher(self, conn: Any, column: str, value: str) -> Any:
        if column not in {"qr_token", "voucher_code"}:
            raise MossworkError(ErrorCode.INTERNAL_ERROR, "bad voucher lookup")
        row = conn.execute(
            f"SELECT * FROM promo_vouchers WHERE {column} = ?{for_update(self._db.dialect)}",
            (value,),
        ).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.VOUCHER_NOT_FOUND, "voucher not found")
        return row

    def _lock_campaign(self, conn: Any, campaign_id: int) -> Any:
        row = conn.execute(
            f"SELECT * FROM promo_campaigns WHERE id = ?{for_update(self._db.dialect)}",
            (campaign_id,),
        ).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "campaign not found")
        return row

    def _issue_handoff(
        self, conn: Any, *, user_id: int, phone: str, voucher_code: str, now: int
    ) -> str:
        token = "ht_" + secrets.token_urlsafe(18)
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        conn.execute(
            """
            INSERT INTO promo_handoff_tokens(
              token_hash, user_id, phone, voucher_code, created_at, expires_at, consumed_at
            ) VALUES (?, ?, ?, ?, ?, ?, NULL)
            """,
            (digest, user_id, phone, voucher_code, now, now + _HANDOFF_TTL),
        )
        return token

    def _login_url(self, handoff: str) -> str:
        query = urlencode({"handoff_token": handoff})
        path = f"/login?{query}"
        return f"{self._base_url}{path}" if self._base_url else path

    def _unique_pair(self, conn: Any, prefix: str) -> tuple[str, str]:
        for _ in range(8):
            qr_token = _token(16, _QR_ALPHABET)
            left = _token(4, _CODE_ALPHABET)
            right = _token(4, _CODE_ALPHABET)
            code = f"{prefix}-{left}-{right}" if prefix else f"{left}-{right}"
            clash = conn.execute(
                "SELECT 1 FROM promo_vouchers WHERE qr_token = ? OR voucher_code = ?",
                (qr_token, code),
            ).fetchone()
            if clash is None:
                return qr_token, code
        raise MossworkError(ErrorCode.INTERNAL_ERROR, "could not allocate voucher")

    @staticmethod
    def _reject_dead(status: str) -> None:
        if status == "expired":
            raise MossworkError(ErrorCode.VOUCHER_EXPIRED, "voucher expired")
        if status == "revoked":
            raise MossworkError(ErrorCode.VOUCHER_REVOKED, "voucher revoked")


def _campaign_open(campaign: Any, now: int) -> bool:
    if str(campaign["status"]) != "active":
        return False
    if campaign["starts_at"] is not None and now < int(campaign["starts_at"]):
        return False
    return campaign["ends_at"] is None or now <= int(campaign["ends_at"])


def _campaign_public(row: Any) -> dict[str, Any]:
    return {
        "slug": str(row["slug"]),
        "name": str(row["name"]),
        "subtitle": row["subtitle"],
        "amount_cny": format_cny(int(row["amount_micro_cny"])),
        "valid_days": int(row["valid_days"]),
        "status": str(row["status"]),
        "ends_at": row["ends_at"],
    }


def _campaign_json(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "slug": str(row["slug"]),
        "name": str(row["name"]),
        "subtitle": row["subtitle"],
        "amount_micro_cny": int(row["amount_micro_cny"]),
        "amount_cny": format_cny(int(row["amount_micro_cny"])),
        "valid_days": int(row["valid_days"]),
        "grant_model_refs": json.loads(row["grant_model_refs_json"] or "[]"),
        "grant_role_id": row["grant_role_id"],
        "max_claims_per_user": int(row["max_claims_per_user"]),
        "auto_redeem_on_claim": bool(row["auto_redeem_on_claim"]),
        "require_credit_billing": bool(row["require_credit_billing"]),
        "status": str(row["status"]),
        "starts_at": row["starts_at"],
        "ends_at": row["ends_at"],
        "created_by": int(row["created_by"]),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


def _upsert_policy(conn: Any, user_id: int, name: str, value: str, now: int) -> None:
    conn.execute(
        """
        INSERT INTO user_policies(policy_id, user_id, name, enabled, value, created_at, updated_at)
        VALUES (?, ?, ?, 1, ?, ?, ?)
        ON CONFLICT(user_id, name) DO UPDATE SET
          enabled = 1, value = excluded.value, updated_at = excluded.updated_at
        """,
        (new_ulid(), user_id, name, value, now, now),
    )


def _merge_model_access(conn: Any, user_id: int, refs: list[str], now: int) -> None:
    row = conn.execute(
        "SELECT value FROM user_policies WHERE user_id = ? AND name = 'model_access' AND enabled = 1",
        (user_id,),
    ).fetchone()
    state: dict[str, Any] = {"model_refs": [], "revision": "0"}
    if row is not None and row["value"]:
        try:
            parsed = json.loads(str(row["value"]))
        except ValueError:
            parsed = {}
        if isinstance(parsed, dict):
            state = parsed
    current = [str(item) for item in state.get("model_refs") or []]
    state["model_refs"] = list(dict.fromkeys([*current, *refs]))
    state["revision"] = new_ulid()
    _upsert_policy(conn, user_id, "model_access", json.dumps(state, sort_keys=True), now)
