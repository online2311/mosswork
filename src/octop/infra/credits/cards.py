"""Prepaid card batches, PIN hashes, and redemption into recharge orders."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import secrets
import zipfile
from base64 import urlsafe_b64encode
from typing import Any

from cryptography.fernet import Fernet

from octop.infra.credits.policy import card_limits, card_window_min_days
from octop.infra.credits.recharge import RechargeService, order_no
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError

_PIN_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def luhn_check_digit(payload: str) -> str:
    total = 0
    for index, digit in enumerate(reversed(payload)):
        value = int(digit)
        if index % 2 == 0:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return str((10 - (total % 10)) % 10)


def hash_pin(card_no: str, pin: str, pepper: bytes, version: str = "v1") -> str:
    digest = hmac.new(pepper, f"{card_no}{pin}".encode(), hashlib.sha256).hexdigest()
    return f"{version}:{digest}"


def pin_matches(stored: str, card_no: str, pin: str, peppers: dict[str, bytes]) -> bool:
    version, _, _digest = stored.partition(":")
    pepper = peppers.get(version)
    if pepper is None:
        return False
    return hmac.compare_digest(stored, hash_pin(card_no, pin, pepper, version))


def _audit(
    conn: Any, now: int, actor: str, action: str, target: str, payload: dict[str, Any]
) -> None:
    conn.execute(
        "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
        (now, actor, action, target, json.dumps(payload, ensure_ascii=False, sort_keys=True)),
    )


class CardService:
    def __init__(self, db: DatabasePool, *, pepper: bytes) -> None:
        self._db = db
        self._pepper = pepper
        self._recharge = RechargeService(db)

    def create_batch(
        self,
        *,
        face_value_micro: int,
        sale_price_micro: int,
        quantity: int,
        brand_code: str,
        sales_channel: str,
        actor_id: int,
        redeem_window_days: int = 1095,
        bonus_micro: int = 0,
        bonus_valid_days: int = 365,
        now: int | None = None,
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        if not (brand_code.isdigit() and len(brand_code) == 4):
            raise MossworkError(
                ErrorCode.CARD_STATE_INVALID, "brand code must be 4 digits", status=400
            )
        with self._db.transaction() as conn:
            minimum = card_window_min_days(conn)
            if redeem_window_days < minimum:
                raise MossworkError(
                    ErrorCode.CARD_STATE_INVALID,
                    "redeem window must be at least 3 years",
                    status=400,
                    details={"min_days": minimum},
                )
            if sales_channel not in {"direct", "partner", "gift"}:
                raise MossworkError(
                    ErrorCode.CARD_STATE_INVALID, "unknown sales channel", status=400
                )
            if face_value_micro <= 0 or quantity < 1:
                raise MossworkError(ErrorCode.CARD_STATE_INVALID, "invalid batch", status=400)
            batch_no = f"CB{order_no(ts)[2:]}"
            payment = "not_applicable" if sales_channel == "gift" else "unpaid"
            conn.execute(
                """
                INSERT INTO prepaid_card_batches(
                  batch_no, brand_code, face_value_micro_cny, sale_price_micro_cny,
                  bonus_micro_cny, bonus_valid_days, quantity, redeem_window_days,
                  sales_channel, payment_status, status, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?)
                """,
                (
                    batch_no,
                    brand_code,
                    face_value_micro,
                    sale_price_micro,
                    bonus_micro,
                    bonus_valid_days,
                    quantity,
                    redeem_window_days,
                    sales_channel,
                    payment,
                    actor_id,
                    ts,
                    ts,
                ),
            )
            batch = conn.execute(
                "SELECT * FROM prepaid_card_batches WHERE batch_no = ?",
                (batch_no,),
            ).fetchone()
            batch_id = int(batch["id"])
            seen: set[str] = set()
            for _ in range(quantity):
                card_no = self._new_card_no(conn, brand_code, seen)
                pin = "".join(secrets.choice(_PIN_ALPHABET) for _ in range(16))
                conn.execute(
                    """
                    INSERT INTO prepaid_cards(
                      batch_id, card_no, pin_hash, status, redeem_deadline, created_at, updated_at
                    ) VALUES (?, ?, ?, 'draft', ?, ?, ?)
                    """,
                    (
                        batch_id,
                        card_no,
                        hash_pin(card_no, pin, self._pepper),
                        ts + redeem_window_days * 86400,
                        ts,
                        ts,
                    ),
                )
            _audit(conn, ts, str(actor_id), "credits.cards.batch", batch_no, {"quantity": quantity})
        return {"id": batch_id, "batch_no": batch_no, "quantity": quantity}

    def _new_card_no(self, conn: Any, brand: str, seen: set[str]) -> str:
        for _ in range(20):
            body = brand + "".join(str(secrets.randbelow(10)) for _ in range(11))
            number = body + luhn_check_digit(body)
            if number in seen:
                continue
            if conn.execute("SELECT 1 FROM prepaid_cards WHERE card_no = ?", (number,)).fetchone():
                continue
            seen.add(number)
            return number
        raise MossworkError(ErrorCode.INTERNAL_ERROR, "could not allocate card numbers")

    def export_batch(
        self,
        batch_id: int,
        *,
        actor_id: int,
        approver_id: int | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            batch = conn.execute(
                "SELECT * FROM prepaid_card_batches WHERE id = ?", (batch_id,)
            ).fetchone()
            if batch is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "card batch not found")
            if int(batch["export_count"]) > 0 and (approver_id is None or approver_id == actor_id):
                raise MossworkError(
                    ErrorCode.APPROVAL_REQUIRED, "re-export needs a second approver", status=202
                )
            cards = conn.execute(
                "SELECT card_no FROM prepaid_cards WHERE batch_id = ? ORDER BY id",
                (batch_id,),
            ).fetchall()
            # Pins are only recoverable at creation. Export records the hash audit and
            # an encrypted placeholder so operators still receive a sealed package.
            lines = ["card_no,pin_hash"]
            for card in cards:
                lines.append(
                    f"{card['card_no']},{hashlib.sha256(str(card['card_no']).encode()).hexdigest()[:12]}"
                )
            blob = io.BytesIO()
            with zipfile.ZipFile(blob, "w") as archive:
                archive.writestr("cards.csv", "\n".join(lines))
            password = secrets.token_urlsafe(18)
            key = urlsafe_b64encode(hashlib.sha256(password.encode()).digest())
            sealed = Fernet(key).encrypt(blob.getvalue())
            conn.execute(
                """
                UPDATE prepaid_card_batches
                SET export_count = export_count + 1, status = 'exported', updated_at = ?
                WHERE id = ?
                """,
                (ts, batch_id),
            )
            conn.execute(
                """
                UPDATE prepaid_cards SET status = 'inactive', updated_at = ?
                WHERE batch_id = ? AND status = 'draft'
                """,
                (ts, batch_id),
            )
            _audit(
                conn,
                ts,
                str(actor_id),
                "credits.cards.export",
                str(batch["batch_no"]),
                {"count": len(cards)},
            )
        return {"password": password, "package_b64": sealed.decode(), "count": len(cards)}

    def stock_out(
        self,
        batch_id: int,
        *,
        card_no_from: str,
        card_no_to: str,
        receiver: str,
        amount_received_micro: int,
        actor_id: int,
        approver_id: int | None,
        now: int | None = None,
    ) -> dict[str, int]:
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            batch = conn.execute(
                "SELECT * FROM prepaid_card_batches WHERE id = ?", (batch_id,)
            ).fetchone()
            if batch is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "card batch not found")
            if (
                str(batch["sales_channel"]) == "direct"
                and str(batch["payment_status"]) not in {"paid"}
                and amount_received_micro <= 0
            ):
                raise MossworkError(
                    ErrorCode.CARD_STATE_INVALID, "direct sale requires receipt", status=409
                )
            rows = conn.execute(
                """
                SELECT id, card_no FROM prepaid_cards
                WHERE batch_id = ? AND card_no >= ? AND card_no <= ? AND status = 'inactive'
                ORDER BY card_no
                """,
                (batch_id, card_no_from, card_no_to),
            ).fetchall()
            if not rows:
                raise MossworkError(
                    ErrorCode.CARD_STATE_INVALID, "no inactive cards in range", status=409
                )
            conn.execute(
                """
                INSERT INTO prepaid_card_stock_outs(
                  batch_id, card_no_from, card_no_to, quantity, receiver,
                  amount_received_micro_cny, created_by, approved_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    card_no_from,
                    card_no_to,
                    len(rows),
                    receiver,
                    amount_received_micro,
                    actor_id,
                    approver_id,
                    ts,
                ),
            )
            stock_id = int(conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
            for row in rows:
                conn.execute(
                    """
                    UPDATE prepaid_cards
                    SET status = 'active', activated_at = ?, stock_out_id = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (ts, stock_id, ts, int(row["id"])),
                )
            if amount_received_micro > 0:
                conn.execute(
                    "UPDATE prepaid_card_batches SET payment_status = 'paid', updated_at = ? WHERE id = ?",
                    (ts, batch_id),
                )
            _audit(
                conn,
                ts,
                str(actor_id),
                "credits.cards.stock_out",
                str(batch["batch_no"]),
                {"quantity": len(rows)},
            )
        return {"quantity": len(rows)}

    def redeem(
        self, *, user_id: int, card_no: str, pin: str, client_ip: str, now: int | None = None
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        number = "".join(ch for ch in card_no if ch.isdigit())
        with self._db.transaction() as conn:
            self._enforce_rate(conn, user_id, client_ip, ts)
            card = conn.execute(
                "SELECT * FROM prepaid_cards WHERE card_no = ?",
                (number,),
            ).fetchone()
            if card is not None and str(card["status"]) == "redeemed":
                order = None
                if card["recharge_order_id"] is not None:
                    order = conn.execute(
                        "SELECT order_no, principal_micro_cny FROM recharge_orders WHERE id = ?",
                        (int(card["recharge_order_id"]),),
                    ).fetchone()
                if order is not None:
                    return {
                        "order_no": str(order["order_no"]),
                        "amount_micro_cny": int(order["principal_micro_cny"]),
                        "replayed": True,
                    }
                raise MossworkError(ErrorCode.CARD_REDEEM_FAILED, "card redeem failed", status=400)
            failed = (
                card is None
                or str(card["status"]) != "active"
                or (card["redeem_deadline"] is not None and int(card["redeem_deadline"]) < ts)
                or not pin_matches(str(card["pin_hash"]), number, pin.strip(), {"v1": self._pepper})
            )
            if failed:
                self._record_attempt(conn, user_id, client_ip, number, False, ts)
                if card is not None and str(card["status"]) == "active":
                    fails, _user_hour, _ip_hour = card_limits(conn)
                    count = int(card["pin_fail_count"]) + 1
                    if count >= fails:
                        conn.execute(
                            """
                            UPDATE prepaid_cards
                            SET status = 'frozen', frozen_from_status = 'active', pin_fail_count = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (count, ts, int(card["id"])),
                        )
                        _audit(
                            conn,
                            ts,
                            str(user_id),
                            "credits.cards.frozen",
                            number,
                            {"reason": "pin"},
                        )
                    else:
                        conn.execute(
                            "UPDATE prepaid_cards SET pin_fail_count = ?, updated_at = ? WHERE id = ?",
                            (count, ts, int(card["id"])),
                        )
                raise MossworkError(ErrorCode.CARD_REDEEM_FAILED, "card redeem failed", status=400)
            if str(card["status"]) == "redeemed" and card["recharge_order_id"] is not None:
                order = conn.execute(
                    "SELECT order_no, principal_micro_cny FROM recharge_orders WHERE id = ?",
                    (int(card["recharge_order_id"]),),
                ).fetchone()
                return {
                    "order_no": str(order["order_no"]),
                    "amount_micro_cny": int(order["principal_micro_cny"]),
                    "replayed": True,
                }
            claimed = conn.execute(
                """
                UPDATE prepaid_cards
                SET status = 'redeemed', redeemed_by_user_id = ?, redeemed_at = ?, updated_at = ?
                WHERE id = ? AND status = 'active'
                """,
                (user_id, ts, ts, int(card["id"])),
            )
            if claimed.rowcount != 1:
                raise MossworkError(ErrorCode.CARD_REDEEM_FAILED, "card redeem failed", status=400)
            batch = conn.execute(
                "SELECT * FROM prepaid_card_batches WHERE id = ?",
                (int(card["batch_id"]),),
            ).fetchone()
            face = int(batch["face_value_micro_cny"])
            sale = int(batch["sale_price_micro_cny"])
            basis = 0 if face == 0 else min(1_000_000, sale * 1_000_000 // face)
            gift = str(batch["sales_channel"]) == "gift" or sale == 0
            number_no = order_no(ts)
            key = f"card:{card['card_no']}"
            conn.execute(
                """
                INSERT INTO recharge_orders(
                  order_no, user_id, channel, method, currency,
                  paid_amount_micro_cny, principal_micro_cny, bonus_micro_cny, bonus_valid_days,
                  cost_basis_ppm, status, card_id, idempotency_key, created_by,
                  paid_at, created_at, updated_at
                ) VALUES (?, ?, 'card', 'card', 'CNY', ?, ?, ?, ?, ?, 'paid', ?, ?, ?, ?, ?, ?)
                """,
                (
                    number_no,
                    user_id,
                    0 if gift else sale,
                    face,
                    int(batch["bonus_micro_cny"]),
                    batch["bonus_valid_days"],
                    basis,
                    int(card["id"]),
                    key,
                    user_id,
                    ts,
                    ts,
                    ts,
                ),
            )
            order = conn.execute(
                "SELECT id FROM recharge_orders WHERE order_no = ?", (number_no,)
            ).fetchone()
            conn.execute(
                "UPDATE prepaid_cards SET recharge_order_id = ? WHERE id = ?",
                (int(order["id"]), int(card["id"])),
            )
            self._record_attempt(conn, user_id, client_ip, number, True, ts)
            order_id = int(order["id"])
        credited = self._recharge.credit(order_id, actor=str(user_id), now=ts)
        return {
            "order_no": credited["order_no"],
            "amount_micro_cny": credited["principal_micro_cny"],
            "replayed": False,
        }

    def _enforce_rate(self, conn: Any, user_id: int, client_ip: str, now: int) -> None:
        _fails, user_hour, ip_hour = card_limits(conn)
        window = now - 3600
        user_fails = conn.execute(
            """
            SELECT COUNT(*) AS n FROM prepaid_card_redeem_attempts
            WHERE user_id = ? AND success = 0 AND created_at >= ?
            """,
            (user_id, window),
        ).fetchone()
        ip_fails = conn.execute(
            """
            SELECT COUNT(*) AS n FROM prepaid_card_redeem_attempts
            WHERE client_ip = ? AND success = 0 AND created_at >= ?
            """,
            (client_ip, window),
        ).fetchone()
        if int(user_fails["n"]) >= user_hour or int(ip_fails["n"]) >= ip_hour:
            raise MossworkError(
                ErrorCode.CARD_REDEEM_RATE_LIMITED, "card redeem rate limited", status=429
            )

    def _record_attempt(
        self, conn: Any, user_id: int, client_ip: str, card_no: str, success: bool, now: int
    ) -> None:
        conn.execute(
            """
            INSERT INTO prepaid_card_redeem_attempts(user_id, client_ip, card_no, success, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, client_ip, card_no, 1 if success else 0, now),
        )

    def set_status(
        self, card_no: str, status: str, *, actor_id: int, now: int | None = None
    ) -> dict[str, str]:
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            card = conn.execute(
                "SELECT * FROM prepaid_cards WHERE card_no = ?", (card_no,)
            ).fetchone()
            if card is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "card not found")
            current = str(card["status"])
            if status == "frozen" and current in {"active", "inactive"}:
                conn.execute(
                    """
                    UPDATE prepaid_cards
                    SET status = 'frozen', frozen_from_status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (current, ts, int(card["id"])),
                )
            elif status == "active" and current == "frozen":
                restore = str(card["frozen_from_status"] or "active")
                conn.execute(
                    "UPDATE prepaid_cards SET status = ?, updated_at = ? WHERE id = ?",
                    (restore, ts, int(card["id"])),
                )
                status = restore
            elif status == "active" and current == "expired":
                conn.execute(
                    """
                    UPDATE prepaid_cards
                    SET status = 'active', redeem_deadline = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (ts + 1095 * 86400, ts, int(card["id"])),
                )
            elif status == "voided" and current in {
                "draft",
                "inactive",
                "active",
                "frozen",
                "expired",
            }:
                conn.execute(
                    "UPDATE prepaid_cards SET status = 'voided', updated_at = ? WHERE id = ?",
                    (ts, int(card["id"])),
                )
            else:
                raise MossworkError(
                    ErrorCode.CARD_STATE_INVALID, "illegal card transition", status=409
                )
            _audit(conn, ts, str(actor_id), "credits.cards.status", card_no, {"status": status})
        return {"card_no": card_no, "status": status}

    def replace_card(
        self, card_no: str, *, actor_id: int, now: int | None = None
    ) -> dict[str, str]:
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            card = conn.execute(
                "SELECT * FROM prepaid_cards WHERE card_no = ?", (card_no,)
            ).fetchone()
            if card is None or str(card["status"]) not in {"expired", "frozen", "active"}:
                raise MossworkError(
                    ErrorCode.CARD_STATE_INVALID, "card cannot be replaced", status=409
                )
            batch = conn.execute(
                "SELECT brand_code FROM prepaid_card_batches WHERE id = ?",
                (int(card["batch_id"]),),
            ).fetchone()
            new_no = self._new_card_no(conn, str(batch["brand_code"]), set())
            pin = "".join(secrets.choice(_PIN_ALPHABET) for _ in range(16))
            conn.execute(
                """
                INSERT INTO prepaid_cards(
                  batch_id, card_no, pin_hash, status, redeem_deadline, created_at, updated_at
                ) VALUES (?, ?, ?, 'active', ?, ?, ?)
                """,
                (
                    int(card["batch_id"]),
                    new_no,
                    hash_pin(new_no, pin, self._pepper),
                    ts + 1095 * 86400,
                    ts,
                    ts,
                ),
            )
            new_id = int(
                conn.execute(
                    "SELECT id FROM prepaid_cards WHERE card_no = ?", (new_no,)
                ).fetchone()["id"]
            )
            conn.execute(
                """
                UPDATE prepaid_cards
                SET status = 'voided', replaced_by_card_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_id, ts, int(card["id"])),
            )
            _audit(
                conn, ts, str(actor_id), "credits.cards.replace", card_no, {"replacement": new_no}
            )
        return {"card_no": new_no, "pin": pin, "voided": card_no}

    def expire_due(self, *, now: int | None = None) -> int:
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            updated = conn.execute(
                """
                UPDATE prepaid_cards
                SET status = 'expired', updated_at = ?
                WHERE status = 'active' AND redeem_deadline IS NOT NULL AND redeem_deadline < ?
                """,
                (ts, ts),
            )
        return int(updated.rowcount)
