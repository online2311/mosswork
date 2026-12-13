"""Apply a verified payment webhook exactly once."""

from __future__ import annotations

import json
from collections.abc import Mapping

from octop.infra.credits.recharge import RechargeService
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.payments import PaymentProvider, mock_secret, provider_for


def apply_webhook(
    db: DatabasePool,
    provider_code: str,
    headers: Mapping[str, str],
    body: bytes,
    *,
    secret: bytes | None = None,
    now: int | None = None,
) -> dict[str, str]:
    ts = now if now is not None else now_ts()
    provider: PaymentProvider = provider_for(provider_code)
    signing_secret = secret if secret is not None else mock_secret()
    event = provider.parse_webhook(headers, body, secret=signing_secret)
    service = RechargeService(db)
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT result FROM payment_webhook_events WHERE provider = ? AND event_id = ?",
            (provider_code, event.event_id),
        ).fetchone()
        if existing is not None:
            return {"result": "duplicate"}
        conn.execute(
            """
            INSERT INTO payment_webhook_events(provider, event_id, order_no, verified, result, received_at)
            VALUES (?, ?, ?, 1, 'processed', ?)
            """,
            (provider_code, event.event_id, event.order_no, ts),
        )
        order = conn.execute(
            "SELECT * FROM recharge_orders WHERE order_no = ?",
            (event.order_no,),
        ).fetchone()
        if order is None:
            conn.execute(
                "UPDATE payment_webhook_events SET result = 'rejected' WHERE provider = ? AND event_id = ?",
                (provider_code, event.event_id),
            )
            return {"result": "rejected"}
        if (
            int(order["principal_micro_cny"]) != event.amount_micro_cny
            or str(order["currency"]) != event.currency
        ):
            conn.execute(
                "UPDATE payment_webhook_events SET result = 'mismatch' WHERE provider = ? AND event_id = ?",
                (provider_code, event.event_id),
            )
            raise MossworkError(
                ErrorCode.PAYMENT_AMOUNT_MISMATCH, "payment amount mismatch", status=409
            )
        if str(order["status"]) == "closed" and event.paid:
            conn.execute(
                "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
                (
                    ts,
                    "webhook",
                    "credits.payment.paid_after_close",
                    event.order_no,
                    json.dumps({"event_id": event.event_id}),
                ),
            )
            provider.refund(order, event.amount_micro_cny, f"auto-{event.event_id}")
            return {"result": "paid_after_close"}
        if str(order["status"]) == "pending" and event.paid:
            conn.execute(
                """
                UPDATE recharge_orders
                SET status = 'paid', payment_ref = ?, paid_at = ?, updated_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (event.provider_txn_id, ts, ts, int(order["id"])),
            )
            order_id = int(order["id"])
        else:
            return {"result": "ignored"}
    service.credit(order_id, actor="webhook", now=ts)
    return {"result": "processed"}


def sweep_pending(db: DatabasePool, *, now: int | None = None) -> int:
    """Close unpaid online orders after their expiry. Paid orders are never closed."""
    ts = now if now is not None else now_ts()
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT id, order_no FROM recharge_orders
            WHERE channel = 'online' AND status = 'pending' AND expire_at IS NOT NULL AND expire_at < ?
            """,
            (ts,),
        ).fetchall()
    closed = 0
    provider = provider_for("mock")
    for row in rows:
        status = provider.query(row)
        if status.paid:
            continue
        with db.transaction() as conn:
            updated = conn.execute(
                """
                UPDATE recharge_orders
                SET status = 'closed', closed_at = ?, updated_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (ts, ts, int(row["id"])),
            )
            closed += int(updated.rowcount or 0)
            provider.close(row)
    return closed
