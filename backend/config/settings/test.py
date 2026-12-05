"""Settings for the automated test suite. Fully self-contained."""

import base64

from .base import *  # noqa: F401,F403

DEBUG = False
ALLOWED_HOSTS = ["testserver", "localhost"]
SECRET_KEY = "test-only-secret-key-not-for-production"  # noqa: S105

DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
CELERY_TASK_ALWAYS_EAGER = True
CELERY_BROKER_URL = "memory://"
CELERY_RESULT_BACKEND = "cache+memory://"

PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]  # speed only

CODEON_ENCRYPTION_KEYS = "test1:" + base64.b64encode(b"\x01" * 32).decode()
CODEON_ENCRYPTION_KEY_FILE = ""
CODEON_SIGNING_KEY = base64.b64encode(b"\x07" * 32).decode()
CODEON_SIGNING_KEY_FILE = ""
CODEON_ENABLE_DJANGO_ADMIN = False
