"""Create a local .env with freshly generated secrets (never committed)."""

import base64
import os
import secrets
from pathlib import Path

ENV = Path(__file__).resolve().parent.parent / ".env"

if ENV.exists():
    raise SystemExit(f"{ENV} already exists; refusing to overwrite.")

ENV.write_text(
    "DJANGO_SETTINGS_MODULE=config.settings.dev\n"
    f"DJANGO_SECRET_KEY={secrets.token_urlsafe(50)}\n"
    f"CODEON_ENCRYPTION_KEYS=k1:{base64.b64encode(os.urandom(32)).decode()}\n"
    f"CODEON_SIGNING_KEY={base64.b64encode(os.urandom(32)).decode()}\n"
    "# Uncomment to develop against real services:\n"
    "# DATABASE_URL=postgres://codeon:password@127.0.0.1:5432/codeon\n"
    "# REDIS_URL=redis://127.0.0.1:6379/0\n",
    encoding="utf-8",
)
print(f"Wrote {ENV}")
