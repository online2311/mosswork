"""Apply a verified payment webhook exactly once."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from octop.infra.credits.recharge import RechargeService
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.payments import PaymentProvider, PaymentStatus, mock_secret, provider_for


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
    if not signing_secret:
        raise MossworkError(
            ErrorCode.PAYMENT_SIGNATURE_INVALID, "webhook secret is empty", status=401
        )
    try:
        event = provider.parse_webhook(headers, body, secret=signing_secret)
    except MossworkError:
        _record_webhook(db, provider_code, "unsigned", "", 0, "rejected", ts, alert=True)
        raise
    service = RechargeService(db)
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT result FROM payment_webhook_events WHERE provider = ? AND event_id = ?",
            (provider_code, event.event_id),
        ).fetchone()
        if existing is not None:
            return {"result": "duplicate"}
        mismatch = False
        order = conn.execute(
            "SELECT * FROM recharge_orders WHERE order_no = ?",
            (event.order_no,),
        ).fetchone()
        if order is None:
            conn.execute(
                """
                INSERT INTO payment_webhook_events(provider, event_id, order_no, verified, result, received_at)
                VALUES (?, ?, ?, 1, 'rejected', ?)
                """,
                (provider_code, event.event_id, event.order_no, ts),
            )
            return {"result": "rejected"}
        if (
            int(order["principal_micro_cny"]) != event.amount_micro_cny
            or str(order["currency"]) != event.currency
        ):
            mismatch = True
        conn.execute(
            """
            INSERT INTO payment_webhook_events(provider, event_id, order_no, verified, result, received_at)
            VALUES (?, ?, ?, 1, ?, ?)
            """,
            (
                provider_code,
                event.event_id,
                event.order_no,
                "mismatch" if mismatch else "processed",
                ts,
            ),
        )
        if mismatch:
            _alert_once(
                conn,
                now=ts,
                target=event.order_no,
                result="mismatch",
                window=3600,
                payload={"result": "mismatch", "event_id": event.event_id},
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
        if mismatch:
            pass
        elif str(order["status"]) == "pending" and event.paid:
            conn.execute(
                """
                UPDATE recharge_orders
                SET status = 'paid', payment_ref = ?, paid_at = ?, updated_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (event.provider_txn_id, ts, ts, int(order["id"])),
            )
            conn.execute(
                """
                UPDATE payment_transactions
                SET status = 'paid', provider_txn_id = ?, updated_at = ?
                WHERE order_id = ? AND kind = 'payment'
                """,
                (event.provider_txn_id, ts, int(order["id"])),
            )
            service.credit(int(order["id"]), actor="webhook", now=ts, conn=conn)
            return {"result": "processed"}
        else:
            return {"result": "ignored"}
    if mismatch:
        raise MossworkError(
            ErrorCode.PAYMENT_AMOUNT_MISMATCH, "payment amount mismatch", status=409
        )
    return {"result": "processed"}


def _record_webhook(
    db: DatabasePool,
    provider: str,
    event_id: str,
    order_no: str,
    verified: int,
    result: str,
    now: int,
    *,
    alert: bool,
) -> None:
    """Commit webhook evidence even when the charging transaction is aborted."""
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO payment_webhook_events(provider, event_id, order_no, verified, result, received_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider, event_id) DO UPDATE SET result = excluded.result
            """,
            (provider, event_id, order_no, verified, result, now),
        )
        if alert:
            _alert_once(
                conn,
                now=now,
                target=f"{provider}:signature",
                result=result,
                window=60,
                payload={"provider": provider, "result": result, "event_id": event_id},
            )


def _alert_once(
    conn: Any,
    *,
    now: int,
    target: str,
    result: str,
    window: int,
    payload: dict[str, Any],
) -> None:
    """Skip a repeat payment alert for the same target inside ``window`` seconds."""
    marker = f'"result": "{result}"'
    recent = conn.execute(
        """
        SELECT id FROM audit_log
        WHERE action = 'credits.payment.alert' AND target = ? AND ts >= ? AND payload LIKE ?
        """,
        (target, now - window, f"%{marker}%"),
    ).fetchone()
    if recent is not None:
        return
    conn.execute(
        "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
        (now, "webhook", "credits.payment.alert", target, json.dumps(payload)),
    )


def _recorded_status(db: DatabasePool, order_id: int) -> PaymentStatus:
    with db.connect() as conn:
        txn = conn.execute(
            """
            SELECT status, amount_minor, provider_txn_id FROM payment_transactions
            WHERE order_id = ? AND kind = 'payment'
            ORDER BY id DESC LIMIT 1
            """,
            (order_id,),
        ).fetchone()
    if txn is None:
        return PaymentStatus(paid=False, closed=False, amount_micro_cny=0, provider_txn_id="")
    return PaymentStatus(
        paid=str(txn["status"]) == "paid",
        closed=str(txn["status"]) == "closed",
        amount_micro_cny=int(txn["amount_minor"]),
        provider_txn_id=str(txn["provider_txn_id"] or ""),
    )


def sweep_pending(db: DatabasePool, *, now: int | None = None) -> int:
    """Close unpaid online orders after their expiry. Paid orders are never closed."""
    ts = now if now is not None else now_ts()
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM recharge_orders
            WHERE channel = 'online' AND status = 'pending' AND expire_at IS NOT NULL AND expire_at < ?
            """,
            (ts,),
        ).fetchall()
    closed = 0
    for row in rows:
        try:
            provider = provider_for(str(row["method"]), db)
        except MossworkError:
            continue
        status = provider.query(row)
        if status.paid:
            with db.transaction() as conn:
                updated = conn.execute(
                    """
                    UPDATE recharge_orders
                    SET status = 'paid', payment_ref = ?, paid_at = ?, updated_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (status.provider_txn_id or f"query-{row['order_no']}", ts, ts, int(row["id"])),
                )
                if updated.rowcount == 1:
                    RechargeService(db).credit(int(row["id"]), actor="query", now=ts, conn=conn)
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
