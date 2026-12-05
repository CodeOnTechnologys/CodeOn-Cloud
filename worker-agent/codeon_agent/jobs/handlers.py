"""Handlers for the Phase 2 diagnostic job types.

Every handler is read-only with respect to the host: it inspects state and
returns a JSON-serializable dict. Deployment handlers (native/docker/podman
adapters) plug into the same registry in Phase 3.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .. import __version__
from ..metrics.collector import MetricsCollector
from ..runtime.detection import RuntimeDetector
from .models import EmptyPayload, HealthCheckPayload

Handler = Callable[[Any], dict[str, Any]]


@dataclass
class HandlerContext:
    collector: MetricsCollector
    detector: RuntimeDetector
    state_dir: Path
    started_at: float
    status_provider: Callable[[], dict[str, Any]]


def build_handlers(ctx: HandlerContext) -> dict[str, Handler]:
    def collect_metrics(_: EmptyPayload) -> dict[str, Any]:
        return {"sample": ctx.collector.collect()}

    def runtime_detection(_: EmptyPayload) -> dict[str, Any]:
        return ctx.detector.detect(force=True)

    def report_agent_status(_: EmptyPayload) -> dict[str, Any]:
        return {
            "agent_version": __version__,
            "agent_uptime_seconds": int(time.time() - ctx.started_at),
            "pid": os.getpid(),
            **ctx.status_provider(),
        }

    def health_check(payload: HealthCheckPayload) -> dict[str, Any]:
        if payload.url:
            return _http_check(payload)
        return _self_check(ctx)

    return {
        "collect_metrics": collect_metrics,
        "runtime_detection": runtime_detection,
        "report_agent_status": report_agent_status,
        "health_check": health_check,
    }


def _http_check(payload: HealthCheckPayload) -> dict[str, Any]:
    started = time.monotonic()
    try:
        with httpx.Client(timeout=payload.timeout_seconds, follow_redirects=False) as client:
            response = client.get(payload.url)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"HTTP check failed: {type(exc).__name__}") from exc
    elapsed_ms = round((time.monotonic() - started) * 1000, 1)
    healthy = response.status_code == payload.expected_status
    result = {"url": payload.url, "http_status": response.status_code, "response_time_ms": elapsed_ms, "healthy": healthy}
    if not healthy:
        raise RuntimeError(f"Expected HTTP {payload.expected_status}, got {response.status_code}")
    return result


def _self_check(ctx: HandlerContext) -> dict[str, Any]:
    checks: dict[str, Any] = {}
    # State directory writable (needed for key rotation and job bookkeeping).
    try:
        with tempfile.NamedTemporaryFile(dir=ctx.state_dir, prefix=".probe-", delete=True):
            pass
        checks["state_dir_writable"] = True
    except OSError:
        checks["state_dir_writable"] = False
    usage = shutil.disk_usage(ctx.collector.disk_path)
    free_percent = round(usage.free / usage.total * 100, 1) if usage.total else 0.0
    checks["disk_free_percent"] = free_percent
    checks["disk_ok"] = free_percent >= 5.0
    healthy = checks["state_dir_writable"] and checks["disk_ok"]
    checks["healthy"] = healthy
    if not healthy:
        raise RuntimeError(f"Self-check failed: {checks}")
    return checks
