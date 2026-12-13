"""Public payment webhooks. JWT is skipped for this prefix."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import PlainTextResponse, Response

from octop.api.deps import get_server
from octop.infra.payments import mock_secret
from octop.infra.payments.webhook import apply_webhook

router = APIRouter()


@router.post("/webhooks/{provider}", summary="Payment provider webhook")
async def payment_webhook(
    provider: str,
    request: Request,
    server: Any = Depends(get_server),
) -> Response:
    body = await request.body()
    secret = mock_secret(server.services.secret_repo)
    result = apply_webhook(
        server.services.db, provider, dict(request.headers), body, secret=secret
    )
    if provider.startswith("alipay"):
        return PlainTextResponse("success" if result["result"] != "rejected" else "fail")
    status = 400 if result["result"] in {"rejected", "mismatch"} else 200
    return Response(status_code=status)
