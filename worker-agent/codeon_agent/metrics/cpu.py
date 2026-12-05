"""CPU metrics. ``psutil.cpu_percent(None)`` is non-blocking: it reports usage
since the previous call, so the collector primes it once at start-up."""

from __future__ import annotations

import psutil


def prime() -> None:
    psutil.cpu_percent(interval=None)


def collect() -> dict:
    data: dict = {
        "cpu_percent": round(min(max(psutil.cpu_percent(interval=None), 0.0), 100.0), 2),
        "cpu_count": psutil.cpu_count(logical=True) or 1,
    }
    try:  # Native on POSIX; emulated (starts at 0) on Windows.
        load_1, load_5, load_15 = psutil.getloadavg()
        data.update(load_1=round(load_1, 2), load_5=round(load_5, 2), load_15=round(load_15, 2))
    except (AttributeError, OSError):
        pass
    return data
