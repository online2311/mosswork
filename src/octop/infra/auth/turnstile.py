"""Cloudflare Turnstile for public event registration.

Environment:
- ``TURNSTILE_SITE_KEY`` / ``TURNSTILE_SECRET_KEY`` — production widget and siteverify.
- ``TURNSTILE_MOCK=1`` — local/tests accept ``TURNSTILE_MOCK_TOKEN`` (default ``mock-ok``)
  and do not call Cloudflare. Secrets are never hard-coded.
"""

from __future__ import annotations

import hmac
import os
from dataclasses import dataclass
from typing import Any

import httpx

from octop.infra.errors import ErrorCode, MossworkError

_SITEVERIFY = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
_DEFAULT_MOCK_TOKEN = "mock-ok"
_TIMEOUT = httpx.Timeout(10.0, connect=5.0)


@dataclass(frozen=True)
class TurnstileConfig:
    site_key: str
    secret_key: str
    mock: bool
    mock_token: str

    @property
    def configured(self) -> bool:
        return self.mock or bool(self.site_key and self.secret_key)


def load_turnstile() -> TurnstileConfig:
    mock = os.environ.get("TURNSTILE_MOCK", "").strip().lower() in {"1", "true", "yes", "on"}
    site_key = os.environ.get("TURNSTILE_SITE_KEY", "").strip()
    secret = os.environ.get("TURNSTILE_SECRET_KEY", "").strip()
    token = os.environ.get("TURNSTILE_MOCK_TOKEN", "").strip() or _DEFAULT_MOCK_TOKEN
    return TurnstileConfig(site_key=site_key, secret_key=secret, mock=mock, mock_token=token)


def public_turnstile() -> dict[str, Any]:
    config = load_turnstile()
    if config.mock:
        return {"provider": "mock", "site_key": "", "mock": True}
    if config.site_key and config.secret_key:
        return {"provider": "turnstile", "site_key": config.site_key, "mock": False}
    return {"provider": "unconfigured", "site_key": "", "mock": False}


async def ensure_turnstile(
    token: str | None,
    client_ip: str = "",
    *,
    transport: Any | None = None,
) -> None:
    """Fail closed unless mock mode accepts the test token or siteverify succeeds."""
    config = load_turnstile()
    presented = (token or "").strip()
    if config.mock:
        if not hmac_equal(presented, config.mock_token):
            raise MossworkError(ErrorCode.CAPTCHA_FAILED, "Captcha verification failed. Try again.")
        return
    if not config.site_key or not config.secret_key:
        raise MossworkError(
            ErrorCode.CAPTCHA_REQUIRED,
            "Turnstile is not configured",
            status=503,
        )
    if not presented:
        raise MossworkError(
            ErrorCode.CAPTCHA_REQUIRED,
            "This server requires a captcha token to sign in.",
        )
    poster = transport or _post_siteverify
    try:
        body = await poster(config.secret_key, presented, client_ip)
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        raise MossworkError(ErrorCode.CAPTCHA_FAILED, "Captcha verification failed. Try again.") from exc
    if not isinstance(body, dict) or body.get("success") is not True:
        raise MossworkError(ErrorCode.CAPTCHA_FAILED, "Captcha verification failed. Try again.")


def hmac_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(left, right)


async def _post_siteverify(secret: str, token: str, client_ip: str) -> dict[str, Any]:
    data = {"secret": secret, "response": token}
    if client_ip:
        data["remoteip"] = client_ip
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        response = await client.post(_SITEVERIFY, data=data)
        response.raise_for_status()
        parsed = response.json()
    if not isinstance(parsed, dict):
        raise ValueError("turnstile response was not an object")
    return parsed
