"""Heartbeat payload construction."""

from __future__ import annotations

import time

from . import __version__
from .metrics.collector import MetricsCollector
from .runtime.detection import RuntimeDetector


def build_heartbeat(collector: MetricsCollector, detector: RuntimeDetector) -> dict:
    info = collector.system_info()
    capabilities = detector.detect()  # cached; refreshed every 10 minutes
    return {
        "timestamp": int(time.time()),
        "agent_version": __version__,
        **info,
        "runtimes": capabilities["runtimes"],
        "docker": capabilities["docker"],
        "podman": capabilities["podman"],
    }
