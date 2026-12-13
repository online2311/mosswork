"""Public event claim API and operator campaign administration."""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import Response as RawResponse
from pydantic import BaseModel, Field

from octop.api.deps import get_server, require_admin
from octop.api.routers.auth import _client_ip
from octop.api.routers.auth_phone import _promo
from octop.infra.agents.experts.default_agent import try_bootstrap_default_agent
from octop.infra.auth.phone_sms import PhoneSmsService
from octop.infra.auth.turnstile import public_turnstile
from octop.infra.credits.billing import cny_to_micro
from octop.infra.credits.reconcile import (
    build_reconciliation_xlsx,
    reconciliation_download_name,
    reconciliation_overview,
)
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.users.identity import User

public_router = APIRouter(dependencies=[])
admin_router = APIRouter()

_hits: dict[str, list[float]] = {}
_hits_lock = threading.Lock()
_MAX_HIT_KEYS = 4096


def _prune_hits(store: dict[str, list[float]], now: float, window: float) -> None:
    stale = [key for key, stamps in store.items() if not stamps or now - stamps[-1] >= window]
    for key in stale:
        store.pop(key, None)
    overflow = len(store) - _MAX_HIT_KEYS
    if overflow <= 0:
        return
    oldest = sorted(store, key=lambda key: store[key][-1] if store[key] else 0)
    for key in oldest[:overflow]:
        store.pop(key, None)


def _no_referrer(response: Response) -> None:
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"


def _burst(ip: str) -> None:
    raw = os.environ.get("MOSSWORK_PUBLIC_EVENT_RATE_LIMIT", "60").strip()
    try:
        limit = int(raw)
    except ValueError:
        limit = 60
    if limit <= 0:
        return
    now = time.time()
    with _hits_lock:
        _prune_hits(_hits, now, 60)
        recent = [stamp for stamp in _hits.get(ip, []) if now - stamp < 60]
        if len(recent) >= limit:
            raise MossworkError(ErrorCode.SMS_RATE_LIMITED, "too many requests", status=429)
        recent.append(now)
        _hits[ip] = recent


class ClaimBody(BaseModel):
    qr_token: str = Field(min_length=8, max_length=64)
    phone: str = Field(min_length=5, max_length=32)
    code: str = Field(min_length=6, max_length=6)
    display_name: str | None = Field(default=None, max_length=80)
    captcha_token: str | None = None


class CampaignBody(BaseModel):
    slug: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=120)
    subtitle: str | None = None
    amount_cny: str = "1000.00"
    valid_days: int = 365
    grant_model_refs: list[str] = Field(default_factory=list)
    grant_role_id: str | None = None
    max_claims_per_user: int = 1
    auto_redeem_on_claim: bool = True
    require_credit_billing: bool = True
    status: Literal["draft", "active", "paused", "ended"] = "draft"
    starts_at: int | None = None
    ends_at: int | None = None


class CampaignPatch(BaseModel):
    name: str | None = None
    subtitle: str | None = None
    status: Literal["draft", "active", "paused", "ended"] | None = None
    starts_at: int | None = None
    ends_at: int | None = None
    grant_model_refs: list[str] | None = None
    grant_role_id: str | None = None
    max_claims_per_user: int | None = None
    auto_redeem_on_claim: bool | None = None


class BatchBody(BaseModel):
    count: int = Field(ge=1, le=5000)
    batch_no: str = Field(min_length=1, max_length=64)
    code_prefix: str = ""


class RevokeBody(BaseModel):
    note: str | None = None


def _amount_micro(amount_cny: str) -> int:
    micro = cny_to_micro(amount_cny)
    if micro <= 0:
        raise MossworkError(ErrorCode.FORBIDDEN, "amount must be positive", status=400)
    return micro


@public_router.get("/vouchers/{qr_token}", summary="Public gift-card landing state")
async def public_voucher(
    qr_token: str,
    request: Request,
    response: Response,
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    _no_referrer(response)
    _burst(_client_ip(request))
    payload = _promo(server).public_view(qr_token)
    payload["captcha"] = public_turnstile()
    return payload


@public_router.post("/claim", summary="Claim a gift card with a verified phone")
async def claim_voucher(
    body: ClaimBody,
    request: Request,
    response: Response,
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    _no_referrer(response)
    _burst(_client_ip(request))
    # Turnstile is single-use. send-code already consumed it; claim only checks the SMS code.
    del body.captcha_token
    sms = PhoneSmsService.from_services(server.services)
    phone = sms.verify(body.phone, "event_claim", body.code)
    result = _promo(server).claim(
        qr_token=body.qr_token,
        phone=phone,
        display_name=body.display_name,
    )
    user_id = int(result.pop("user_id"))
    if result.get("is_new_user") or result.get("auto_redeemed"):
        await try_bootstrap_default_agent(server, user_id=user_id, locale="zh")
    return result


@admin_router.get("/campaigns", summary="List campaigns")
async def list_campaigns(
    _user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return {"items": _promo(server).list_campaigns()}


@admin_router.post("/campaigns", summary="Create an external event campaign")
async def create_campaign(
    body: CampaignBody,
    user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    payload = body.model_dump()
    payload["amount_micro_cny"] = _amount_micro(body.amount_cny)
    return _promo(server).create_campaign(user.id, payload)


@admin_router.get("/campaigns/{campaign_id}", summary="Campaign totals")
async def get_campaign(
    campaign_id: int,
    _user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _promo(server).campaign_detail(campaign_id)


@admin_router.patch("/campaigns/{campaign_id}", summary="Update a campaign")
async def patch_campaign(
    campaign_id: int,
    body: CampaignPatch,
    user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _promo(server).update_campaign(
        campaign_id,
        body.model_dump(exclude_unset=True),
        actor_id=user.id,
    )


@admin_router.post(
    "/campaigns/{campaign_id}/vouchers/batch", summary="Issue one-card-one-code vouchers"
)
async def issue_batch(
    campaign_id: int,
    body: BatchBody,
    user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _promo(server).issue_batch(
        campaign_id,
        count=body.count,
        batch_no=body.batch_no,
        code_prefix=body.code_prefix,
        actor_id=user.id,
    )


@admin_router.get("/campaigns/{campaign_id}/vouchers", summary="List vouchers in a campaign")
async def list_vouchers(
    campaign_id: int,
    _user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return {"items": _promo(server).list_vouchers(campaign_id)}


@admin_router.get(
    "/campaigns/{campaign_id}/reconciliation",
    summary="Campaign reconciliation snapshot",
)
async def campaign_reconciliation(
    campaign_id: int,
    start: int | None = None,
    end: int | None = None,
    _user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return reconciliation_overview(
        server.services.db, campaign_id=campaign_id, start=start, end=end
    )


@admin_router.get("/campaigns/{campaign_id}/vouchers/export", summary="Export print files")
async def export_vouchers(
    campaign_id: int,
    batch_no: str | None = None,
    format: Literal["csv", "zip"] = Query(default="csv"),  # noqa: A002
    _user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> RawResponse:
    service = _promo(server)
    if format == "zip":
        content = service.export_zip(campaign_id, batch_no)
        media = "application/zip"
        filename = f"vouchers-{campaign_id}.zip"
    else:
        content = service.export_csv(campaign_id, batch_no)
        media = "text/csv; charset=utf-8"
        filename = f"vouchers-{campaign_id}.csv"
    return RawResponse(
        content,
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Referrer-Policy": "no-referrer",
        },
    )


@admin_router.post("/vouchers/{voucher_id}/revoke", summary="Revoke an unredeemed voucher")
async def revoke_voucher(
    voucher_id: int,
    body: RevokeBody,
    user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _promo(server).revoke(voucher_id, actor_id=user.id, note=body.note)


@admin_router.get("/vouchers/lookup", summary="Look up a voucher by code or QR token")
async def lookup_voucher(
    q: str = Query(min_length=1, max_length=80),
    _user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _promo(server).lookup_voucher(q)


def _export_day(server: Any) -> str:
    name = "UTC"
    config = getattr(server, "config", None)
    configured = getattr(config, "default_timezone", None) if config is not None else None
    if isinstance(configured, str) and configured.strip():
        name = configured.strip()
    try:
        zone = ZoneInfo(name)
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("UTC")
    return datetime.now(zone).strftime("%Y%m%d")


@admin_router.get("/reconciliation", summary="Campaign reconciliation snapshot")
async def reconciliation_snapshot(
    campaign_id: int | None = None,
    start: int | None = None,
    end: int | None = None,
    _user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return reconciliation_overview(
        server.services.db, campaign_id=campaign_id, start=start, end=end
    )


@admin_router.get("/reconciliation/export.xlsx", summary="Export campaign reconciliation")
async def export_reconciliation(
    campaign_id: int | None = None,
    start: int | None = None,
    end: int | None = None,
    _user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> RawResponse:
    filename = reconciliation_download_name(server.services.db, campaign_id, _export_day(server))
    content = build_reconciliation_xlsx(
        server.services.db, campaign_id=campaign_id, start=start, end=end
    )
    return RawResponse(
        content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Referrer-Policy": "no-referrer",
        },
    )
