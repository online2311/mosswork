"""Operator wallet, recharge, refund, card, and pricing surfaces."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import Response as RawResponse
from pydantic import BaseModel, Field

from octop.api.deps import get_server, require_admin, require_permission
from octop.infra.credits.billing import format_cny, list_pricing, lookup_pricing
from octop.infra.credits.cards import CardService, card_revenue_summary, load_card_pepper
from octop.infra.credits.recharge import RechargeService
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.users.identity import User

router = APIRouter()


def _pepper(server: Any) -> bytes:
    return load_card_pepper(server.services.secret_repo)


def _cards(server: Any) -> CardService:
    return CardService(server.services.db, pepper=_pepper(server))


def _recharge(server: Any) -> RechargeService:
    return RechargeService(server.services.db)


class FreezeBody(BaseModel):
    reason: str = Field(default="", max_length=500)


class OfflineOrderBody(BaseModel):
    user_id: int
    principal_cny: str
    paid_cny: str
    method: str
    payment_ref: str
    payer_name: str
    proof_file_ids: list[str] = Field(min_length=1)
    bonus_cny: str = "0"
    bonus_valid_days: int = 365
    note: str = ""
    idempotency_key: str


class RefundBody(BaseModel):
    amount_cny: str
    reason: str = Field(min_length=5)
    idempotency_key: str
    payout_method: str = "offline"
    identity_verified: bool = False
    payee_name: str = ""


class CardBatchBody(BaseModel):
    face_value_cny: str
    sale_price_cny: str
    quantity: int = Field(ge=1, le=100000)
    brand_code: str = Field(min_length=4, max_length=4)
    sales_channel: str = "direct"
    redeem_window_days: int = 1095
    bonus_cny: str = "0"


class StockOutBody(BaseModel):
    card_no_from: str
    card_no_to: str
    receiver: str
    amount_received_cny: str = "0"
    approver_id: int | None = None


def _micro(value: str) -> int:
    from octop.infra.credits.billing import cny_to_micro

    return cny_to_micro(value)


@router.get("/wallets", summary="Search wallets")
async def search_wallets(
    q: str = Query(min_length=1),
    _user: User = Depends(require_permission("billing.view")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    with server.services.db.connect() as conn:
        rows = conn.execute(
            """
            SELECT u.id, u.username, u.phone
            FROM users u
            LEFT JOIN recharge_orders o ON o.user_id = u.id
            LEFT JOIN promo_vouchers v ON v.claimed_by_user_id = u.id
            WHERE CAST(u.id AS TEXT) = ?
               OR u.phone = ?
               OR o.payment_ref = ?
               OR o.order_no = ?
               OR v.voucher_code = ?
               OR v.qr_token = ?
            GROUP BY u.id
            LIMIT 20
            """,
            (q, q, q, q, q.upper(), q),
        ).fetchall()
    return {
        "items": [
            {
                "user_id": int(row["id"]),
                "username": str(row["username"]),
                "phone_masked": _mask(row["phone"]),
            }
            for row in rows
        ]
    }


def _mask(phone: Any) -> str | None:
    if phone is None:
        return None
    text = str(phone)
    if len(text) < 7:
        return text
    return f"{text[:3]}****{text[-4:]}"


@router.get("/wallets/{user_id}", summary="Wallet 360 view")
async def wallet_detail(
    user_id: int,
    _user: User = Depends(require_permission("billing.view")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.billing import wallet_summary

    summary = wallet_summary(server.services.db, user_id)
    orders = _recharge(server).list_user_orders(user_id)
    return {"summary": summary, "recharge_orders": orders}


@router.post("/wallets/{user_id}/freeze", summary="Freeze a wallet")
async def freeze_wallet(
    user_id: int,
    body: FreezeBody,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, str]:
    _set_frozen(server, user_id, True, body.reason, user.id)
    return {"status": "frozen"}


@router.post("/wallets/{user_id}/unfreeze", summary="Unfreeze a wallet")
async def unfreeze_wallet(
    user_id: int,
    body: FreezeBody,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, str]:
    _set_frozen(server, user_id, False, body.reason, user.id)
    return {"status": "active"}


def _set_frozen(server: Any, user_id: int, frozen: bool, reason: str, actor_id: int) -> None:
    from octop.infra.credits.billing import lock_account

    text = reason.strip() or ("operator freeze" if frozen else "operator unfreeze")
    ts = now_ts()
    with server.services.db.transaction() as conn:
        lock_account(conn, user_id, ts, server.services.db.dialect)
        if frozen:
            conn.execute(
                """
                UPDATE credit_accounts
                SET status = 'frozen', frozen_reason = ?, frozen_at = ?, frozen_by = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (text, ts, actor_id, ts, user_id),
            )
        else:
            conn.execute(
                """
                UPDATE credit_accounts
                SET status = 'active', frozen_reason = NULL, frozen_at = NULL, updated_at = ?
                WHERE user_id = ?
                """,
                (ts, user_id),
            )


@router.get("/recharge-orders", summary="List recharge orders")
async def list_recharge_orders(
    _user: User = Depends(require_permission("billing.view")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return {"items": _recharge(server).list_orders()}


@router.get("/refunds", summary="List refund requests")
async def list_refunds(
    _user: User = Depends(require_permission("billing.view")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return {"items": _recharge(server).list_refunds()}


@router.get("/approvals", summary="List pending billing reviews")
async def list_approvals(
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return {"items": _recharge(server).list_approvals()}


class ApprovalRejectBody(BaseModel):
    reason: str = Field(min_length=5, max_length=500)


@router.post("/approvals/{approval_id}/approve", summary="Approve a pending billing review")
async def approve_request(
    approval_id: int,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _recharge(server).approve_request(approval_id, actor_id=user.id)


@router.post("/approvals/{approval_id}/reject", summary="Reject a pending billing review")
async def reject_request(
    approval_id: int,
    body: ApprovalRejectBody,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _recharge(server).reject_request(approval_id, actor_id=user.id, reason=body.reason)


@router.post("/recharge-orders", summary="Create an offline recharge order")
async def create_offline(
    body: OfflineOrderBody,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    return _recharge(server).create_offline(
        user_id=body.user_id,
        principal_micro=_micro(body.principal_cny),
        paid_micro=_micro(body.paid_cny),
        method=body.method,
        payment_ref=body.payment_ref,
        payer_name=body.payer_name,
        proof_file_ids=body.proof_file_ids,
        idempotency_key=idempotency_key or body.idempotency_key,
        actor_id=user.id,
        bonus_micro=_micro(body.bonus_cny),
        bonus_valid_days=body.bonus_valid_days,
        note=body.note,
    )


@router.post("/recharge-orders/{order_id}/confirm-paid", summary="Confirm an offline payment")
async def confirm_paid(
    order_id: int,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _recharge(server).confirm_paid(order_id, actor_id=user.id)


@router.post("/recharge-orders/{order_id}/void", summary="Void an uncredited recharge order")
async def void_order(
    order_id: int,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _recharge(server).void(order_id, actor_id=user.id)


@router.post("/recharge-orders/{order_id}/refunds", summary="Request a refund")
async def create_refund(
    order_id: int,
    body: RefundBody,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _recharge(server).request_refund(
        order_id,
        amount_micro=_micro(body.amount_cny),
        reason=body.reason,
        actor_id=user.id,
        idempotency_key=body.idempotency_key,
        payout_method=body.payout_method,
        identity_verified=body.identity_verified,
        payee_name=body.payee_name,
    )


@router.post("/refunds/{refund_id}/approve", summary="Approve a refund")
async def approve_refund(
    refund_id: int,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _recharge(server).approve_refund(refund_id, actor_id=user.id)


@router.post("/refunds/{refund_id}/reject", summary="Reject a refund")
async def reject_refund(
    refund_id: int,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _recharge(server).reject_refund(refund_id, actor_id=user.id)


class ReverseBody(BaseModel):
    reason: str = Field(min_length=5, max_length=500)


@router.post(
    "/recharge-orders/{order_id}/reverse", summary="Reverse a credited order without a payout"
)
async def reverse_order(
    order_id: int,
    body: ReverseBody,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _recharge(server).reverse(order_id, actor_id=user.id, reason=body.reason)


@router.get("/finance/reconciliation", summary="Three-way wallet conservation")
async def finance_reconciliation(
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.reconcile import reconciliation_overview

    return reconciliation_overview(
        server.services.db, campaign_id=None, start=None, end=None, ledger_limit=20
    )


@router.get("/finance/reconciliation.xlsx", summary="Download the reconciliation workbook")
async def finance_reconciliation_xlsx(
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> RawResponse:
    from octop.infra.credits.reconcile import build_reconciliation_xlsx, reconciliation_filename

    content = build_reconciliation_xlsx(server.services.db, campaign_id=None, start=None, end=None)
    filename = reconciliation_filename(None, "export")
    return RawResponse(
        content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/finance/reconciliation.csv", summary="Download the three-way reconciliation CSV")
async def finance_reconciliation_csv(
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> RawResponse:
    from octop.infra.credits.reconcile import reconciliation_csv

    return RawResponse(
        reconciliation_csv(server.services.db),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="reconciliation.csv"'},
    )


class PaidBody(BaseModel):
    payout_ref: str = Field(min_length=1)


@router.post("/refunds/{refund_id}/mark-paid", summary="Record a refund payout")
async def mark_paid(
    refund_id: int,
    body: PaidBody,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _recharge(server).mark_refund_paid(
        refund_id, payout_ref=body.payout_ref, actor_id=user.id
    )


class WriteoffBody(BaseModel):
    amount_cny: str
    reason: str = Field(min_length=5)


@router.post("/wallets/{user_id}/debt/writeoff", summary="Write off debt")
async def writeoff(
    user_id: int,
    body: WriteoffBody,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, int]:
    return _recharge(server).writeoff(
        user_id, amount_micro=_micro(body.amount_cny), reason=body.reason, actor_id=user.id
    )


@router.post("/card-batches", summary="Create a prepaid card batch")
async def create_cards(
    body: CardBatchBody,
    user: User = Depends(require_permission("billing.cards")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _cards(server).create_batch(
        face_value_micro=_micro(body.face_value_cny),
        sale_price_micro=_micro(body.sale_price_cny),
        quantity=body.quantity,
        brand_code=body.brand_code,
        sales_channel=body.sales_channel,
        actor_id=user.id,
        redeem_window_days=body.redeem_window_days,
        bonus_micro=_micro(body.bonus_cny),
    )


@router.post("/card-batches/{batch_id}/export", summary="Export a sealed card package")
async def export_cards(
    batch_id: int,
    user: User = Depends(require_permission("billing.cards")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _cards(server).export_batch(batch_id, actor_id=user.id)


@router.post("/card-batches/{batch_id}/stock-out", summary="Activate a card number range")
async def stock_out(
    batch_id: int,
    body: StockOutBody,
    user: User = Depends(require_permission("billing.cards")),
    server: Any = Depends(get_server),
) -> dict[str, int]:
    return _cards(server).stock_out(
        batch_id,
        card_no_from=body.card_no_from,
        card_no_to=body.card_no_to,
        receiver=body.receiver,
        amount_received_micro=_micro(body.amount_received_cny),
        actor_id=user.id,
        approver_id=body.approver_id,
    )


@router.post("/cards/{card_no}/freeze", summary="Freeze a prepaid card")
async def freeze_card(
    card_no: str,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, str]:
    return _cards(server).set_status(card_no, "frozen", actor_id=user.id)


@router.post("/cards/{card_no}/unfreeze", summary="Unfreeze a prepaid card")
async def unfreeze_card(
    card_no: str,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, str]:
    return _cards(server).set_status(card_no, "active", actor_id=user.id)


class CardReturnBody(BaseModel):
    identity_verified: bool
    payee_name: str = Field(min_length=1, max_length=80)
    payout_method: str = "original"


@router.post("/cards/{card_no}/loss", summary="Report a named prepaid card lost")
async def report_card_loss(
    card_no: str,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _cards(server).report_loss(card_no, actor_id=user.id)


@router.post("/cards/{card_no}/return", summary="Register a prepaid card return")
async def return_card(
    card_no: str,
    body: CardReturnBody,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _cards(server).register_return(
        card_no=card_no,
        actor_id=user.id,
        identity_verified=body.identity_verified,
        payee_name=body.payee_name,
        payout_method=body.payout_method,
    )


@router.post("/cards/{card_no}/void", summary="Void a prepaid card")
async def void_card(
    card_no: str,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, str]:
    return _cards(server).set_status(card_no, "voided", actor_id=user.id)


@router.post("/cards/{card_no}/replace", summary="Replace an expired or frozen card")
async def replace_card(
    card_no: str,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, str]:
    return _cards(server).replace_card(card_no, actor_id=user.id)


@router.get("/cards", summary="Look up prepaid cards without revealing PINs")
async def list_cards(
    q: str = Query(default=""),
    _user: User = Depends(require_permission("billing.view")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    with server.services.db.connect() as conn:
        if q.strip():
            rows = conn.execute(
                """
                SELECT card_no, status, batch_id, redeemed_by_user_id
                FROM prepaid_cards
                WHERE card_no = ? OR CAST(batch_id AS TEXT) = ? OR CAST(redeemed_by_user_id AS TEXT) = ?
                ORDER BY id DESC
                LIMIT 50
                """,
                (q, q, q),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT card_no, status, batch_id, redeemed_by_user_id
                FROM prepaid_cards
                ORDER BY id DESC
                LIMIT 50
                """
            ).fetchall()
    return {
        "items": [
            {
                "card_no": str(row["card_no"]),
                "status": str(row["status"]),
                "batch_id": int(row["batch_id"]),
                "redeemed_by_user_id": row["redeemed_by_user_id"],
            }
            for row in rows
        ]
    }


@router.get("/finance/unsettled-usage", summary="List holds waiting for settlement")
async def unsettled(
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    with server.services.db.connect() as conn:
        rows = conn.execute(
            """
            SELECT id, user_id, model_ref, amount_micro_cny, status, retry_count, last_error, usage_log_id
            FROM credit_holds
            WHERE status = 'settlement_failed'
            ORDER BY created_at ASC
            LIMIT 200
            """
        ).fetchall()
    return {
        "items": [
            {
                "id": int(row["id"]),
                "user_id": int(row["user_id"]),
                "model_ref": str(row["model_ref"]),
                "amount_cny": format_cny(int(row["amount_micro_cny"])),
                "status": str(row["status"]),
                "retry_count": int(row["retry_count"]),
                "last_error": row["last_error"],
                "usage_log_id": row["usage_log_id"],
            }
            for row in rows
        ]
    }


class RetryBody(BaseModel):
    hold_ids: list[int] = Field(default_factory=list)
    usage: dict[str, int] | None = None


class HoldWriteoffBody(BaseModel):
    reason: str = Field(min_length=5, max_length=500)


@router.post("/finance/unsettled-usage/retry", summary="Retry failed hold settlement")
async def retry_unsettled(
    body: RetryBody,
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.holds import retry_failed_holds, settle_hold, usage_has_measure

    if not body.hold_ids:
        done = retry_failed_holds(server.services.db)
        return {"retried": done}
    explicit = body.usage if usage_has_measure(body.usage) else None
    done = 0
    for hold_id in body.hold_ids:
        try:
            settle_hold(server.services.db, hold_id, explicit)
            done += 1
        except MossworkError:
            continue
    return {"retried": done}


@router.post("/finance/holds/{hold_id}/writeoff", summary="Write off a hold that has no usage")
async def writeoff_hold_route(
    hold_id: int,
    body: HoldWriteoffBody,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, int]:
    from octop.infra.credits.holds import writeoff_hold

    return writeoff_hold(server.services.db, hold_id, reason=body.reason, actor=user.username)


@router.get("/pricing/{model_ref}/versions", summary="Price version history")
async def pricing_versions(
    model_ref: str,
    _user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    items = [item for item in list_pricing(server.services.db) if item["model_ref"] == model_ref]
    with server.services.db.connect() as conn:
        current = lookup_pricing(conn, model_ref, now_ts())
    return {"items": items, "current_id": None if current is None else current.id}


@router.get("/finance/summary", summary="Live finance totals for a month")
async def finance_summary(
    month: str = Query(pattern=r"^\d{4}-\d{2}$"),
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.recharge import shanghai_month_bounds

    start, end = shanghai_month_bounds(month)
    with server.services.db.connect() as conn:
        paid = conn.execute(
            """
            SELECT COALESCE(SUM(remaining_micro_cny), 0) AS total
            FROM credit_grants
            WHERE bucket = 'paid' AND expired_at IS NULL
            """
        ).fetchone()
        debt = conn.execute(
            "SELECT COALESCE(SUM(debt_micro_cny), 0) AS total FROM credit_accounts"
        ).fetchone()
        recharged = conn.execute(
            """
            SELECT COALESCE(SUM(principal_micro_cny), 0) AS total
            FROM recharge_orders
            WHERE status IN ('credited', 'partially_refunded', 'refunded')
              AND credited_at >= ? AND credited_at < ?
            """,
            (start, end),
        ).fetchone()
        consumed = conn.execute(
            """
            SELECT COALESCE(SUM(-delta_micro_cny), 0) AS total
            FROM credit_ledger
            WHERE kind = 'consume' AND delta_micro_cny < 0 AND created_at >= ? AND created_at < ?
            """,
            (start, end),
        ).fetchone()
    cards = card_revenue_summary(server.services.db)
    return {
        "month": month,
        "prepaid_liability_cny": format_cny(int(paid["total"])),
        "debt_cny": format_cny(int(debt["total"])),
        "recharged_cny": format_cny(int(recharged["total"])),
        "consumed_cny": format_cny(int(consumed["total"])),
        "card_recognized_cny": format_cny(cards["recognized_sale_micro_cny"]),
        "card_deferred_cny": format_cny(cards["deferred_sale_micro_cny"]),
        "card_discount_cny": format_cny(cards["discount_micro_cny"]),
        "card_unredeemed_face_cny": format_cny(cards["unredeemed_face_micro_cny"]),
        "card_reversal_cny": format_cny(cards["reversal_sale_micro_cny"]),
        "card_unredeemed_count": cards["unredeemed_count"],
        "card_redeemed_count": cards["redeemed_count"],
    }


_ = json
_ = ErrorCode
