"""User credit wallet and operator pricing, SMS, and adjustments."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, field_validator, model_validator

from octop.api.deps import current_user, get_server, require_admin
from octop.infra.agents.experts.default_agent import try_bootstrap_default_agent
from octop.infra.auth.phone_sms import PhoneSmsService
from octop.infra.auth.sms_delivery import load_sms_config, public_sms_config, save_sms_config
from octop.infra.credits.billing import (
    cny_to_micro,
    ledger_page,
    list_pricing,
    manual_adjust,
    upsert_pricing,
    wallet_summary,
)
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.identity.phone_auth import normalize_phone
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
    effective_from: int | None = None
    enabled: bool = True

    @field_validator(
        "input_cny_per_1m",
        "output_cny_per_1m",
        "cache_read_cny_per_1m",
        "cache_write_cny_per_1m",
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
    if kind not in {"all", "redeem", "consume", "expire", "adjust"}:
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
    current = {item["model_ref"]: item for item in list_pricing(server.services.db)}
    prior = current.get(body.model_ref)
    cache_read = body.cache_read_cny_per_1m
    cache_write = body.cache_write_cny_per_1m
    if cache_read is None:
        cache_read = str(prior["cache_read_cny_per_1m"]) if prior else "0"
    if cache_write is None:
        cache_write = str(prior["cache_write_cny_per_1m"]) if prior else "0"
    upsert_pricing(
        server.services.db,
        model_ref=body.model_ref,
        input_micro=cny_to_micro(body.input_cny_per_1m),
        output_micro=cny_to_micro(body.output_cny_per_1m),
        cache_read_micro=cny_to_micro(cache_read),
        cache_write_micro=cny_to_micro(cache_write),
        effective_from=body.effective_from if body.effective_from is not None else now_ts(),
        enabled=body.enabled,
        actor_id=user.id,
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
    )
    return applied
