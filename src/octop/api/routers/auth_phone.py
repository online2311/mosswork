"""Standalone phone SMS login shared by H5, web, and the desktop shell."""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from octop import __version__
from octop.api.deps import get_server, sign_token
from octop.api.routers.auth import _client_ip, _user_json
from octop.infra.auth.phone_sms import PhoneSmsService
from octop.infra.auth.turnstile import ensure_turnstile, public_turnstile
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.identity.phone_auth import normalize_phone
from octop.infra.promos.service import PromoService

router = APIRouter()
_login_hits: dict[str, list[float]] = {}
_login_lock = threading.Lock()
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


def reset_phone_login_limits() -> None:
    with _login_lock:
        _login_hits.clear()


def enforce_phone_login_limit(ip: str, phone: str) -> None:
    """Bound passwordless login attempts by client address and phone number."""
    try:
        limit = int(os.environ.get("MOSSWORK_PHONE_LOGIN_LIMIT", "10"))
        window = int(os.environ.get("MOSSWORK_PHONE_LOGIN_WINDOW", "600"))
    except ValueError:
        limit, window = 10, 600
    if limit <= 0:
        return
    now = time.time()
    with _login_lock:
        _prune_hits(_login_hits, now, window)
        for key in (f"ip:{ip or 'unknown'}", f"phone:{phone}"):
            recent = [stamp for stamp in _login_hits.get(key, []) if now - stamp < window]
            if len(recent) >= limit:
                raise MossworkError(ErrorCode.SMS_RATE_LIMITED, "too many login attempts", status=429)
            recent.append(now)
            _login_hits[key] = recent


class SendCodeBody(BaseModel):
    phone: str = Field(min_length=5, max_length=32)
    purpose: Literal["login", "event_claim"] = "login"
    captcha_token: str | None = None


class PhoneLoginBody(BaseModel):
    phone: str = Field(min_length=5, max_length=32)
    code: str = Field(min_length=6, max_length=6)


def _no_referrer(response: Response) -> None:
    response.headers["Referrer-Policy"] = "no-referrer"


def _mask_phone(phone: str | None) -> str | None:
    if not phone or len(phone) < 7:
        return phone
    return f"{phone[:3]}****{phone[-4:]}"


def _promo(server: Any) -> PromoService:
    base = server.services.config.company_url or ""
    return PromoService(server.services.db, base_url=base, version=__version__)


@router.get("/phone/captcha", summary="Public Turnstile config for phone login")
async def phone_captcha(response: Response) -> dict[str, Any]:
    _no_referrer(response)
    return public_turnstile()


@router.post("/phone/send-code", summary="Send a standalone phone verification code")
async def send_code(
    body: SendCodeBody,
    request: Request,
    response: Response,
    server: Any = Depends(get_server),
) -> dict[str, int]:
    _no_referrer(response)
    await ensure_turnstile(body.captcha_token, _client_ip(request))
    service = PhoneSmsService.from_services(server.services)
    return service.send_code(body.phone, body.purpose, client_ip=_client_ip(request))


@router.post("/phone/login", summary="Sign in with a phone verification code")
async def phone_login(
    body: PhoneLoginBody,
    request: Request,
    response: Response,
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    _no_referrer(response)
    phone = normalize_phone(body.phone) or ""
    enforce_phone_login_limit(_client_ip(request), phone)
    service = PhoneSmsService.from_services(server.services)
    phone = service.verify(body.phone, "login", body.code)
    row = server.services.user_repo.get_by_phone(phone)
    if row is None:
        raise MossworkError(ErrorCode.PHONE_AUTH_FAILED, "phone is not registered", status=404)
    if row.disabled:
        raise MossworkError(ErrorCode.USER_DISABLED, "user disabled")
    secret = server.services.secret_repo.get("jwt")
    if secret is None:
        raise MossworkError(ErrorCode.INTERNAL_ERROR, "jwt secret missing")
    ttl = server.services.config.access_token_ttl_seconds
    token = sign_token(secret, sub=row.id, uname=row.username, role=row.role, ttl_seconds=ttl)
    user = server.user_manager.get_by_id(row.id)
    payload = _user_json(user, locale=row.locale)
    payload["phone"] = _mask_phone(row.phone)
    with server.services.db.connect() as conn:
        pending = conn.execute(
            """
            SELECT COUNT(*) AS n FROM promo_vouchers
            WHERE claimed_by_user_id = ? AND status = 'claimed'
            """,
            (row.id,),
        ).fetchone()
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": ttl,
        "user": payload,
        "pending_vouchers_count": int(pending["n"]),
    }


@router.get("/phone/handoff", summary="Exchange a one-time claim handoff token")
async def consume_handoff(
    response: Response,
    handoff_token: str,
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    _no_referrer(response)
    consumed = _promo(server).consume_handoff(handoff_token)
    phone = str(consumed["phone"])
    return {
        "phone": phone,
        "phone_masked": _mask_phone(phone),
        "voucher_code": consumed["voucher_code"],
    }


def normalize_login_phone(raw: str) -> str:
    phone = normalize_phone(raw)
    if phone is None:
        raise MossworkError(ErrorCode.PHONE_AUTH_FAILED, "invalid phone", status=400)
    return phone
