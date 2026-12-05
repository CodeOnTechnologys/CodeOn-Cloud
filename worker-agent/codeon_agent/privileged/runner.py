"""Command execution for privileged operations.

* argv lists only, never ``shell=True``. Where an admin-configured build or
  start command must run, it is passed as ONE argument to ``/bin/sh -c``
  inside a sandboxed, unprivileged ``systemd-run`` unit (see ops.py).
* Hard timeout: the whole process group is killed.
* Bounded output: lines are truncated and only ``max_output_bytes`` are
  forwarded; the rest is drained and counted, never buffered in memory.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

LineCallback = Callable[[str], None]
MAX_LINE = 4000
CAPTURE_LIMIT = 1024 * 1024


@dataclass
class CommandResult:
    returncode: int
    tail: list[str] = field(default_factory=list)  # last lines, for error messages
    timed_out: bool = False
    truncated: bool = False
    output: str = ""  # only populated when capture=True (bounded)

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


class CommandRunner:
    def __init__(self, default_env: dict[str, str] | None = None) -> None:
        self.default_env = default_env or {
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }

    def run(
        self,
        argv: list[str],
        *,
        timeout: float = 60,
        on_line: LineCallback | None = None,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        input_text: str | None = None,
        capture: bool = False,
        max_output_bytes: int = 5 * 1024 * 1024,
    ) -> CommandResult:
        if not argv or not all(isinstance(a, str) for a in argv):
            raise ValueError("argv must be a non-empty list of strings")
        popen_kwargs: dict = {}
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True  # own process group, killable as a whole
        proc = subprocess.Popen(  # noqa: S603 - argv list, never a shell
            argv,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env if env is not None else dict(self.default_env),
            cwd=cwd,
            text=True,
            encoding="utf-8",
            errors="replace",
            **popen_kwargs,
        )
        timed_out = threading.Event()

        def _kill() -> None:
            timed_out.set()
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except OSError:
                pass

        timer = threading.Timer(timeout, _kill)
        timer.daemon = True
        timer.start()
        tail: deque[str] = deque(maxlen=50)
        captured: list[str] = []
        captured_bytes = 0
        sent = 0
        truncated = False
        try:
            if input_text is not None and proc.stdin:
                proc.stdin.write(input_text)
                proc.stdin.close()
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")[:MAX_LINE]
                tail.append(line)
                if capture and captured_bytes < CAPTURE_LIMIT:
                    captured.append(line)
                    captured_bytes += len(line) + 1
                if sent + len(line) > max_output_bytes:
                    truncated = True
                    continue
                sent += len(line) + 1
                if on_line is not None:
                    on_line(line)
            proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                _kill()
                proc.wait()
        return CommandResult(
            returncode=-9 if timed_out.is_set() else proc.returncode,
            tail=list(tail),
            timed_out=timed_out.is_set(),
            truncated=truncated,
            output="\n".join(captured),
        )
