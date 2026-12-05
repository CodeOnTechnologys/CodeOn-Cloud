"""Runtime capability detection.

Runs a fixed allowlist of ``<binary> --version``-style probes with:
* argument vectors (never a shell),
* binaries resolved via ``shutil.which`` (absent → skipped, no exception),
* a short timeout and a minimal environment.
Nothing here accepts input from the Control Plane.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field

_VERSION_RE = re.compile(r"(\d+\.\d+(?:\.\d+)?)")

# runtime name -> (binary, args)
PROBES: dict[str, tuple[str, list[str]]] = {
    "python3": ("python3", ["--version"]),
    "node": ("node", ["--version"]),
    "npm": ("npm", ["--version"]),
    "pm2": ("pm2", ["--version"]),
    "php": ("php", ["--version"]),
    "composer": ("composer", ["--version", "--no-ansi"]),
    "git": ("git", ["--version"]),
    "nginx": ("nginx", ["-v"]),
    "certbot": ("certbot", ["--version"]),
    "systemd": ("systemctl", ["--version"]),
}
DOCKER_PROBE = ("docker", ["version", "--format", "{{.Server.Version}}"])
PODMAN_PROBE = ("podman", ["version", "--format", "{{.Client.Version}}"])
PODMAN_ROOTLESS_PROBE = ("podman", ["info", "--format", "{{.Host.Security.Rootless}}"])

Runner = Callable[[list[str], float], tuple[int, str]]


def _default_runner(argv: list[str], timeout: float) -> tuple[int, str]:
    env = {"PATH": os.environ.get("PATH", ""), "LANG": "C", "LC_ALL": "C"}
    if os.name == "nt":
        env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", "")
    try:
        proc = subprocess.run(  # noqa: S603 - fixed allowlisted argv, no shell
            argv, capture_output=True, text=True, timeout=timeout, env=env, check=False, stdin=subprocess.DEVNULL
        )
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def parse_version(text: str) -> str:
    match = _VERSION_RE.search(text or "")
    return match.group(1) if match else ""


@dataclass
class RuntimeDetector:
    which: Callable[[str], str | None] = shutil.which
    runner: Runner = _default_runner
    timeout: float = 5.0
    cache_seconds: float = 600.0
    helper: object | None = None  # privileged helper: sees engines the sandboxed agent cannot
    _cache: dict | None = field(default=None, init=False)
    _cached_at: float = field(default=0.0, init=False)

    def _probe(self, binary: str, args: list[str]) -> tuple[bool, str]:
        path = self.which(binary)
        if not path:
            return False, ""
        code, output = self.runner([path, *args], self.timeout)
        return code == 0, output.strip()

    def detect(self, force: bool = False) -> dict:
        if not force and self._cache is not None and time.monotonic() - self._cached_at < self.cache_seconds:
            return self._cache
        runtimes: dict[str, str] = {}
        for name, (binary, args) in PROBES.items():
            ok, output = self._probe(binary, args)
            version = parse_version(output)
            if ok and version:
                runtimes[name] = version

        docker_ok, docker_out = self._probe(*DOCKER_PROBE)
        docker = {"available": bool(docker_ok and parse_version(docker_out)), "version": parse_version(docker_out) if docker_ok else ""}

        podman_ok, podman_out = self._probe(*PODMAN_PROBE)
        podman = {"available": bool(podman_ok and parse_version(podman_out)), "version": parse_version(podman_out) if podman_ok else ""}
        if podman["available"]:
            ok, out = self._probe(*PODMAN_ROOTLESS_PROBE)
            podman["rootless"] = (out.strip().lower() == "true") if ok else None

        if self.helper is not None and getattr(self.helper, "available", lambda: False)():
            try:
                caps = self.helper.call("capabilities", {})
                docker = {"available": bool(caps.get("docker")), "version": str(caps.get("docker_version", ""))[:40]}
                podman = {"available": bool(caps.get("podman")), "version": str(caps.get("podman_version", ""))[:40],
                          "rootless": True if caps.get("podman") else None}
                for tool in ("nginx", "git"):
                    if caps.get(tool) and tool not in runtimes:
                        runtimes[tool] = "present"
            except Exception:  # noqa: BLE001 - fall back to the agent's own view
                pass
        self._cache = {"runtimes": runtimes, "docker": docker, "podman": podman}
        self._cached_at = time.monotonic()
        return self._cache
