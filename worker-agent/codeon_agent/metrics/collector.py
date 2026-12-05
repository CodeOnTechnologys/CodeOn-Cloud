"""Assemble metric samples and static system information."""

from __future__ import annotations

import platform
import socket
import sys
import time
from pathlib import Path

import psutil

from . import cpu, disk, memory, network


def _linux_os_release() -> tuple[str, str]:
    """Parse /etc/os-release without executing anything."""
    path = Path("/etc/os-release")
    if not path.is_file():
        return "", ""
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" in line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values.get("NAME", ""), values.get("VERSION_ID", values.get("VERSION", ""))


def os_info() -> dict:
    system = platform.system()
    name, version = (system, platform.version())
    if system == "Linux":
        dist_name, dist_version = _linux_os_release()
        name, version = (dist_name or "Linux", dist_version)
    elif system == "Windows":
        name, version = f"Windows {platform.release()}", platform.version()
    elif system == "Darwin":
        name, version = "macOS", platform.mac_ver()[0]
    return {
        "os_name": name[:80],
        "os_version": version[:80],
        "kernel_version": platform.release()[:120],
        "architecture": platform.machine()[:40],
        "python_version": platform.python_version(),
    }


class MetricsCollector:
    def __init__(self, disk_path: str) -> None:
        self.disk_path = disk_path
        self._net = network.NetworkRateTracker()
        cpu.prime()
        self._net.collect()  # establish the first counter baseline

    def collect(self) -> dict:
        boot = psutil.boot_time()
        sample = {"timestamp": int(time.time())}
        sample.update(cpu.collect())
        sample.update(memory.collect())
        sample.update(disk.collect(self.disk_path))
        sample.update(self._net.collect())
        sample["uptime_seconds"] = max(0, int(time.time() - boot))
        try:
            sample["process_count"] = len(psutil.pids())
        except (OSError, psutil.Error):
            pass
        return sample

    def system_info(self) -> dict:
        boot = int(psutil.boot_time())
        info = os_info()
        info.update(
            hostname=socket.gethostname()[:253],
            cpu_count=psutil.cpu_count(logical=True) or 1,
            memory_total_bytes=int(psutil.virtual_memory().total),
            disk_total_bytes=int(psutil.disk_usage(self.disk_path).total),
            boot_time=boot,
            uptime_seconds=max(0, int(time.time()) - boot),
            network_interfaces=network.interfaces(),
        )
        return info


def platform_summary() -> str:
    return f"{platform.system()} {platform.release()} / Python {sys.version.split()[0]}"
