import base64

import pytest
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import connection
from django.test import override_settings

from apps.core import crypto, validators as v
from apps.core.redaction import REDACTED, redact

KEY_A = "a:" + base64.b64encode(b"\x02" * 32).decode()
KEY_B = "b:" + base64.b64encode(b"\x03" * 32).decode()


# ----------------------------------------------------------------- crypto
def test_encrypt_roundtrip_and_randomized():
    ring = crypto.parse_keyring(KEY_A)
    t1, t2 = ring.encrypt("s3cret", "ctx"), ring.encrypt("s3cret", "ctx")
    assert t1 != t2 and "s3cret" not in t1
    assert ring.decrypt(t1, "ctx") == "s3cret"


def test_tampering_and_wrong_context_detected():
    ring = crypto.parse_keyring(KEY_A)
    token = ring.encrypt("value", "app.model.field")
    with pytest.raises(crypto.DecryptionError):
        ring.decrypt(token, "app.model.other_field")
    tampered = token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB")
    with pytest.raises(crypto.DecryptionError):
        ring.decrypt(tampered, "app.model.field")


def test_key_rotation():
    old = crypto.parse_keyring(KEY_A)
    token = old.encrypt("value", "ctx")
    new = crypto.parse_keyring(f"{KEY_B},{KEY_A}")
    assert new.decrypt(token, "ctx") == "value"
    assert new.key_id_of(new.encrypt("value", "ctx")) == "b"
    with pytest.raises(crypto.DecryptionError):
        crypto.parse_keyring(KEY_B).decrypt(token, "ctx")


@pytest.mark.parametrize("spec", ["", "nocolon", "a:notbase64!!", "a:" + base64.b64encode(b"short").decode(), f"{KEY_A},{KEY_A}"])
def test_invalid_keyrings_rejected(spec):
    with pytest.raises(ImproperlyConfigured):
        crypto.parse_keyring(spec)


@pytest.mark.django_db
def test_encrypted_field_stores_only_ciphertext():
    from apps.git_integrations.models import GitCredential

    cred = GitCredential(name="gh")
    cred.set_token("ghp_" + "x" * 36)
    cred.save()
    with connection.cursor() as cursor:
        cursor.execute("SELECT token FROM git_integrations_gitcredential")
        raw = cursor.fetchone()[0]
    assert raw.startswith("enc:v1:") and "ghp_" not in raw
    assert GitCredential.objects.get(pk=cred.pk).token == "ghp_" + "x" * 36
    assert cred.token_hint == "xxxx"


@pytest.mark.django_db
def test_rotate_secrets_command_reencrypts():
    from django.core.management import call_command

    from apps.git_integrations.models import GitCredential

    crypto.get_keyring.cache_clear()
    with override_settings(CODEON_ENCRYPTION_KEYS=KEY_A):
        GitCredential.objects.create(name="gh", token="tok-123456")
    crypto.get_keyring.cache_clear()
    try:
        with override_settings(CODEON_ENCRYPTION_KEYS=f"{KEY_B},{KEY_A}"):
            call_command("codeon_rotate_secrets")
            with connection.cursor() as cursor:
                cursor.execute("SELECT token FROM git_integrations_gitcredential")
                assert cursor.fetchone()[0].startswith("enc:v1:b:")
            crypto.get_keyring.cache_clear()
            assert GitCredential.objects.get().token == "tok-123456"
    finally:
        crypto.get_keyring.cache_clear()


# --------------------------------------------------------------- redaction
@pytest.mark.parametrize(
    "text,leak",
    [
        ("cloning with ghp_" + "a" * 36, "ghp_" + "a" * 36),
        ("https://user:hunter22@github.com/x/y.git", "hunter22"),
        ("DATABASE_PASSWORD=supersecret", "supersecret"),
        ("Authorization: Bearer abcdefghijklmnop", "abcdefghijklmnop"),
        ("API_KEY: 'k-123456789'", "k-123456789"),
    ],
)
def test_redaction_patterns(text, leak):
    out = redact(text)
    assert leak not in out and REDACTED in out


def test_redaction_known_values():
    assert redact("value is my-env-secret!", ["my-env-secret"]) == f"value is {REDACTED}!"
    assert redact("abc", ["abc"]) == "abc"  # too short to redact safely


# -------------------------------------------------------------- validators
@pytest.mark.parametrize("bad", ["../etc", "a/../../b", "/abs", "~/x", "a\\b", "x\ny"])
def test_relative_path_rejects_traversal(bad):
    with pytest.raises(ValidationError):
        v.validate_relative_path(bad)


def test_relative_path_accepts_normal():
    v.validate_relative_path("apps/web")
    v.validate_relative_path("docker/Dockerfile.prod")


@pytest.mark.parametrize("bad", ["npm ci\nrm -rf /", "echo\x00x", "a\rb"])
def test_command_rejects_multiline_injection(bad):
    with pytest.raises(ValidationError):
        v.validate_command(bad)


@pytest.mark.parametrize("bad", ["-main", "a..b", "feat//x", "x.lock", "/main", "has space", "a@{1}"])
def test_git_ref_rejects_malicious(bad):
    with pytest.raises(ValidationError):
        v.validate_git_ref(bad)


@pytest.mark.parametrize(
    "bad",
    [
        "http://github.com/a/b",
        "git@github.com:a/b.git",
        "https://user:pass@github.com/a/b",
        "https://github.com/onlyone",
        "https://github.com/a/b?x=1",
        "ext::sh -c touch% /tmp/pwned",
        "file:///etc/passwd",
    ],
)
def test_repository_url_rejects(bad):
    with pytest.raises(ValidationError):
        v.validate_repository_url(bad)


def test_repository_url_accepts():
    v.validate_repository_url("https://github.com/owner/repo.git")
    v.validate_repository_url("https://gitlab.example.com/group/sub/repo")


@pytest.mark.parametrize("bad", ["localhost", "*.example.com", "-a.example.com", "1.2.3.4", "exa mple.com"])
def test_hostname_rejects(bad):
    with pytest.raises(ValidationError):
        v.validate_hostname(bad)


# ------------------------------------------------------ headers and health
@pytest.mark.django_db
def test_security_headers(client):
    response = client.get("/accounts/login/")
    csp = response["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert response["X-Frame-Options"] == "DENY"
    assert response["X-Content-Type-Options"] == "nosniff"


@pytest.mark.django_db
def test_healthz(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": {"database": True, "cache": True}}
