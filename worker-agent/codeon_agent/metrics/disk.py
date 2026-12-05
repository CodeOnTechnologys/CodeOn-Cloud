from __future__ import annotations

import psutil


def collect(path: str) -> dict:
    du = psutil.disk_usage(path)
    return {
        "disk_total_bytes": int(du.total),
        "disk_used_bytes": int(du.used),
        "disk_free_bytes": int(du.free),
        "disk_percent": round(min(max(du.percent, 0.0), 100.0), 2),
    }
