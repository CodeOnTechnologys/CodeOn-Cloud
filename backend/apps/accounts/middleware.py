from __future__ import annotations

from collections.abc import Callable

from django.contrib.auth import logout
from django.http import HttpRequest, HttpResponse

from .models import UserSession
from .services import sessions


class SessionTrackingMiddleware:
    """Keeps UserSession.last_seen_at fresh and enforces revocation.

    If a session was revoked from another device its tracking row is gone,
    so the request is logged out even if the session cookie is still valid.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            key = request.session.session_key
            if key and not UserSession.objects.filter(session_key=key, user=user).exists():
                logout(request)
            else:
                sessions.touch(request)
        return self.get_response(request)
