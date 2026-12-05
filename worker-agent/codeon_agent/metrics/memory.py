from __future__ import annotations

import psutil


def collect() -> dict:
    vm = psutil.virtual_memory()
    return {
        "memory_total_bytes": int(vm.total),
        "memory_used_bytes": int(vm.total - vm.available),  # consistent across OSes
        "memory_available_bytes": int(vm.available),
        "memory_percent": round(min(max(vm.percent, 0.0), 100.0), 2),
    }
