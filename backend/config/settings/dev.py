"""Local development settings (Windows/macOS/Linux).

Works without PostgreSQL or Redis: falls back to SQLite, in-memory cache,
in-memory channel layer and eager Celery when REDIS_URL / DATABASE_URL are
not set. Set them in .env to develop against the real services.
"""

from .base import *  # noqa: F401,F403
from .base import ALLOWED_HOSTS, INSTALLED_APPS, env

DEBUG = True
ALLOWED_HOSTS = ALLOWED_HOSTS or ["localhost", "127.0.0.1", "[::1]"]

SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False

# Django admin is useful for inspecting data locally; it is never mounted in prod.
CODEON_ENABLE_DJANGO_ADMIN = env.bool("CODEON_ENABLE_DJANGO_ADMIN", default=True)
if CODEON_ENABLE_DJANGO_ADMIN:
    INSTALLED_APPS = [*INSTALLED_APPS, "django.contrib.admin"]
