"""Production settings. Requires PostgreSQL, Redis and HTTPS in front (Nginx)."""

from django.core.exceptions import ImproperlyConfigured

from .base import *  # noqa: F401,F403
from .base import ALLOWED_HOSTS, DATABASES, REDIS_URL, env

DEBUG = False
CODEON_ENABLE_DJANGO_ADMIN = False

if not ALLOWED_HOSTS:
    raise ImproperlyConfigured("DJANGO_ALLOWED_HOSTS must be set in production.")
if DATABASES["default"]["ENGINE"] != "django.db.backends.postgresql":
    raise ImproperlyConfigured("Production requires PostgreSQL (set DATABASE_URL).")
if not REDIS_URL:
    raise ImproperlyConfigured("Production requires Redis (set REDIS_URL).")

# Nginx terminates TLS and forwards the original scheme.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
CODEON_TRUSTED_PROXY_COUNT = env.int("CODEON_TRUSTED_PROXY_COUNT", default=1)
USE_X_FORWARDED_HOST = False

# HTTPS enforcement. Disable only for the brief window before a certificate
# exists (the installer sets CODEON_HTTPS_ENABLED=false until Certbot succeeds).
CODEON_HTTPS_ENABLED = env.bool("CODEON_HTTPS_ENABLED", default=True)
SECURE_SSL_REDIRECT = CODEON_HTTPS_ENABLED
SESSION_COOKIE_SECURE = CODEON_HTTPS_ENABLED
CSRF_COOKIE_SECURE = CODEON_HTTPS_ENABLED
# HSTS is opt-in and only after HTTPS has been verified working.
SECURE_HSTS_SECONDS = env.int("CODEON_HSTS_SECONDS", default=0) if CODEON_HTTPS_ENABLED else 0
SECURE_HSTS_INCLUDE_SUBDOMAINS = False
SECURE_HSTS_PRELOAD = False

STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
