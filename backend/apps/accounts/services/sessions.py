"""Tracked session management."""

from __future__ import annotations

from datetime import timedelta

from django.contrib.sessions.models import Session
from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone

from apps.core.net import client_ip, user_agent

from ..models import User, UserSession

LAST_SEEN_RESOLUTION = timedelta(seconds=60)


def record_login(request: HttpRequest, user: User) -> None:
    if not request.session.session_key:
        request.session.save()
    UserSession.objects.update_or_create(
        session_key=request.session.session_key,
        defaults={"user": user, "ip_address": client_ip(request), "user_agent": user_agent(request)},
    )


def touch(request: HttpRequest) -> None:
    key = request.session.session_key
    if not key:
        return
    now = timezone.now()
    UserSession.objects.filter(session_key=key, last_seen_at__lt=now - LAST_SEEN_RESOLUTION).update(last_seen_at=now)


def rekey(old_key: str | None, new_key: str | None) -> None:
    """Follow a session-key rotation (e.g. after a password change)."""
    if old_key and new_key and old_key != new_key:
        UserSession.objects.filter(session_key=old_key).update(session_key=new_key)


@transaction.atomic
def revoke(user: User, session_id: int) -> bool:
    tracked = UserSession.objects.filter(user=user, pk=session_id).first()
    if tracked is None:
        return False
    Session.objects.filter(session_key=tracked.session_key).delete()
    tracked.delete()
    return True


@transaction.atomic
def revoke_all_except(user: User, keep_session_key: str | None) -> int:
    qs = UserSession.objects.filter(user=user).exclude(session_key=keep_session_key or "")
    keys = list(qs.values_list("session_key", flat=True))
    Session.objects.filter(session_key__in=keys).delete()
    count, _ = qs.delete()
    return count


def purge_stale() -> int:
    """Delete tracking rows whose Django session no longer exists or has expired."""
    live = Session.objects.filter(expire_date__gt=timezone.now()).values_list("session_key", flat=True)
    count, _ = UserSession.objects.exclude(session_key__in=live).delete()
    return count
