"""Unified recharge orders and the single credit(order) gate."""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from octop.infra.credits.billing import (
    PAID_EXPIRES_AT,
    _insert_ledger,
    fefo_debit,
    format_cny,
    grant_credit,
    lock_account,
    net_balance,
    spendable_micro,
)
from octop.infra.credits.policy import (
    allow_same_actor,
    approval_threshold_micro,
    auto_credit_on_paid,
    bonus_ratio_cap_ppm,
    daily_online_cap_micro,
    deduct_used_bonus,
    online_amount_bounds,
    recharge_packages,
    writeoff_threshold_micro,
)
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.payments import provider_for

_ONLINE_METHODS = {
    "wechat_native",
    "wechat_h5",
    "alipay_page",
    "alipay_wap",
    "airwallex",
    "stripe",
    "mock",
}
_OFFLINE_METHODS = {
    "bank_transfer",
    "wechat_offline",
    "alipay_offline",
    "cash",
    "agent_on_behalf",
}


_SHANGHAI = ZoneInfo("Asia/Shanghai")


def shanghai_month_bounds(month: str) -> tuple[int, int]:
    year, month_n = (int(part) for part in month.split("-"))
    start = datetime(year, month_n, 1, tzinfo=_SHANGHAI)
    if month_n == 12:
        end = datetime(year + 1, 1, 1, tzinfo=_SHANGHAI)
    else:
        end = datetime(year, month_n + 1, 1, tzinfo=_SHANGHAI)
    return int(start.timestamp()), int(end.timestamp())


def shanghai_day_start(ts: int) -> int:
    """Unix time of 00:00 on the Asia/Shanghai calendar day containing ``ts``."""
    local = datetime.fromtimestamp(ts, _SHANGHAI)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp())


def order_no(now: int) -> str:
    stamp = datetime.fromtimestamp(now, UTC).strftime("%Y%m%d")
    return f"RC{stamp}{secrets.token_hex(4).upper()}"


def _audit(
    conn: Any, now: int, actor: str, action: str, target: str, payload: dict[str, Any]
) -> None:
    conn.execute(
        "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
        (now, actor, action, target, json.dumps(payload, ensure_ascii=False, sort_keys=True)),
    )


def _order_dict(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "order_no": str(row["order_no"]),
        "user_id": int(row["user_id"]),
        "channel": str(row["channel"]),
        "method": str(row["method"]),
        "status": str(row["status"]),
        "paid_amount_micro_cny": int(row["paid_amount_micro_cny"]),
        "principal_micro_cny": int(row["principal_micro_cny"]),
        "bonus_micro_cny": int(row["bonus_micro_cny"]),
        "paid_amount_cny": format_cny(int(row["paid_amount_micro_cny"])),
        "principal_cny": format_cny(int(row["principal_micro_cny"])),
        "bonus_cny": format_cny(int(row["bonus_micro_cny"])),
        "payment_ref": row["payment_ref"],
        "currency": str(row["currency"]),
        "cost_basis_ppm": int(row["cost_basis_ppm"]),
        "refunded_micro_cny": int(row["refunded_micro_cny"]),
        "created_at": int(row["created_at"]),
        "expire_at": row["expire_at"],
    }


class RechargeService:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def _load_key(self, conn: Any, key: str) -> Any:
        return conn.execute(
            "SELECT * FROM recharge_orders WHERE idempotency_key = ?",
            (key,),
        ).fetchone()

    def _same(self, row: Any, **expected: Any) -> bool:
        for field, value in expected.items():
            current = row[field]
            if value is None:
                continue
            if str(current) != str(value):
                return False
        return True

    def create_online(
        self,
        *,
        user_id: int,
        amount_micro: int,
        provider: str,
        idempotency_key: str,
        now: int | None = None,
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        if provider not in _ONLINE_METHODS:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID, "unknown payment provider", status=400
            )
        with self._db.transaction() as conn:
            prior = self._load_key(conn, idempotency_key)
            if prior is not None:
                if not self._same(
                    prior,
                    user_id=user_id,
                    principal_micro_cny=amount_micro,
                    method=provider,
                    channel="online",
                ):
                    raise MossworkError(
                        ErrorCode.IDEMPOTENCY_CONFLICT, "idempotency conflict", status=409
                    )
                return _order_dict(prior)
            low, high = online_amount_bounds(conn)
            if amount_micro < low or amount_micro > high:
                raise MossworkError(
                    ErrorCode.RECHARGE_LIMIT_EXCEEDED, "recharge amount out of range", status=429
                )
            day_start = shanghai_day_start(ts)
            spent = conn.execute(
                """
                SELECT COALESCE(SUM(principal_micro_cny), 0) AS total
                FROM recharge_orders
                WHERE user_id = ? AND channel = 'online' AND status NOT IN ('voided', 'closed')
                  AND created_at >= ?
                """,
                (user_id, day_start),
            ).fetchone()
            if int(spent["total"]) + amount_micro > daily_online_cap_micro(conn):
                raise MossworkError(
                    ErrorCode.RECHARGE_LIMIT_EXCEEDED, "daily recharge cap", status=429
                )
            account = conn.execute(
                "SELECT status FROM credit_accounts WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if account is not None and str(account["status"]) == "frozen":
                raise MossworkError(ErrorCode.CREDIT_ACCOUNT_FROZEN, "credit account frozen")
            bonus, bonus_days = _package_bonus(conn, amount_micro)
            number = order_no(ts)
            conn.execute(
                """
                INSERT INTO recharge_orders(
                  order_no, user_id, channel, method, trigger, currency,
                  paid_amount_micro_cny, principal_micro_cny, bonus_micro_cny, bonus_valid_days,
                  status, idempotency_key, created_by, expire_at, created_at, updated_at
                ) VALUES (?, ?, 'online', ?, 'manual', 'CNY', ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)
                """,
                (
                    number,
                    user_id,
                    provider,
                    amount_micro,
                    amount_micro,
                    bonus,
                    bonus_days,
                    idempotency_key,
                    user_id,
                    ts + 15 * 60,
                    ts,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM recharge_orders WHERE order_no = ?", (number,)
            ).fetchone()
            conn.execute(
                """
                INSERT INTO payment_transactions(
                  order_id, provider, provider_txn_id, kind, amount_minor, currency,
                  status, created_at, updated_at
                ) VALUES (?, ?, ?, 'payment', ?, 'CNY', 'pending', ?, ?)
                """,
                (int(row["id"]), provider, f"mock-{number}", amount_micro, ts, ts),
            )
        payload = _order_dict(row)
        payload["payment"] = {
            "provider": provider,
            "code_url": f"mock://pay/{number}",
            "order_no": number,
        }
        return payload

    def create_offline(
        self,
        *,
        user_id: int,
        principal_micro: int,
        paid_micro: int,
        method: str,
        payment_ref: str,
        payer_name: str,
        proof_file_ids: list[str],
        idempotency_key: str,
        actor_id: int,
        bonus_micro: int = 0,
        bonus_valid_days: int = 365,
        note: str = "",
        now: int | None = None,
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        if method not in _OFFLINE_METHODS:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID, "unknown offline method", status=400
            )
        if not payment_ref.strip() or not payer_name.strip() or not proof_file_ids:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID, "payment proof is required", status=400
            )
        if principal_micro <= 0 or paid_micro < 0 or bonus_micro < 0:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID, "invalid recharge amount", status=400
            )
        with self._db.transaction() as conn:
            prior = self._load_key(conn, idempotency_key)
            if prior is not None:
                if not self._same(
                    prior,
                    user_id=user_id,
                    principal_micro_cny=principal_micro,
                    payment_ref=payment_ref,
                ):
                    raise MossworkError(
                        ErrorCode.IDEMPOTENCY_CONFLICT, "idempotency conflict", status=409
                    )
                return _order_dict(prior)
            taken = conn.execute(
                "SELECT id FROM recharge_orders WHERE payment_ref = ?",
                (payment_ref,),
            ).fetchone()
            if taken is not None:
                raise MossworkError(
                    ErrorCode.PAYMENT_REF_DUPLICATE, "payment reference already used", status=409
                )
            number = order_no(ts)
            conn.execute(
                """
                INSERT INTO recharge_orders(
                  order_no, user_id, channel, method, currency,
                  paid_amount_micro_cny, principal_micro_cny, bonus_micro_cny, bonus_valid_days,
                  status, payment_ref, payer_name, proof_file_ids_json, idempotency_key,
                  note, created_by, created_at, updated_at
                ) VALUES (?, ?, 'offline', ?, 'CNY', ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    number,
                    user_id,
                    method,
                    paid_micro,
                    principal_micro,
                    bonus_micro,
                    bonus_valid_days,
                    payment_ref,
                    payer_name,
                    json.dumps(proof_file_ids),
                    idempotency_key,
                    note,
                    actor_id,
                    ts,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM recharge_orders WHERE order_no = ?", (number,)
            ).fetchone()
            _audit(conn, ts, str(actor_id), "credits.recharge.create", number, {"user_id": user_id})
        return _order_dict(row)

    def confirm_paid(
        self,
        order_id: int,
        *,
        actor_id: int,
        payment_ref: str | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        approval_id: int | None = None
        with self._db.transaction() as conn:
            order = conn.execute(
                "SELECT * FROM recharge_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if order is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "recharge order not found")
            if str(order["status"]) == "credited":
                return _order_dict(order)
            if str(order["status"]) != "pending":
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID, "order is not pending", status=409
                )
            ref = payment_ref or order["payment_ref"]
            if not ref:
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID, "payment reference is required", status=400
                )
            needs_second = _needs_second_actor(conn, order)
            creator = order["created_by"]
            if (
                needs_second
                and not allow_same_actor(conn)
                and creator is not None
                and int(creator) == actor_id
            ):
                existing = conn.execute(
                    """
                    SELECT id FROM credit_approval_requests
                    WHERE kind = 'recharge_confirm' AND target_type = 'recharge_order'
                      AND target_id = ? AND status = 'pending'
                    """,
                    (order_id,),
                ).fetchone()
                if existing is not None:
                    approval_id = int(existing["id"])
                else:
                    approval = conn.execute(
                        """
                        INSERT INTO credit_approval_requests(
                          kind, target_type, target_id, status, requested_by, payload_json, created_at
                        ) VALUES ('recharge_confirm', 'recharge_order', ?, 'pending', ?, ?, ?)
                        RETURNING id
                        """,
                        (
                            order_id,
                            actor_id,
                            json.dumps(
                                {"kind": "recharge", "order_id": order_id}, ensure_ascii=False
                            ),
                            ts,
                        ),
                    ).fetchone()
                    approval_id = int(approval["id"])
                _audit(
                    conn,
                    ts,
                    str(actor_id),
                    "credits.approval.pending",
                    str(order_id),
                    {"approval_id": approval_id},
                )
            else:
                conn.execute(
                    """
                    UPDATE recharge_orders
                    SET status = 'paid', payment_ref = ?, paid_confirmed_by = ?, paid_at = ?, updated_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (ref, actor_id, ts, ts, order_id),
                )
                conn.execute(
                    """
                    UPDATE credit_approval_requests
                    SET status = 'approved', resolved_by = ?, resolved_at = ?
                    WHERE kind = 'recharge_confirm' AND target_type = 'recharge_order'
                      AND target_id = ? AND status = 'pending' AND requested_by <> ?
                    """,
                    (actor_id, ts, order_id, actor_id),
                )
                if auto_credit_on_paid(conn):
                    return self.credit(order_id, actor=str(actor_id), now=ts, conn=conn)
                row = conn.execute(
                    "SELECT * FROM recharge_orders WHERE id = ?", (order_id,)
                ).fetchone()
                return _order_dict(row)
        raise MossworkError(
            ErrorCode.APPROVAL_REQUIRED,
            "second approver required",
            status=202,
            details={"approval_id": approval_id},
        )

    def credit(
        self, order_id: int, *, actor: str, now: int | None = None, conn: Any | None = None
    ) -> dict[str, Any]:
        """The only function that posts a paid or bonus grant for a recharge order."""
        ts = now if now is not None else now_ts()
        if conn is not None:
            return self._credit_locked(conn, order_id, actor, ts)
        with self._db.transaction() as owned:
            return self._credit_locked(owned, order_id, actor, ts)

    def _credit_locked(self, conn: Any, order_id: int, actor: str, ts: int) -> dict[str, Any]:
        order = conn.execute("SELECT * FROM recharge_orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "recharge order not found")
        if str(order["status"]) == "credited":
            return _order_dict(order)
        if str(order["status"]) != "paid":
            raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "order is not paid", status=409)
        updated = conn.execute(
            """
                UPDATE recharge_orders
                SET status = 'credited', credited_at = ?, updated_at = ?
                WHERE id = ? AND status = 'paid'
                """,
            (ts, ts, order_id),
        )
        if updated.rowcount != 1:
            row = conn.execute("SELECT * FROM recharge_orders WHERE id = ?", (order_id,)).fetchone()
            return _order_dict(row)
        user_id = int(order["user_id"])
        lock_account(conn, user_id, ts, self._db.dialect)
        gift = int(order["paid_amount_micro_cny"]) == 0 and str(order["channel"]) == "card"
        meta = {"channel": str(order["channel"]), "order_no": str(order["order_no"])}
        if not gift:
            grant_credit(
                conn,
                user_id=user_id,
                amount=int(order["principal_micro_cny"]),
                expires_at=PAID_EXPIRES_AT,
                source="prepaid_card" if str(order["channel"]) == "card" else "topup",
                kind="topup",
                now=ts,
                meta=meta,
                bucket="paid",
                refundable=1,
                recharge_order_id=order_id,
                cost_basis_ppm=int(order["cost_basis_ppm"]),
                dialect=self._db.dialect,
            )
        bonus = int(order["bonus_micro_cny"])
        if bonus > 0 or gift:
            amount = bonus if not gift else int(order["principal_micro_cny"])
            days = int(order["bonus_valid_days"] or 365)
            grant_credit(
                conn,
                user_id=user_id,
                amount=amount,
                expires_at=ts + days * 86400,
                source="card_bonus" if str(order["channel"]) == "card" else "topup_bonus",
                kind="bonus",
                now=ts,
                meta=meta,
                bucket="bonus",
                recharge_order_id=order_id,
                dialect=self._db.dialect,
            )
        _audit(conn, ts, actor, "credits.recharge.credit", str(order["order_no"]), meta)
        row = conn.execute("SELECT * FROM recharge_orders WHERE id = ?", (order_id,)).fetchone()
        return _order_dict(row)

    def void(self, order_id: int, *, actor_id: int, now: int | None = None) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            updated = conn.execute(
                """
                UPDATE recharge_orders
                SET status = 'voided', voided_at = ?, updated_at = ?
                WHERE id = ? AND status IN ('pending', 'paid')
                """,
                (ts, ts, order_id),
            )
            if updated.rowcount != 1:
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID, "order cannot be voided", status=409
                )
            _audit(conn, ts, str(actor_id), "credits.recharge.void", str(order_id), {})
            row = conn.execute("SELECT * FROM recharge_orders WHERE id = ?", (order_id,)).fetchone()
        return _order_dict(row)

    def reverse(
        self, order_id: int, *, actor_id: int, reason: str, now: int | None = None
    ) -> dict[str, Any]:
        """Book a no-payout reversal against the order's remaining paid principal."""
        ts = now if now is not None else now_ts()
        if len(reason.strip()) < 5:
            raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "reason is required", status=400)
        with self._db.connect() as conn:
            order = conn.execute(
                "SELECT * FROM recharge_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if order is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "recharge order not found")
            amount = self.refundable(conn, order)
        if amount <= 0:
            raise MossworkError(
                ErrorCode.REFUND_EXCEEDS_REFUNDABLE, "nothing to reverse", status=409
            )
        return self.request_refund(
            order_id,
            amount_micro=amount,
            reason=reason,
            actor_id=actor_id,
            idempotency_key=f"reverse-{order_id}-{ts}",
            payout_method="reversal",
            identity_verified=True,
            payee_name="reversal",
            now=ts,
        )

    def refundable(self, conn: Any, order: Any) -> int:
        grant = conn.execute(
            """
            SELECT initial_micro_cny, remaining_micro_cny
            FROM credit_grants
            WHERE recharge_order_id = ? AND bucket = 'paid'
            """,
            (int(order["id"]),),
        ).fetchone()
        if grant is None:
            return 0
        remaining = int(grant["remaining_micro_cny"])
        unrefunded = int(order["principal_micro_cny"]) - int(order["refunded_micro_cny"])
        _available, _status, reserved, debt = spendable_micro(conn, int(order["user_id"]))
        room = remaining - reserved - debt
        return max(0, min(unrefunded, remaining, room))

    def request_refund(
        self,
        order_id: int,
        *,
        amount_micro: int,
        reason: str,
        actor_id: int,
        idempotency_key: str,
        payout_method: str = "original",
        identity_verified: bool = False,
        payee_name: str = "",
        now: int | None = None,
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        if len(reason.strip()) < 5:
            raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "reason is required", status=400)
        with self._db.transaction() as conn:
            prior = conn.execute(
                "SELECT * FROM credit_refunds WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if prior is not None:
                if int(prior["amount_micro_cny"]) != amount_micro:
                    raise MossworkError(
                        ErrorCode.IDEMPOTENCY_CONFLICT, "idempotency conflict", status=409
                    )
                return {
                    "id": int(prior["id"]),
                    "status": str(prior["status"]),
                    "refund_no": str(prior["refund_no"]),
                }
            order = conn.execute(
                "SELECT * FROM recharge_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if order is None or str(order["status"]) not in {
                "credited",
                "partially_refunded",
                "refunding",
            }:
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID, "order is not refundable", status=409
                )
            if debt_blocks(conn, int(order["user_id"])) and not identity_verified:
                pass
            allowed = self.refundable(conn, order)
            if amount_micro > allowed:
                raise MossworkError(
                    ErrorCode.REFUND_EXCEEDS_REFUNDABLE,
                    "refund exceeds refundable principal",
                    status=409,
                    details={"refundable_micro_cny": allowed},
                )
            number = f"RF{order_no(ts)[2:]}"
            conn.execute(
                """
                INSERT INTO credit_refunds(
                  order_id, user_id, amount_micro_cny, payout_method, status, reason,
                  refund_no, idempotency_key, requested_by, identity_verified, payee_name, created_at
                ) VALUES (?, ?, ?, ?, 'requested', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    int(order["user_id"]),
                    amount_micro,
                    payout_method,
                    reason,
                    number,
                    idempotency_key,
                    actor_id,
                    1 if identity_verified else 0,
                    payee_name,
                    ts,
                ),
            )
            conn.execute(
                "UPDATE recharge_orders SET status = 'refunding', updated_at = ? WHERE id = ?",
                (ts, order_id),
            )
            refund = conn.execute(
                "SELECT * FROM credit_refunds WHERE refund_no = ?",
                (number,),
            ).fetchone()
        return {
            "id": int(refund["id"]),
            "status": "requested",
            "refund_no": str(refund["refund_no"]),
            "refundable_micro_cny": allowed,
        }

    def approve_refund(
        self, refund_id: int, *, actor_id: int, now: int | None = None
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            refund = conn.execute(
                "SELECT * FROM credit_refunds WHERE id = ?", (refund_id,)
            ).fetchone()
            if refund is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "refund not found")
            if str(refund["status"]) in {"approved", "paid"}:
                return {
                    "id": refund_id,
                    "status": str(refund["status"]),
                    "refund_no": str(refund["refund_no"]),
                }
            if str(refund["status"]) != "requested":
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID, "refund cannot be approved", status=409
                )
            if refund["requested_by"] is not None and int(refund["requested_by"]) == actor_id:
                raise MossworkError(
                    ErrorCode.FORBIDDEN,
                    "approver must differ from requester",
                    status=403,
                )
            order = conn.execute(
                "SELECT * FROM recharge_orders WHERE id = ?",
                (int(refund["order_id"]),),
            ).fetchone()
            amount = int(refund["amount_micro_cny"])
            allowed = self.refundable(conn, order)
            if amount > allowed:
                raise MossworkError(
                    ErrorCode.REFUND_EXCEEDS_REFUNDABLE,
                    "refund exceeds refundable principal",
                    status=409,
                    details={"refundable_micro_cny": allowed},
                )
            user_id = int(order["user_id"])
            lock_account(conn, user_id, ts, self._db.dialect)
            debt = conn.execute(
                "SELECT debt_micro_cny FROM credit_accounts WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            repay = min(amount, int(debt["debt_micro_cny"])) if debt is not None else 0
            cash = amount - repay
            if repay:
                fefo_debit(
                    conn,
                    user_id=user_id,
                    amount=repay,
                    kind="refund",
                    now=ts,
                    bucket="paid",
                    recharge_order_id=int(order["id"]),
                    dialect=self._db.dialect,
                    meta={"reason": "debt_before_refund", "order_id": int(order["id"])},
                )
                conn.execute(
                    "UPDATE credit_accounts SET debt_micro_cny = debt_micro_cny - ?, updated_at = ? WHERE user_id = ?",
                    (repay, ts, user_id),
                )
                _insert_ledger(
                    conn,
                    user_id=user_id,
                    grant_id=None,
                    campaign_id=None,
                    usage_log_id=None,
                    kind="debt_repay",
                    delta=repay,
                    balance_after=net_balance(conn, user_id),
                    model_ref=None,
                    pricing_id=None,
                    meta={"reason": "refund_debt", "order_id": int(order["id"])},
                    now=ts,
                )
            if cash:
                fefo_debit(
                    conn,
                    user_id=user_id,
                    amount=cash,
                    kind="refund",
                    now=ts,
                    bucket="paid",
                    recharge_order_id=int(order["id"]),
                    dialect=self._db.dialect,
                    meta={"reason": "refund", "order_id": int(order["id"]), "refund_id": refund_id},
                )
            claw = _clawback_bonus(conn, order, amount, ts, self._db.dialect)
            refunded = int(order["refunded_micro_cny"]) + amount
            status = (
                "refunded"
                if refunded >= int(order["principal_micro_cny"])
                else "partially_refunded"
            )
            conn.execute(
                """
                UPDATE recharge_orders
                SET refunded_micro_cny = ?, status = ?, updated_at = ?
                WHERE id = ?
                """,
                (refunded, status, ts, int(order["id"])),
            )
            conn.execute(
                """
                UPDATE credit_refunds
                SET status = 'approved', approved_by = ?, approved_at = ?, bonus_clawback_micro_cny = ?
                WHERE id = ?
                """,
                (actor_id, ts, claw, refund_id),
            )
            _audit(
                conn,
                ts,
                str(actor_id),
                "credits.refund.approve",
                str(refund["refund_no"]),
                {"amount": amount},
            )
        return {
            "id": refund_id,
            "status": "approved",
            "order_status": status,
            "refundable_was": allowed,
        }

    def mark_refund_paid(
        self, refund_id: int, *, payout_ref: str, actor_id: int, now: int | None = None
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            updated = conn.execute(
                """
                UPDATE credit_refunds
                SET status = 'paid', payout_ref = ?, paid_at = ?
                WHERE id = ? AND status = 'approved'
                """,
                (payout_ref, ts, refund_id),
            )
            if updated.rowcount != 1:
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID, "refund is not approved", status=409
                )
            _audit(
                conn,
                ts,
                str(actor_id),
                "credits.refund.paid",
                str(refund_id),
                {"payout_ref": payout_ref},
            )
        return {"id": refund_id, "status": "paid"}

    def reject_refund(
        self, refund_id: int, *, actor_id: int, now: int | None = None
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            refund = conn.execute(
                "SELECT * FROM credit_refunds WHERE id = ?", (refund_id,)
            ).fetchone()
            if refund is None or str(refund["status"]) != "requested":
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID, "refund cannot be rejected", status=409
                )
            conn.execute(
                "UPDATE credit_refunds SET status = 'rejected', approved_by = ?, approved_at = ? WHERE id = ?",
                (actor_id, ts, refund_id),
            )
            conn.execute(
                """
                UPDATE recharge_orders SET status = 'credited', updated_at = ?
                WHERE id = ? AND status = 'refunding'
                """,
                (ts, int(refund["order_id"])),
            )
        return {"id": refund_id, "status": "rejected"}

    def writeoff(
        self, user_id: int, *, amount_micro: int, reason: str, actor_id: int, now: int | None = None
    ) -> dict[str, int]:
        ts = now if now is not None else now_ts()
        if len(reason.strip()) < 5:
            raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "reason is required", status=400)
        with self._db.transaction() as conn:
            account = lock_account(conn, user_id, ts, self._db.dialect)
            debt = int(account["debt_micro_cny"])
            if amount_micro <= 0 or amount_micro > debt:
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID, "writeoff exceeds debt", status=400
                )
            if amount_micro >= writeoff_threshold_micro(conn) and not allow_same_actor(conn):
                raise MossworkError(
                    ErrorCode.APPROVAL_REQUIRED, "second approver required", status=202
                )
            conn.execute(
                "UPDATE credit_accounts SET debt_micro_cny = debt_micro_cny - ?, updated_at = ? WHERE user_id = ?",
                (amount_micro, ts, user_id),
            )
            _insert_ledger(
                conn,
                user_id=user_id,
                grant_id=None,
                campaign_id=None,
                usage_log_id=None,
                kind="writeoff",
                delta=amount_micro,
                balance_after=net_balance(conn, user_id),
                model_ref=None,
                pricing_id=None,
                meta={"reason": reason, "actor": actor_id},
                now=ts,
            )
            _audit(
                conn,
                ts,
                str(actor_id),
                "credits.debt.writeoff",
                str(user_id),
                {"amount": amount_micro},
            )
            available, _status, _reserved, remaining_debt = spendable_micro(conn, user_id)
        return {
            "written_off_micro_cny": amount_micro,
            "debt_micro_cny": remaining_debt,
            "available_micro_cny": available,
        }

    def list_orders(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM recharge_orders ORDER BY created_at DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [_order_dict(row) for row in rows]

    def list_refunds(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM credit_refunds
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "order_id": int(row["order_id"]),
                "refund_no": str(row["refund_no"]),
                "status": str(row["status"]),
                "amount_micro_cny": int(row["amount_micro_cny"]),
                "amount_cny": format_cny(int(row["amount_micro_cny"])),
                "requested_by": int(row["requested_by"]),
                "approved_by": None if row["approved_by"] is None else int(row["approved_by"]),
                "payout_method": str(row["payout_method"]),
            }
            for row in rows
        ]

    def list_approvals(self, *, status: str = "pending", limit: int = 50) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM credit_approval_requests
                WHERE status = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (status, limit),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "kind": str(row["kind"]),
                "target_type": str(row["target_type"]),
                "target_id": int(row["target_id"]),
                "status": str(row["status"]),
                "requested_by": int(row["requested_by"]),
                "created_at": int(row["created_at"]),
            }
            for row in rows
        ]

    def record_invoice(
        self,
        *,
        user_id: int,
        username: str,
        title: str,
        amount_cny: str,
        order_no: str | None = None,
        reversal: bool = False,
    ) -> dict[str, str]:
        action = "credits.invoice.reversal" if reversal else "credits.invoice.request"
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
                (
                    now_ts(),
                    username,
                    action,
                    str(user_id),
                    json.dumps(
                        {
                            "title": title,
                            "amount_cny": amount_cny,
                            "order_no": order_no,
                            "reversal": reversal,
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
        return {"status": "reversal" if reversal else "requested"}

    def list_user_orders(self, user_id: int) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM recharge_orders WHERE user_id = ? ORDER BY created_at DESC, id DESC",
                (user_id,),
            ).fetchall()
        return [_order_dict(row) for row in rows]

    def credit_if_channel_paid(
        self,
        order_id: int,
        *,
        provider_txn_id: str,
        actor: str,
        now: int | None = None,
    ) -> dict[str, Any]:
        """Mark a pending order paid from a channel query, then post the grant."""
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            current = conn.execute(
                "SELECT status FROM recharge_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if current is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "recharge order not found")
            if str(current["status"]) == "credited":
                return self.credit(order_id, actor=actor, now=ts, conn=conn)
            updated = conn.execute(
                """
                UPDATE recharge_orders
                SET status = 'paid', payment_ref = ?, paid_at = ?, updated_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (provider_txn_id, ts, ts, order_id),
            )
            if updated.rowcount == 1:
                return self.credit(order_id, actor=actor, now=ts, conn=conn)
            row = conn.execute("SELECT * FROM recharge_orders WHERE id = ?", (order_id,)).fetchone()
        return _order_dict(row)

    def approve_request(self, approval_id: int, *, actor_id: int) -> dict[str, Any]:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM credit_approval_requests WHERE id = ?", (approval_id,)
            ).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "approval not found")
        if int(row["requested_by"]) == actor_id:
            raise MossworkError(
                ErrorCode.FORBIDDEN, "reviewer must differ from requester", status=403
            )
        if str(row["status"]) != "pending":
            return {"id": approval_id, "status": str(row["status"])}
        if str(row["kind"]) != "recharge_confirm":
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID, "approval kind is not executable", status=409
            )
        order = self._load_order(int(row["target_id"]))
        paid = self.confirm_paid(
            int(row["target_id"]),
            actor_id=actor_id,
            payment_ref=str(order["payment_ref"] or f"approval-{approval_id}"),
        )
        return {"id": approval_id, "status": "approved", "order": paid}

    def reject_request(
        self, approval_id: int, *, actor_id: int, reason: str, now: int | None = None
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        if len(reason.strip()) < 5:
            raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "reason is required", status=400)
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM credit_approval_requests WHERE id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "approval not found")
            if int(row["requested_by"]) == actor_id:
                raise MossworkError(
                    ErrorCode.FORBIDDEN, "reviewer must differ from requester", status=403
                )
            if str(row["status"]) != "pending":
                return {"id": approval_id, "status": str(row["status"])}
            conn.execute(
                """
                UPDATE credit_approval_requests
                SET status = 'rejected', resolved_by = ?, resolved_at = ?, payload_json = ?
                WHERE id = ? AND status = 'pending'
                """,
                (
                    actor_id,
                    ts,
                    json.dumps({"reason": reason}, ensure_ascii=False),
                    approval_id,
                ),
            )
        return {"id": approval_id, "status": "rejected"}

    def _load_order(self, order_id: int) -> Any:
        with self._db.connect() as conn:
            row = conn.execute("SELECT * FROM recharge_orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "recharge order not found")
        return row

    def get_user_order(
        self, user_id: int, order_no_value: str, *, query: bool = False
    ) -> dict[str, Any]:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM recharge_orders WHERE user_id = ? AND order_no = ?",
                (user_id, order_no_value),
            ).fetchone()
            if row is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "recharge order not found")
            payload = _order_dict(row)
            channel_paid = False
            provider_txn = ""
            if query and str(row["status"]) == "pending":
                provider = provider_for(str(row["method"]), self._db)
                channel = provider.query(row)
                payload["provider_status"] = "paid" if channel.paid else "unpaid"
                payload["queried"] = True
                payload["code_url"] = f"mock://pay/{row['order_no']}"
                channel_paid = channel.paid
                provider_txn = channel.provider_txn_id or f"query-{row['order_no']}"
        if channel_paid:
            return self.credit_if_channel_paid(
                int(row["id"]), provider_txn_id=provider_txn, actor="query"
            )
        return payload


def _package_bonus(conn: Any, amount_micro: int) -> tuple[int, int | None]:
    for package in recharge_packages(conn):
        if package["paid_micro_cny"] == amount_micro:
            return package["bonus_micro_cny"], package["bonus_valid_days"]
    return 0, None


def _needs_second_actor(conn: Any, order: Any) -> bool:
    principal = int(order["principal_micro_cny"])
    bonus = int(order["bonus_micro_cny"])
    if principal >= approval_threshold_micro(conn):
        return True
    return bool(principal and bonus * 1_000_000 > principal * bonus_ratio_cap_ppm(conn))


def debt_blocks(conn: Any, user_id: int) -> bool:
    row = conn.execute(
        "SELECT debt_micro_cny FROM credit_accounts WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    return row is not None and int(row["debt_micro_cny"]) > 0


def _clawback_bonus(conn: Any, order: Any, refund_amount: int, now: int, dialect: str) -> int:
    bonus = int(order["bonus_micro_cny"])
    principal = int(order["principal_micro_cny"])
    if bonus <= 0 or principal <= 0:
        return 0
    grant = conn.execute(
        """
        SELECT id, remaining_micro_cny, initial_micro_cny, campaign_id
        FROM credit_grants
        WHERE recharge_order_id = ? AND bucket = 'bonus'
        """,
        (int(order["id"]),),
    ).fetchone()
    if grant is None:
        return 0
    if deduct_used_bonus(conn):
        used = int(grant["initial_micro_cny"]) - int(grant["remaining_micro_cny"])
        deduct = min(refund_amount, used * refund_amount // principal)
        return deduct
    ratio_remaining = int(grant["remaining_micro_cny"]) * refund_amount // principal
    if ratio_remaining <= 0:
        return 0
    fefo_debit(
        conn,
        user_id=int(order["user_id"]),
        amount=ratio_remaining,
        kind="adjust",
        now=now,
        bucket="bonus",
        recharge_order_id=int(order["id"]),
        dialect=dialect,
        meta={"reason": "refund_bonus_clawback", "order_id": int(order["id"])},
    )
    return ratio_remaining


def auto_credit_enabled(db: DatabasePool) -> bool:
    with db.connect() as conn:
        return auto_credit_on_paid(conn)
