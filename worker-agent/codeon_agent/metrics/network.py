"""Network counters and throughput rates computed from counter deltas."""

from __future__ import annotations

import time
from collections.abc import Callable

import psutil


class NetworkRateTracker:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._last: tuple[float, int, int] | None = None

    def collect(self) -> dict:
        counters = psutil.net_io_counters()
        if counters is None:  # no interfaces
            return {}
        now = self._clock()
        sent, recv = int(counters.bytes_sent), int(counters.bytes_recv)
        rates = {"net_sent_bytes_per_sec": 0.0, "net_recv_bytes_per_sec": 0.0}
        if self._last is not None:
            elapsed = now - self._last[0]
            d_sent, d_recv = sent - self._last[1], recv - self._last[2]
            # Counters reset on reboot / interface reset / 32-bit wrap: skip that interval.
            if elapsed > 0 and d_sent >= 0 and d_recv >= 0:
                rates = {
                    "net_sent_bytes_per_sec": round(d_sent / elapsed, 1),
                    "net_recv_bytes_per_sec": round(d_recv / elapsed, 1),
                }
        self._last = (now, sent, recv)
        return {"net_bytes_sent_total": sent, "net_bytes_recv_total": recv, **rates}


def interfaces(limit: int = 32) -> list[dict]:
    """Interface names, addresses and link state (best effort, all platforms)."""
    result: list[dict] = []
    try:
        addrs = psutil.net_if_addrs()
        stats = psutil.net_if_stats()
    except (OSError, PermissionError):
        return result
    for name in sorted(addrs)[:limit]:
        addresses = [
            a.address.split("%")[0][:80]
            for a in addrs[name]
            if a.family.name in ("AF_INET", "AF_INET6") and a.address
        ][:16]
        st = stats.get(name)
        result.append(
            {
                "name": name[:80],
                "addresses": addresses,
                "is_up": bool(st.isup) if st else False,
                "speed_mbps": int(st.speed) if st and st.speed and st.speed > 0 else None,
            }
        )
    return result
