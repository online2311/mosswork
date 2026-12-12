"""Resolve the client address for security-sensitive decisions.

``X-Forwarded-For`` is caller-supplied, so anything that throttles or rate-limits
on it can be reset by varying one header. The rules here keep that header usable
behind a reverse proxy while refusing to trust it from an arbitrary peer:

* The direct peer address is always trusted.
* Forwarded headers are honoured only when the peer is loopback or belongs to
  ``TRUSTED_PROXY_CIDRS`` (Docker bridge networks, Nginx, cloudflared).
* Behind Cloudflare, ``CF-Connecting-IP`` is the client address those proxies saw.
* Otherwise the **right-most** ``X-Forwarded-For`` hop is used. A trusted proxy
  appends the address it observed; values to its left may have been supplied by
  the client itself.
"""

from __future__ import annotations

import ipaddress
import os
from typing import Any

UNKNOWN_CLIENT = "unknown"


def _peer_address(request: Any) -> str:
    client = getattr(request, "client", None)
    host = getattr(client, "host", None) if client is not None else None
    return host.strip() if isinstance(host, str) and host.strip() else ""


def _is_loopback(address: str) -> bool:
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


def _trusted_proxy(address: str) -> bool:
    if _is_loopback(address):
        return True
    raw = os.environ.get("TRUSTED_PROXY_CIDRS", "")
    try:
        peer = ipaddress.ip_address(address)
    except ValueError:
        return False
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            if peer in ipaddress.ip_network(item, strict=False):
                return True
        except ValueError:
            continue
    return False


def _header(request: Any, name: str) -> str:
    headers = getattr(request, "headers", None)
    if headers is None:
        return ""
    value = headers.get(name)
    return value.strip() if isinstance(value, str) else ""


def _forwarded_for_rightmost(request: Any) -> str:
    raw = _header(request, "x-forwarded-for")
    if not raw:
        return ""
    hops = [part.strip() for part in raw.split(",") if part.strip()]
    return hops[-1] if hops else ""


def resolve_client_ip(request: Any) -> str:
    """The address to key rate limits on.

    Falls back to :data:`UNKNOWN_CLIENT` when the ASGI scope carries no peer
    (e.g. an in-process test client), which collapses those callers into a single
    bucket rather than giving each request a fresh one.
    """
    peer = _peer_address(request)
    if peer and _trusted_proxy(peer):
        cloudflare = _header(request, "cf-connecting-ip")
        if cloudflare:
            try:
                ipaddress.ip_address(cloudflare)
            except ValueError:
                cloudflare = ""
            if cloudflare:
                return cloudflare
        forwarded = _forwarded_for_rightmost(request)
        if forwarded:
            return forwarded
    return peer or UNKNOWN_CLIENT
