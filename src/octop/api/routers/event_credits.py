"""User credit wallet and operator pricing, SMS, and adjustments."""

from __future__ import annotations

import hashlib
import hmac
import json
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import BaseModel, Field, field_validator, model_validator

from octop.api.deps import current_user, get_server, require_admin
from octop.infra.agents.experts.default_agent import try_bootstrap_default_agent
from octop.infra.auth.phone_sms import PhoneSmsService
from octop.infra.auth.sms_delivery import load_sms_config, public_sms_config, save_sms_config
from octop.infra.credits.billing import (
    cny_to_micro,
    ledger_page,
    list_pricing,
    lookup_pricing,
    manual_adjust,
    upsert_pricing,
    wallet_summary,
)
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.identity.phone_auth import normalize_phone
from octop.infra.payments import mock_enabled, mock_secret, record_mock_channel_paid
from octop.infra.payments.webhook import apply_webhook
from octop.infra.promos.service import PromoService
from octop.infra.users.identity import User
from octop.infra.users.model_access import ModelAccess

router = APIRouter()
admin_router = APIRouter()


class RedeemBody(BaseModel):
    voucher_code: str = Field(min_length=4, max_length=64)


def _non_negative_cny(value: str) -> str:
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("invalid amount") from exc
    if amount < 0:
        raise ValueError("amount must be non-negative")
    return value


class PricingBody(BaseModel):
    model_ref: str = Field(min_length=1, max_length=200)
    input_cny_per_1m: str
    output_cny_per_1m: str = "0"
    cache_read_cny_per_1m: str | None = None
    cache_write_cny_per_1m: str | None = None
    cost_input_cny_per_1m: str | None = None
    cost_output_cny_per_1m: str | None = None
    cost_cache_read_cny_per_1m: str | None = None
    cost_cache_write_cny_per_1m: str | None = None
    unit_price_cny: str | None = None
    hold_cap_cny: str | None = None
    effective_from: int | None = None
    effective_to: int | None = None
    currency_note: str | None = None
    override_reason: str | None = None
    enabled: bool = True

    @field_validator(
        "input_cny_per_1m",
        "output_cny_per_1m",
        "cache_read_cny_per_1m",
        "cache_write_cny_per_1m",
        "cost_input_cny_per_1m",
        "cost_output_cny_per_1m",
        "cost_cache_read_cny_per_1m",
        "cost_cache_write_cny_per_1m",
        "unit_price_cny",
        "hold_cap_cny",
    )
    @classmethod
    def _prices_are_non_negative(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _non_negative_cny(value)


class SmsConfigBody(BaseModel):
    provider: str = "tencent"
    sdk_app_id: str = ""
    sign_name: str = ""
    template_id: str = ""
    region: str = "ap-guangzhou"
    secret_id: str | None = None
    secret_key: str | None = None


class SmsTestBody(BaseModel):
    phone: str


class AdjustBody(BaseModel):
    user_id: int | None = None
    phone: str | None = None
    delta_cny: str
    valid_days: int = 365
    reason: str = Field(min_length=1, max_length=500)
    bucket: str | None = None
    idempotency_key: str | None = None

    @field_validator("delta_cny")
    @classmethod
    def _delta_is_decimal(cls, value: str) -> str:
        try:
            Decimal(value)
        except InvalidOperation as exc:
            raise ValueError("invalid amount") from exc
        return value

    @model_validator(mode="after")
    def _target(self) -> AdjustBody:
        if self.user_id is None and not (self.phone or "").strip():
            raise ValueError("user_id or phone is required")
        return self


def _services_promo(server: Any) -> PromoService:
    return PromoService(server.services.db, base_url=server.services.config.company_url or "")


@router.get("/summary", summary="Credit wallet summary")
async def summary(
    user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, Any]:
    return wallet_summary(server.services.db, user.id)


@router.post("/redeem", summary="Redeem a claimed voucher into the wallet")
async def redeem(
    body: RedeemBody,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    row = server.services.user_repo.get(user.id)
    phone = row.phone if row is not None else None
    result = _services_promo(server).redeem(
        user_id=user.id,
        voucher_code=body.voucher_code,
        phone=phone,
    )
    await try_bootstrap_default_agent(server, user_id=user.id, locale=user.locale)
    return result


@router.get("/ledger", summary="Credit ledger page")
async def ledger(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    kind: str = Query(default="all"),
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    if kind not in {
        "all",
        "redeem",
        "consume",
        "expire",
        "adjust",
        "topup",
        "bonus",
        "refund",
        "debt",
        "debt_repay",
        "writeoff",
    }:
        raise MossworkError(ErrorCode.FORBIDDEN, "unknown ledger kind", status=400)
    return ledger_page(server.services.db, user.id, page=page, page_size=page_size, kind=kind)


@admin_router.get("/pricing", summary="List model RMB prices")
async def get_pricing(
    _user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    items = list_pricing(server.services.db)
    priced = {
        item["model_ref"]
        for item in items
        if item["enabled"] and not str(item["model_ref"]).startswith("plugin:")
    }
    catalog = [
        {**model, "priced": str(model.get("ref") or "") in priced}
        for model in ModelAccess(server.services).catalog()
    ]
    return {"items": items, "catalog": catalog}


@admin_router.put("/pricing", summary="Upsert a model RMB price")
async def put_pricing(
    body: PricingBody,
    user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    cache_read_micro: int | None
    cache_write_micro: int | None
    with server.services.db.connect() as conn:
        prior = lookup_pricing(conn, body.model_ref, now_ts())
    if body.cache_read_cny_per_1m is None:
        cache_read_micro = prior.cache_read_micro_cny_per_1m if prior else 0
    else:
        cache_read_micro = cny_to_micro(body.cache_read_cny_per_1m)
    if body.cache_write_cny_per_1m is None:
        cache_write_micro = prior.cache_write_micro_cny_per_1m if prior else 0
    else:
        cache_write_micro = cny_to_micro(body.cache_write_cny_per_1m)

    def _optional_micro(raw: str | None) -> int | None:
        return None if raw is None else cny_to_micro(raw)

    upsert_pricing(
        server.services.db,
        model_ref=body.model_ref,
        input_micro=cny_to_micro(body.input_cny_per_1m),
        output_micro=cny_to_micro(body.output_cny_per_1m),
        cache_read_micro=cache_read_micro,
        cache_write_micro=cache_write_micro,
        effective_from=body.effective_from if body.effective_from is not None else now_ts(),
        enabled=body.enabled,
        actor_id=user.id,
        effective_to=body.effective_to,
        cost_input_micro=_optional_micro(body.cost_input_cny_per_1m),
        cost_output_micro=_optional_micro(body.cost_output_cny_per_1m),
        cost_cache_read_micro=_optional_micro(body.cost_cache_read_cny_per_1m),
        cost_cache_write_micro=_optional_micro(body.cost_cache_write_cny_per_1m),
        unit_price_micro=_optional_micro(body.unit_price_cny),
        hold_cap_micro=_optional_micro(body.hold_cap_cny),
        currency_note=body.currency_note,
        override_reason=body.override_reason,
    )
    return {"items": list_pricing(server.services.db)}


@admin_router.get("/sms-config", summary="Read SMS delivery settings without secrets")
async def get_sms(
    _user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return public_sms_config(
        load_sms_config(server.services.settings_repo, server.services.secret_repo)
    )


@admin_router.put("/sms-config", summary="Store SMS delivery settings")
async def put_sms(
    body: SmsConfigBody,
    _user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    if body.provider not in {"tencent", "mock"}:
        raise MossworkError(ErrorCode.FORBIDDEN, "sms provider must be tencent or mock", status=400)
    config = save_sms_config(
        server.services.settings_repo,
        server.services.secret_repo,
        provider=body.provider,
        sdk_app_id=body.sdk_app_id,
        sign_name=body.sign_name,
        template_id=body.template_id,
        region=body.region,
        secret_id=body.secret_id,
        secret_key=body.secret_key,
    )
    return public_sms_config(config)


@admin_router.post("/sms-config/test", summary="Send a test SMS")
async def test_sms(
    body: SmsTestBody,
    _user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    service = PhoneSmsService.from_services(server.services)
    result = service.send_code(body.phone, "login", client_ip="admin-test")
    config = load_sms_config(server.services.settings_repo, server.services.secret_repo)
    payload: dict[str, Any] = {"provider": config.provider or "unconfigured", **result}
    return payload


def _adjust_user_id(server: Any, body: AdjustBody) -> int:
    if body.user_id is not None:
        row = server.services.user_repo.get(body.user_id)
        if row is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "user not found")
        return body.user_id
    phone = normalize_phone(body.phone)
    if phone is None:
        raise MossworkError(ErrorCode.PHONE_AUTH_FAILED, "invalid phone", status=400)
    row = server.services.user_repo.get_by_phone(phone)
    if row is None:
        raise MossworkError(ErrorCode.NOT_FOUND, "user not found")
    return int(row.id)


@admin_router.post("/credits/adjust", summary="Manual credit adjustment")
async def adjust(
    body: AdjustBody,
    user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    applied = manual_adjust(
        server.services.db,
        user_id=_adjust_user_id(server, body),
        delta_micro=cny_to_micro(body.delta_cny),
        valid_days=body.valid_days,
        reason=body.reason,
        actor=user.username,
        bucket=body.bucket,
        idempotency_key=body.idempotency_key,
    )
    return applied


class OnlineRechargeBody(BaseModel):
    amount_cny: str
    provider: str = "mock"
    idempotency_key: str | None = None


class CardRedeemBody(BaseModel):
    card_no: str = Field(min_length=8, max_length=32)
    pin: str = Field(min_length=8, max_length=32)
    captcha_token: str | None = None


class PreferenceBody(BaseModel):
    low_balance_cny: str | None = None


@router.post("/recharge-orders", summary="Start an online recharge")
async def create_recharge(
    body: OnlineRechargeBody,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    from octop.infra.credits.recharge import RechargeService

    key = idempotency_key or body.idempotency_key
    if not key:
        raise MossworkError(
            ErrorCode.IDEMPOTENCY_CONFLICT, "idempotency key is required", status=400
        )
    return RechargeService(server.services.db).create_online(
        user_id=user.id,
        amount_micro=cny_to_micro(body.amount_cny),
        provider=body.provider,
        idempotency_key=key,
    )


@router.get("/recharge-orders", summary="List my recharge orders")
async def my_recharge_orders(
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.recharge import RechargeService

    return {"items": RechargeService(server.services.db).list_user_orders(user.id)}


@router.get("/recharge-orders/{order_no}", summary="Read one recharge order")
async def my_recharge_order(
    order_no: str,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.recharge import RechargeService

    return RechargeService(server.services.db).get_user_order(user.id, order_no, query=True)


@router.post("/recharge-orders/{order_no}/mock-pay", summary="Confirm a mock-channel payment")
async def mock_pay(
    order_no: str,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.recharge import RechargeService

    if not mock_enabled():
        raise MossworkError(ErrorCode.FORBIDDEN, "mock payments are disabled", status=403)
    service = RechargeService(server.services.db)
    order = service.get_user_order(user.id, order_no)
    record_mock_channel_paid(server.services.db, order_no)
    secret = mock_secret(server.services.secret_repo)
    body = json.dumps(
        {
            "event_id": f"mock-pay-{order_no}",
            "order_no": order_no,
            "amount_micro_cny": int(order["principal_micro_cny"]),
            "currency": "CNY",
            "paid": True,
            "provider_txn_id": f"mock-{order_no}",
        }
    ).encode()
    signature = hmac.new(secret, body, hashlib.sha256).hexdigest()
    result = apply_webhook(
        server.services.db,
        "mock",
        {"X-Mock-Signature": signature},
        body,
        secret=secret,
    )
    paid = RechargeService(server.services.db).get_user_order(user.id, order_no)
    return {"webhook": result["result"], "status": paid["status"], "order_no": order_no}


@router.post("/cards/redeem", summary="Redeem a prepaid card")
async def redeem_card(
    body: CardRedeemBody,
    request: Request,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.api.common.client_ip import resolve_client_ip
    from octop.infra.auth.turnstile import ensure_turnstile
    from octop.infra.credits.cards import CardService, load_card_pepper

    client_ip = resolve_client_ip(request)
    await ensure_turnstile(body.captcha_token, client_ip)
    return CardService(
        server.services.db, pepper=load_card_pepper(server.services.secret_repo)
    ).redeem(
        user_id=user.id,
        card_no=body.card_no,
        pin=body.pin,
        client_ip=client_ip,
    )


@router.get("/statements", summary="Monthly wallet statement")
async def statements(
    month: str = Query(pattern=r"^\d{4}-\d{2}$"),
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.recharge import shanghai_month_bounds

    start, end = shanghai_month_bounds(month)
    page = ledger_page(
        server.services.db, user.id, page=1, page_size=50, kind="all", start=start, end=end
    )
    return {"month": month, "user_id": user.id, "items": page["items"]}


@router.put("/preferences", summary="Wallet notification preferences")
async def preferences(
    body: PreferenceBody,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.billing import lock_account

    threshold = None if body.low_balance_cny is None else cny_to_micro(body.low_balance_cny)
    with server.services.db.transaction() as conn:
        lock_account(conn, user.id, now_ts(), server.services.db.dialect)
        conn.execute(
            "UPDATE credit_accounts SET low_balance_threshold_micro_cny = ?, updated_at = ? WHERE user_id = ?",
            (threshold, now_ts(), user.id),
        )
    return {"low_balance_cny": body.low_balance_cny}


class InvoiceBody(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    amount_cny: str
    order_no: str | None = None


@router.post("/invoices", summary="Request an invoice for paid balance")
async def request_invoice(
    body: InvoiceBody,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, str]:
    from octop.infra.credits.recharge import RechargeService

    return RechargeService(server.services.db).record_invoice(
        user_id=user.id,
        username=user.username,
        title=body.title,
        amount_cny=body.amount_cny,
        order_no=body.order_no,
    )
