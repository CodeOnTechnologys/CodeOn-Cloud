"""Operational endpoints."""

from __future__ import annotations

import logging

from django.core.cache import cache
from django.db import connection
from django.http import HttpRequest, JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

logger = logging.getLogger(__name__)


@never_cache
@require_GET
def healthz(request: HttpRequest) -> JsonResponse:
    """Liveness/readiness probe used by the installer and monitoring.

    Reports only pass/fail per dependency — no versions or internals.
    """
    checks: dict[str, bool] = {}
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        checks["database"] = True
    except Exception:  # noqa: BLE001
        logger.exception("healthz database check failed")
        checks["database"] = False
    try:
        cache.set("codeon:healthz", "1", 10)
        checks["cache"] = cache.get("codeon:healthz") == "1"
    except Exception:  # noqa: BLE001
        logger.exception("healthz cache check failed")
        checks["cache"] = False
    ok = all(checks.values())
    return JsonResponse({"status": "ok" if ok else "degraded", "checks": checks}, status=200 if ok else 503)
