"""Request helpers."""

from __future__ import annotations

import ipaddress

from django.conf import settings
from django.http import HttpRequest


def client_ip(request: HttpRequest) -> str | None:
    """Best-effort client IP that cannot be spoofed via X-Forwarded-For.

    Only the right-most N entries appended by our own trusted proxies
    (CODEON_TRUSTED_PROXY_COUNT) are trusted.
    """
    remote = request.META.get("REMOTE_ADDR")
    proxies = getattr(settings, "CODEON_TRUSTED_PROXY_COUNT", 0)
    if proxies > 0:
        forwarded = [p.strip() for p in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",") if p.strip()]
        if len(forwarded) >= proxies:
            remote = forwarded[-proxies]
    try:
        return str(ipaddress.ip_address(remote)) if remote else None
    except ValueError:
        return None


def user_agent(request: HttpRequest) -> str:
    return request.META.get("HTTP_USER_AGENT", "")[:300]
