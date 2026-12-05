"""Login rate limiting backed by the Django cache (Redis in production).

Failures are counted per client IP and per username independently, so an
attacker can neither brute-force one account from many IPs nor many
accounts from one IP. A successful login clears the username counter.
"""

from __future__ import annotations

import hashlib

from django.conf import settings
from django.core.cache import cache


def _key(kind: str, value: str) -> str:
    digest = hashlib.sha256(value.lower().encode()).hexdigest()[:32]
    return f"login-fail:{kind}:{digest}"


def _keys(ip: str | None, username: str) -> list[str]:
    keys = [_key("user", username)] if username else []
    if ip:
        keys.append(_key("ip", ip))
    return keys


def is_locked(ip: str | None, username: str) -> bool:
    limit = settings.CODEON_LOGIN_MAX_ATTEMPTS
    return any((cache.get(k) or 0) >= limit for k in _keys(ip, username))


def register_failure(ip: str | None, username: str) -> None:
    ttl = settings.CODEON_LOGIN_LOCKOUT_SECONDS
    for key in _keys(ip, username):
        if cache.add(key, 1, ttl):
            continue
        try:
            cache.incr(key)
        except ValueError:  # expired between add() and incr()
            cache.set(key, 1, ttl)


def reset(username: str) -> None:
    cache.delete(_key("user", username))
