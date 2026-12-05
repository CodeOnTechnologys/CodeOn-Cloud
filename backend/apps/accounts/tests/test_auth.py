import pytest
from django.contrib.sessions.models import Session
from django.test import Client, override_settings
from django.urls import NoReverseMatch, reverse

from apps.accounts.models import UserSession
from apps.audit.models import AuditEvent
from conftest import PASSWORD

pytestmark = pytest.mark.django_db


def test_login_page_renders(client):
    response = client.get("/accounts/login/")
    assert response.status_code == 200
    assert b"Sign in to CodeOn Cloud" in response.content


def test_successful_login_creates_tracked_session_and_audit(client, admin_user):
    response = client.post("/accounts/login/", {"username": "admin", "password": PASSWORD})
    assert response.status_code == 302
    assert response["Location"] == "/"
    assert UserSession.objects.filter(user=admin_user).count() == 1
    assert AuditEvent.objects.filter(action="auth.login", actor=admin_user).exists()


def test_failed_login_is_rejected_and_audited(client, admin_user):
    response = client.post("/accounts/login/", {"username": "admin", "password": "wrong"})
    assert response.status_code == 400
    assert b"Invalid username or password" in response.content
    assert AuditEvent.objects.filter(action="auth.login_failed").exists()


@override_settings(CODEON_LOGIN_MAX_ATTEMPTS=3)
def test_login_rate_limit_blocks_even_correct_password(client, admin_user):
    for _ in range(3):
        client.post("/accounts/login/", {"username": "admin", "password": "wrong"})
    response = client.post("/accounts/login/", {"username": "admin", "password": PASSWORD})
    assert response.status_code == 429
    assert "_auth_user_id" not in client.session
    assert AuditEvent.objects.filter(action="auth.login_blocked").exists()


@override_settings(CODEON_LOGIN_MAX_ATTEMPTS=3)
def test_rate_limit_applies_per_username_across_ips(admin_user):
    for i in range(3):
        Client(REMOTE_ADDR=f"10.0.0.{i + 1}").post("/accounts/login/", {"username": "admin", "password": "x"})
    response = Client(REMOTE_ADDR="10.0.0.99").post("/accounts/login/", {"username": "admin", "password": PASSWORD})
    assert response.status_code == 429


def test_open_redirect_is_blocked(client, admin_user):
    response = client.post(
        "/accounts/login/?next=https://evil.example/",
        {"username": "admin", "password": PASSWORD, "next": "https://evil.example/"},
    )
    assert response["Location"] == "/"


def test_no_public_registration_route():
    for name in ("accounts:signup", "accounts:register"):
        with pytest.raises(NoReverseMatch):
            reverse(name)


def test_dashboard_requires_login(client):
    response = client.get("/")
    assert response.status_code == 302
    assert response["Location"].startswith("/accounts/login/")


def test_logout_requires_post_and_ends_session(auth_client):
    assert auth_client.get("/accounts/logout/").status_code == 405
    response = auth_client.post("/accounts/logout/")
    assert response.status_code == 302
    assert auth_client.get("/").status_code == 302


def test_password_change_signs_out_other_sessions(admin_user):
    a, b = Client(), Client()
    for c in (a, b):
        c.post("/accounts/login/", {"username": "admin", "password": PASSWORD})
    new = "Another-Strong-Pass-42"
    response = a.post(
        "/accounts/security/password/",
        {"old_password": PASSWORD, "new_password1": new, "new_password2": new},
    )
    assert response.status_code == 302
    assert a.get("/").status_code == 200  # current session kept
    assert b.get("/").status_code == 302  # other session revoked
    admin_user.refresh_from_db()
    assert admin_user.password_changed_at is not None


def test_weak_password_rejected(auth_client):
    response = auth_client.post(
        "/accounts/security/password/",
        {"old_password": PASSWORD, "new_password1": "short", "new_password2": "short"},
    )
    assert response.status_code == 400


def test_revoke_other_session(admin_user):
    a, b = Client(), Client()
    for c in (a, b):
        c.post("/accounts/login/", {"username": "admin", "password": PASSWORD})
    other = UserSession.objects.exclude(session_key=a.session.session_key).get()
    response = a.post(f"/accounts/security/sessions/{other.pk}/revoke/")
    assert response.status_code == 302
    assert not Session.objects.filter(session_key=other.session_key).exists()
    assert b.get("/").status_code == 302


def test_cannot_revoke_another_users_session(auth_client, django_user_model):
    django_user_model.objects.create_user("other", password=PASSWORD)
    c = Client()
    c.post("/accounts/login/", {"username": "other", "password": PASSWORD})
    foreign = UserSession.objects.get(user__username="other")
    auth_client.post(f"/accounts/security/sessions/{foreign.pk}/revoke/")
    assert UserSession.objects.filter(pk=foreign.pk).exists()


def test_security_page_lists_sessions(auth_client):
    response = auth_client.get("/accounts/security/")
    assert response.status_code == 200
    assert b"This session" in response.content
