"""Base settings shared by every environment.

Environment-specific modules (dev, prod, test) import from here and override.
All deployment-specific values come from environment variables (or a .env
file at the repository root) — never hardcode credentials here.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import environ

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent  # .../backend
REPO_DIR = BACKEND_DIR.parent

env = environ.Env()
# A .env file is optional; real environment variables always win.
_env_file = env.str("CODEON_ENV_FILE", default=str(REPO_DIR / ".env"))
if Path(_env_file).is_file():
    environ.Env.read_env(_env_file, overwrite=False)

# --------------------------------------------------------------------------- #
# Core
# --------------------------------------------------------------------------- #
SECRET_KEY = env.str("DJANGO_SECRET_KEY")
DEBUG = False
ALLOWED_HOSTS: list[str] = env.list("DJANGO_ALLOWED_HOSTS", default=[])
CSRF_TRUSTED_ORIGINS: list[str] = env.list("DJANGO_CSRF_TRUSTED_ORIGINS", default=[])

CODEON_VERSION = "0.1.0"

INSTALLED_APPS = [
    "daphne",  # must precede staticfiles so `runserver` serves ASGI
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "rest_framework",
    "channels",
    # Local apps
    "apps.core",
    "apps.accounts",
    "apps.audit",
    "apps.servers",
    "apps.agents",
    "apps.git_integrations",
    "apps.projects",
    "apps.environment",
    "apps.deployments",
    "apps.domains",
    "apps.monitoring",
    "apps.notifications",
    "apps.backups",
    "apps.dashboard",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "apps.core.middleware.SecurityHeadersMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.accounts.middleware.SessionTrackingMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BACKEND_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.core.context_processors.codeon",
            ],
        },
    },
]

# --------------------------------------------------------------------------- #
# Database — PostgreSQL in production. DATABASE_URL e.g.
#   postgres://codeon:password@127.0.0.1:5432/codeon
# --------------------------------------------------------------------------- #
DATABASES = {
    "default": env.db("DATABASE_URL", default=f"sqlite:///{BACKEND_DIR / 'db.sqlite3'}"),
}
DATABASES["default"]["ATOMIC_REQUESTS"] = False
DATABASES["default"].setdefault("CONN_MAX_AGE", env.int("DATABASE_CONN_MAX_AGE", default=60))
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --------------------------------------------------------------------------- #
# Redis: cache, Celery broker, Channels layer
# --------------------------------------------------------------------------- #
REDIS_URL = env.str("REDIS_URL", default="")

if REDIS_URL:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL,
            "KEY_PREFIX": "codeon",
        }
    }
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            "CONFIG": {"hosts": [REDIS_URL], "prefix": "codeon:ws"},
        }
    }
else:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
    CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}

# --------------------------------------------------------------------------- #
# Celery
# --------------------------------------------------------------------------- #
CELERY_BROKER_URL = env.str("CELERY_BROKER_URL", default=REDIS_URL or "memory://")
CELERY_RESULT_BACKEND = env.str("CELERY_RESULT_BACKEND", default=REDIS_URL or "cache+memory://")
CELERY_TASK_ALWAYS_EAGER = not bool(REDIS_URL)
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_ACKS_LATE = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_TASK_TIME_LIMIT = 60 * 30
CELERY_TASK_SOFT_TIME_LIMIT = 60 * 25
CELERY_TIMEZONE = "UTC"
CELERY_BEAT_SCHEDULE = {
    "purge-audit-events": {
        "task": "apps.audit.tasks.purge_old_audit_events",
        "schedule": timedelta(hours=24),
    },
    "purge-stale-session-records": {
        "task": "apps.accounts.tasks.purge_stale_sessions",
        "schedule": timedelta(hours=6),
    },
    "mark-silent-servers-offline": {
        "task": "apps.servers.tasks.mark_silent_servers_offline",
        "schedule": timedelta(seconds=30),
    },
    "reap-stale-agent-jobs": {
        "task": "apps.agents.tasks.reap_stale_jobs",
        "schedule": timedelta(seconds=60),
    },
    "rollup-and-prune-metrics": {
        "task": "apps.monitoring.tasks.rollup_and_prune_metrics",
        "schedule": timedelta(minutes=15),
    },
    "purge-agent-logs": {
        "task": "apps.agents.tasks.purge_old_agent_logs",
        "schedule": timedelta(hours=6),
    },
    "fail-orphaned-deployments": {
        "task": "apps.deployments.tasks.fail_orphaned_deployments",
        "schedule": timedelta(seconds=60),
    },
    "purge-deployment-logs": {
        "task": "apps.deployments.tasks.purge_old_deployment_logs",
        "schedule": timedelta(hours=24),
    },
}

# --------------------------------------------------------------------------- #
# Authentication & sessions
# --------------------------------------------------------------------------- #
AUTH_USER_MODEL = "accounts.User"
LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "dashboard:index"
LOGOUT_REDIRECT_URL = "accounts:login"

PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.ScryptPasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 12}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

SESSION_ENGINE = "django.contrib.sessions.backends.db"
SESSION_COOKIE_NAME = "codeon_session"
SESSION_COOKIE_AGE = env.int("CODEON_SESSION_AGE_SECONDS", default=60 * 60 * 8)
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_SAVE_EVERY_REQUEST = False
CSRF_COOKIE_NAME = "codeon_csrftoken"
CSRF_COOKIE_HTTPONLY = False  # HTMX reads the token from the meta tag, not the cookie
CSRF_COOKIE_SAMESITE = "Lax"

# Login throttling (see apps.accounts.services.throttle)
CODEON_LOGIN_MAX_ATTEMPTS = env.int("CODEON_LOGIN_MAX_ATTEMPTS", default=5)
CODEON_LOGIN_LOCKOUT_SECONDS = env.int("CODEON_LOGIN_LOCKOUT_SECONDS", default=15 * 60)
# Number of trusted reverse proxies in front of Django (Nginx = 1). Used to
# derive the client IP from X-Forwarded-For safely.
CODEON_TRUSTED_PROXY_COUNT = env.int("CODEON_TRUSTED_PROXY_COUNT", default=0)

# --------------------------------------------------------------------------- #
# Security headers
# --------------------------------------------------------------------------- #
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"
CODEON_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "style-src-attr 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self' ws: wss:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

# Request size limits
DATA_UPLOAD_MAX_MEMORY_SIZE = env.int("CODEON_MAX_REQUEST_BYTES", default=5 * 1024 * 1024)
DATA_UPLOAD_MAX_NUMBER_FIELDS = 2000

# --------------------------------------------------------------------------- #
# Secrets encryption (AES-256-GCM keyring). See apps.core.crypto.
#   CODEON_ENCRYPTION_KEYS="k2:<base64-32-bytes>,k1:<base64-32-bytes>"
# or CODEON_ENCRYPTION_KEY_FILE=/etc/codeon/encryption.keys (same format, one per line)
# The first key is the primary (used for encryption); others decrypt only.
# --------------------------------------------------------------------------- #
CODEON_ENCRYPTION_KEYS = env.str("CODEON_ENCRYPTION_KEYS", default="")
CODEON_ENCRYPTION_KEY_FILE = env.str("CODEON_ENCRYPTION_KEY_FILE", default="")

# --------------------------------------------------------------------------- #
# Platform behaviour
# --------------------------------------------------------------------------- #
# A server is "online" only if its agent sent a verified heartbeat within this window.
CODEON_HEARTBEAT_OFFLINE_AFTER_SECONDS = env.int("CODEON_HEARTBEAT_OFFLINE_AFTER_SECONDS", default=90)
CODEON_ENROLLMENT_TOKEN_TTL_SECONDS = env.int("CODEON_ENROLLMENT_TOKEN_TTL_SECONDS", default=15 * 60)
CODEON_AUDIT_RETENTION_DAYS = env.int("CODEON_AUDIT_RETENTION_DAYS", default=365)
CODEON_DEFAULT_DEPLOY_TIMEOUT_SECONDS = env.int("CODEON_DEFAULT_DEPLOY_TIMEOUT_SECONDS", default=1800)
# Public base URL agents use to reach this Control Plane (shown in enrollment
# instructions). Falls back to the URL of the current request.
CODEON_PUBLIC_URL = env.str("CODEON_PUBLIC_URL", default="")

# --------------------------------------------------------------------------- #
# Worker Agent protocol (see docs/AGENT_PROTOCOL.md)
# --------------------------------------------------------------------------- #
# Ed25519 key the Control Plane uses to sign jobs sent to agents. Either a
# base64 32-byte seed in CODEON_SIGNING_KEY or a file containing it.
# Generate: python manage.py codeon_generate_signing_key
CODEON_SIGNING_KEY = env.str("CODEON_SIGNING_KEY", default="")
CODEON_SIGNING_KEY_FILE = env.str("CODEON_SIGNING_KEY_FILE", default="")
CODEON_AGENT_MAX_CLOCK_SKEW_SECONDS = env.int("CODEON_AGENT_MAX_CLOCK_SKEW_SECONDS", default=60)
CODEON_AGENT_MAX_BODY_BYTES = env.int("CODEON_AGENT_MAX_BODY_BYTES", default=512 * 1024)
CODEON_AGENT_RATE_LIMIT_PER_MINUTE = env.int("CODEON_AGENT_RATE_LIMIT_PER_MINUTE", default=240)
CODEON_ENROLL_RATE_LIMIT_PER_10_MIN = env.int("CODEON_ENROLL_RATE_LIMIT_PER_10_MIN", default=10)
CODEON_AGENT_KEY_ROTATION_GRACE_SECONDS = env.int("CODEON_AGENT_KEY_ROTATION_GRACE_SECONDS", default=300)
CODEON_AGENT_HEARTBEAT_INTERVAL_SECONDS = env.int("CODEON_AGENT_HEARTBEAT_INTERVAL_SECONDS", default=30)
CODEON_AGENT_METRICS_INTERVAL_SECONDS = env.int("CODEON_AGENT_METRICS_INTERVAL_SECONDS", default=30)
CODEON_AGENT_JOB_POLL_INTERVAL_SECONDS = env.int("CODEON_AGENT_JOB_POLL_INTERVAL_SECONDS", default=10)
CODEON_AGENT_LOG_RETENTION_DAYS = env.int("CODEON_AGENT_LOG_RETENTION_DAYS", default=14)
CODEON_METRICS_RAW_RETENTION_HOURS = env.int("CODEON_METRICS_RAW_RETENTION_HOURS", default=48)
CODEON_METRICS_HOURLY_RETENTION_DAYS = env.int("CODEON_METRICS_HOURLY_RETENTION_DAYS", default=90)

# --------------------------------------------------------------------------- #
# Deployments (see docs/DEPLOYMENT_ENGINE.md)
# --------------------------------------------------------------------------- #
# A queued deployment job must be claimed by the agent within this window.
CODEON_DEPLOY_CLAIM_TIMEOUT_SECONDS = env.int("CODEON_DEPLOY_CLAIM_TIMEOUT_SECONDS", default=15 * 60)
CODEON_DEPLOY_LOG_MAX_BYTES = env.int("CODEON_DEPLOY_LOG_MAX_BYTES", default=5 * 1024 * 1024)
CODEON_DEPLOY_LOG_RETENTION_DAYS = env.int("CODEON_DEPLOY_LOG_RETENTION_DAYS", default=90)

# --------------------------------------------------------------------------- #
# REST framework
# --------------------------------------------------------------------------- #
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework.authentication.SessionAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.LimitOffsetPagination",
    "PAGE_SIZE": 50,
    "UNAUTHENTICATED_USER": None,
}

# --------------------------------------------------------------------------- #
# i18n / static
# --------------------------------------------------------------------------- #
LANGUAGE_CODE = "en-us"
TIME_ZONE = env.str("CODEON_TIME_ZONE", default="UTC")
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = Path(env.str("CODEON_STATIC_ROOT", default=str(BACKEND_DIR / "staticfiles")))
STATICFILES_DIRS = [BACKEND_DIR / "static"]

# --------------------------------------------------------------------------- #
# Logging — structured key=value lines; secrets are redacted by a filter.
# --------------------------------------------------------------------------- #
LOG_LEVEL = env.str("CODEON_LOG_LEVEL", default="INFO")
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"redact": {"()": "apps.core.logging.RedactSecretsFilter"}},
    "formatters": {
        "structured": {
            "format": "ts=%(asctime)s level=%(levelname)s logger=%(name)s msg=%(message)s",
        }
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "structured",
            "filters": ["redact"],
        }
    },
    "root": {"handlers": ["console"], "level": LOG_LEVEL},
    "loggers": {
        "django.db.backends": {"level": "WARNING"},
        "daphne": {"level": "WARNING"},
    },
}
