"""Health checks for newly started application instances.

SSRF protection: checks never take a host from configuration. The target is
always ``127.0.0.1``, and the port is the one the *agent* assigned to the
slot. Only the path, expected status and expected content are configurable
(validated by the payload schema). Redirects are not followed, the response
body read is capped, and every attempt has a strict timeout.
"""

from __future__ import annotations

import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from .models import HealthSpec

MAX_BODY = 1024 * 1024
LOOPBACK = "127.0.0.1"


@dataclass
class HealthResult:
    passed: bool
    type: str
    attempts: int = 0
    http_status: int | None = None
    response_time_ms: float | None = None
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed, "type": self.type, "attempts": self.attempts, "http_status": self.http_status,
            "response_time_ms": self.response_time_ms, "detail": self.detail[:300],
        }


def _http_once(port: int, spec: HealthSpec) -> tuple[bool, int | None, float, str]:
    url = httpx.URL(scheme="http", host=LOOPBACK, port=int(port), path=spec.path.split("?")[0])
    started = time.monotonic()
    try:
        with httpx.Client(timeout=spec.timeout_seconds, follow_redirects=False, trust_env=False) as client:
            with client.stream("GET", url, headers={"User-Agent": "codeon-healthcheck"}) as response:
                body = b""
                for chunk in response.iter_bytes():
                    body += chunk
                    if len(body) >= MAX_BODY:
                        break
                elapsed = round((time.monotonic() - started) * 1000, 1)
                if response.status_code != spec.expected_status:
                    return False, response.status_code, elapsed, f"HTTP {response.status_code} (expected {spec.expected_status})"
                if spec.expected_content and spec.expected_content not in body.decode("utf-8", "replace"):
                    return False, response.status_code, elapsed, "expected content not found in response"
                return True, response.status_code, elapsed, "ok"
    except httpx.HTTPError as exc:
        return False, None, round((time.monotonic() - started) * 1000, 1), type(exc).__name__


def _tcp_once(port: int, spec: HealthSpec) -> tuple[bool, float, str]:
    started = time.monotonic()
    try:
        with socket.create_connection((LOOPBACK, int(port)), timeout=spec.timeout_seconds):
            return True, round((time.monotonic() - started) * 1000, 1), "ok"
    except OSError as exc:
        return False, round((time.monotonic() - started) * 1000, 1), type(exc).__name__


def run_health_check(
    spec: HealthSpec,
    *,
    port: int | None,
    process_running: Callable[[], bool] | None = None,
    log: Callable[[str], None] = lambda _m: None,
    sleep: Callable[[float], None] = time.sleep,
    should_abort: Callable[[], bool] = lambda: False,
) -> HealthResult:
    """Retry until the check passes or retries run out. When the process is
    known it must still be running at the end: an app that answers once and
    then crashes does not pass."""
    result = HealthResult(passed=False, type=spec.type)
    for attempt in range(1, spec.retries + 1):
        if should_abort():
            result.detail = "aborted"
            return result
        result.attempts = attempt
        if spec.type == "process":
            ok = bool(process_running and process_running())
            detail = "process running" if ok else "process not running"
        elif port is None:
            ok, detail = False, "no port assigned"
        elif spec.type == "tcp":
            ok, result.response_time_ms, detail = _tcp_once(port, spec)
        else:
            ok, result.http_status, result.response_time_ms, detail = _http_once(port, spec)
        result.detail = detail
        log(f"Health check {attempt}/{spec.retries}: {'passed' if ok else 'not yet'} ({detail})")
        if ok:
            if process_running is not None and spec.type != "process" and not process_running():
                result.detail = "endpoint answered but the process is not running"
                log(result.detail)
                return result
            result.passed = True
            return result
        if attempt < spec.retries:
            sleep(spec.interval_seconds)
    return result
