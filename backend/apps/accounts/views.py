"""Authentication views. Thin: logic lives in services."""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from apps.audit.services import record_event
from apps.core.net import client_ip

from .forms import LoginForm, StyledPasswordChangeForm
from .models import UserSession
from .services import sessions, throttle


def _safe_next(request: HttpRequest) -> str:
    target = request.POST.get("next") or request.GET.get("next") or ""
    if target and url_has_allowed_host_and_scheme(target, {request.get_host()}, request.is_secure()):
        return target
    return reverse("dashboard:index")


@sensitive_post_parameters("password")
@csrf_protect
@never_cache
@require_http_methods(["GET", "POST"])
def login_view(request: HttpRequest) -> HttpResponse:
    if request.user.is_authenticated:
        return redirect("dashboard:index")

    form = LoginForm(request, data=request.POST or None)
    locked = False
    if request.method == "POST":
        ip = client_ip(request)
        username = (request.POST.get("username") or "").strip()[:150]
        if throttle.is_locked(ip, username):
            locked = True
            record_event("auth.login_blocked", request=request, metadata={"username": username})
        elif form.is_valid():
            user = form.get_user()
            throttle.reset(username)
            login(request, user)  # rotates the session key (session fixation protection)
            sessions.record_login(request, user)
            record_event("auth.login", request=request, actor=user)
            return HttpResponseRedirect(_safe_next(request))
        else:
            throttle.register_failure(ip, username)
            record_event("auth.login_failed", request=request, metadata={"username": username})

    if locked:
        status = 429
    elif request.method == "POST":
        status = 400
    else:
        status = 200
    return render(
        request,
        "accounts/login.html",
        {"form": form, "locked": locked, "next": request.GET.get("next", "")},
        status=status,
    )


@require_POST
def logout_view(request: HttpRequest) -> HttpResponse:
    if request.user.is_authenticated:
        record_event("auth.logout", request=request, actor=request.user)
        UserSession.objects.filter(session_key=request.session.session_key).delete()
    logout(request)
    return redirect("accounts:login")


@sensitive_post_parameters()
@login_required
@require_http_methods(["GET", "POST"])
def password_change_view(request: HttpRequest) -> HttpResponse:
    form = StyledPasswordChangeForm(request.user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        user.password_changed_at = timezone.now()
        user.save(update_fields=["password_changed_at"])
        old_key = request.session.session_key
        update_session_auth_hash(request, user)  # rotates the session key; others are invalidated
        sessions.rekey(old_key, request.session.session_key)
        sessions.revoke_all_except(user, request.session.session_key)
        record_event("auth.password_changed", request=request, actor=user)
        messages.success(request, "Password updated. All other sessions were signed out.")
        return redirect("accounts:security")
    return render(request, "accounts/password_change.html", {"form": form}, status=400 if form.errors else 200)


@login_required
@require_http_methods(["GET"])
def security_view(request: HttpRequest) -> HttpResponse:
    return render(
        request,
        "accounts/security.html",
        {
            "tracked_sessions": UserSession.objects.filter(user=request.user),
            "current_key": request.session.session_key,
        },
    )


@login_required
@require_POST
def revoke_session_view(request: HttpRequest, session_id: int) -> HttpResponse:
    tracked = UserSession.objects.filter(user=request.user, pk=session_id).first()
    if tracked and tracked.session_key == request.session.session_key:
        messages.error(request, "Use Sign out to end your current session.")
    elif sessions.revoke(request.user, session_id):
        record_event("auth.session_revoked", request=request, actor=request.user, metadata={"session": session_id})
        messages.success(request, "Session revoked.")
    else:
        messages.error(request, "Session not found.")
    return redirect("accounts:security")


@login_required
@require_POST
def revoke_other_sessions_view(request: HttpRequest) -> HttpResponse:
    count = sessions.revoke_all_except(request.user, request.session.session_key)
    record_event("auth.sessions_revoked", request=request, actor=request.user, metadata={"count": count})
    messages.success(request, f"Signed out {count} other session(s).")
    return redirect("accounts:security")
