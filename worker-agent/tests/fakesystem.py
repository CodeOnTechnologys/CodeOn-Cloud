"""A fake Linux host for deployment tests.

The helper's file operations are real (under a temp ``fs_prefix``). System
commands (useradd, systemctl, nginx, git, docker, …) are answered by this
fake, which keeps enough state to behave like the real tools:

* ``systemctl start <unit>`` reads the unit file the helper wrote, extracts
  ``PORT`` and starts a REAL HTTP server on that port; ``stop`` shuts it
  down. Health checks therefore hit real sockets.
* ``docker run -p 127.0.0.1:<host>:<ctr>`` does the same for containers.
* Failure modes (build failure, unhealthy app, nginx rejecting config,
  slow builds) are switchable per test.

Every argv is recorded so tests can assert on exact commands (e.g. that a
token never appears in any process argument).
"""

from __future__ import annotations

import http.server
import json
import re
import socketserver
import threading
import time
from pathlib import Path

from codeon_agent.privileged.runner import CommandResult


class _App(http.server.BaseHTTPRequestHandler):
    healthy = True
    body = b"ok"

    def do_GET(self):  # noqa: N802
        status = 200 if self.server.healthy else 503  # type: ignore[attr-defined]
        self.send_response(status)
        self.end_headers()
        self.wfile.write(self.server.body)  # type: ignore[attr-defined]

    def log_message(self, *args):
        return


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class FakeSystem:
    TOOLS = {"git", "systemd-run", "systemctl", "useradd", "runuser", "nginx", "docker", "podman", "podman-compose",
             "newuidmap", "newgidmap", "loginctl"}

    def __init__(self, root: Path) -> None:
        self.root = root
        self.argv_log: list[list[str]] = []
        self.users: dict[str, int] = {}
        self.units_active: dict[str, bool] = {}
        self.servers: dict[str, _Server] = {}  # unit/container -> running HTTP server
        self.fail_build_on: str | None = None  # substring of command that fails
        self.unhealthy = False  # new instances answer 503
        self.nginx_ok = True
        self.build_lines = ["installing dependencies", "done"]
        self.build_delay = 0.0
        self.build_release_hook = None  # callable(release_dir: Path) for static outputs
        self.default_env = {"PATH": "/usr/bin"}
        self.missing_tools: set[str] = set()
        self.docker_images: set[str] = set()
        self.compose_config: dict | None = None
        self.rev = "a" * 40
        # Files materialised by `git checkout` (like a real repository would).
        self.repo_files = {
            "Dockerfile": "FROM python:3.12-slim",
            "requirements.txt": "flask",
            "compose.yaml": "services: {}",
        }

    # ---------------------------------------------------------------- utils
    def which(self, name: str) -> str | None:
        return f"/usr/bin/{name}" if name in self.TOOLS and name not in self.missing_tools else None

    def p(self, posix: str) -> Path:
        return Path(str(self.root) + posix)

    def _serve(self, key: str, port: int) -> None:
        self._stop(key)
        server = _Server(("127.0.0.1", port), _App)
        server.healthy = not self.unhealthy  # type: ignore[attr-defined]
        server.body = b"ok"  # type: ignore[attr-defined]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.servers[key] = server

    def _stop(self, key: str) -> None:
        server = self.servers.pop(key, None)
        if server is not None:
            server.shutdown()
            server.server_close()

    def shutdown(self) -> None:
        for key in list(self.servers):
            self._stop(key)

    # ---------------------------------------------------------------- run
    def run(self, argv, *, timeout=60, on_line=None, env=None, cwd=None, input_text=None, capture=False, max_output_bytes=0):
        self.argv_log.append(list(argv))
        out: list[str] = []
        rc = 0
        cmd = argv[0]
        if cmd == "id":
            user = argv[-1]
            if user in self.users:
                out = [str(self.users[user])]
            else:
                rc = 1
        elif cmd == "useradd":
            self.users[argv[-1]] = 1000 + len(self.users)
        elif cmd in ("chown", "usermod", "loginctl", "systemd-analyze"):
            pass
        elif cmd == "systemd-run":
            inner = argv[argv.index("--") + 1:]
            rc, out = self._sandboxed(argv, inner, timeout)
        elif cmd == "systemctl":
            rc, out = self._systemctl(argv[1:])
        elif cmd == "nginx":
            rc = 0 if self.nginx_ok else 1
            out = [] if self.nginx_ok else ["nginx: [emerg] invalid upstream"]
        elif cmd == "ln":
            target, link = argv[-2], argv[-1]
            self.p(link).write_text(target)
        elif cmd == "mv":
            src, dst = argv[-2], argv[-1]
            self.p(dst).unlink(missing_ok=True)
            self.p(src).rename(self.p(dst))
        elif cmd == "podman" and argv[1:] == ["--version"]:
            out = ["podman version 4.9.3"]
        elif cmd in ("docker", "runuser"):
            engine_argv = argv if cmd == "docker" else argv[argv.index("podman"):]
            rc, out = self._engine(engine_argv[1:])
        else:
            rc, out = 127, [f"{cmd}: command not found"]
        for line in out:
            if on_line:
                on_line(line)
        return CommandResult(returncode=rc, tail=out[-50:], output="\n".join(out) if capture else "")

    def _sandboxed(self, argv, inner, timeout):
        if inner[0] == "git":
            sub = [a for a in inner[1:] if not a.startswith("-c") and "=" not in a]
            verb = sub[0] if sub else ""
            if verb == "rev-parse":
                return 0, [self.rev]
            if verb == "checkout":
                wd = next(a.split("=", 1)[1] for a in argv if a.startswith("--working-directory="))
                for name, content in self.repo_files.items():
                    target = self.p(wd) / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content)
            return 0, [f"git {verb} ok"]
        if inner[:2] == ["/bin/sh", "-c"]:
            command = inner[2]
            if self.build_delay:
                deadline = time.monotonic() + self.build_delay
                while time.monotonic() < deadline:
                    time.sleep(0.05)
            if self.fail_build_on and self.fail_build_on in command:
                return 1, ["error: build step failed"]
            wd = next(a.split("=", 1)[1] for a in argv if a.startswith("--working-directory="))
            if self.build_release_hook:
                self.build_release_hook(self.p(wd))
            return 0, list(self.build_lines) + [f"ran: {command}"]
        return 0, []

    def _unit_port(self, unit: str) -> int:
        text = self.p(f"/etc/systemd/system/{unit}").read_text()
        return int(re.search(r"^Environment=PORT=(\d+)$", text, re.M).group(1))

    def _systemctl(self, args):
        if args[0] in ("daemon-reload", "reset-failed", "enable", "disable"):
            return 0, []
        if args[:2] == ["reload", "nginx"]:
            return (0, []) if self.nginx_ok else (1, ["reload failed"])
        action, unit = args[0], args[-1]
        if action == "is-active":
            return (0, ["active"]) if self.units_active.get(unit) else (3, ["inactive"])
        if action in ("start", "restart"):
            self._serve(unit, self._unit_port(unit))
            self.units_active[unit] = True
        elif action == "stop":
            self._stop(unit)
            self.units_active[unit] = False
        return 0, []

    def _engine(self, args):
        verb = args[0]
        if verb == "info":
            return 0, ["27.3.1"]
        if verb == "build":
            tag = args[args.index("-t") + 1]
            self.docker_images.add(tag)
            return 0, ["#1 building", f"naming to {tag}"]
        if verb == "rm":
            self._stop(args[-1])
            return 0, []
        if verb == "run":
            name = args[args.index("--name") + 1]
            mapping = args[args.index("-p") + 1]
            host_port = int(mapping.split(":")[1])
            self._serve(name, host_port)
            return 0, ["c0ffee"]
        if verb in ("stop", "start", "restart"):
            if verb == "stop":
                self._stop(args[-1])
            return 0, []
        if verb == "inspect":
            running = args[-1] in self.servers
            return (0, [json.dumps({"Status": "running" if running else "exited", "Running": running})])
        if verb == "images":
            return 0, sorted(self.docker_images)
        if verb == "rmi":
            self.docker_images.discard(args[-1])
            return 0, []
        if verb == "compose":
            return self._compose(args[1:])
        return 0, []

    def _compose(self, args):
        if "config" in args:
            return 0, [json.dumps(self.compose_config or {"services": {"web": {"image": "nginx"}}})]
        if "up" in args:
            out = Path(str(self.root) + args[args.index("-f") + 1])
            config = json.loads(out.read_text())
            for name, svc in config["services"].items():
                for port in svc.get("ports", []):
                    self._serve(f"compose:{args[args.index('-p') + 1]}:{name}", int(port["published"]))
            return 0, ["compose up ok"]
        if "stop" in args or "down" in args:
            project = args[args.index("-p") + 1]
            for key in [k for k in self.servers if k.startswith(f"compose:{project}:")]:
                self._stop(key)
            return 0, []
        return 0, []
