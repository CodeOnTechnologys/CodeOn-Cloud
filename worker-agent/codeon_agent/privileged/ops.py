"""Privileged operations executed by the CodeOn helper (root).

This is the ONLY code that runs as root on a managed server. It exposes a
fixed set of typed operations (``HelperOps.dispatch``); each derives every
path, user, unit and container name from a validated app slug, release id
and slot (``naming.py``). It never runs a shell with root privileges:
project-defined commands run as the per-app user inside a sandboxed,
resource-limited transient systemd unit (``systemd-run``).

``HelperConfig.fs_prefix`` maps the POSIX paths used in commands and
generated files onto a different physical directory. It exists for tests
only (default ``""`` = the real root filesystem).
"""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .naming import (
    SLOTS,
    AppPaths,
    InvalidName,
    app_user,
    check_relative,
    check_release,
    check_slot,
    check_slug,
    compose_project,
    container_name,
    image_name,
    unit_name,
)
from .runner import CommandRunner
from .templates import TemplateError, docker_env_file, nginx_upstream, render_unit, systemd_env_file

LineCallback = Callable[[str], None]
ENGINES = ("docker", "podman")
FORBIDDEN_COMPOSE_KEYS = {"privileged", "cap_add", "devices", "pid", "ipc", "userns_mode", "cgroup_parent", "sysctls"}
GIT_TIMEOUT = 600


class HelperOpError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


@dataclass
class HelperConfig:
    apps_root: str = "/opt/codeon/apps"
    tmp_root: str = "/opt/codeon/tmp"
    systemd_dir: str = "/etc/systemd/system"
    nginx_upstream_dir: str = "/etc/nginx/codeon/upstreams"
    agent_user: str = "codeon-agent"
    fs_prefix: str = ""  # tests only


def _noop(_: str) -> None:
    return None


def _rmtree(path: Path) -> None:
    """Remove a tree even if it contains read-only files (e.g. the 0400
    credential file). Secrets must never survive because of a permission bit."""
    if not path.exists():
        return

    def _retry(func, target, _exc):
        os.chmod(target, 0o700)
        func(target)

    shutil.rmtree(path, onexc=_retry)


class HelperOps:
    def __init__(
        self,
        config: HelperConfig | None = None,
        runner: CommandRunner | None = None,
        which: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self.config = config or HelperConfig()
        self.runner = runner or CommandRunner()
        self.which = which

    # ------------------------------------------------------------ plumbing
    def fs(self, posix_path: PurePosixPath | str) -> Path:
        return Path(self.config.fs_prefix + str(posix_path))

    def paths(self, app: str) -> AppPaths:
        return AppPaths(PurePosixPath(self.config.apps_root) / check_slug(app))

    def _run(self, argv: list[str], *, timeout: float = 60, on_line: LineCallback | None = None, **kw):
        return self.runner.run(argv, timeout=timeout, on_line=on_line, **kw)

    def _must(self, argv: list[str], code: str, message: str, **kw):
        result = self._run(argv, **kw)
        if not result.ok:
            detail = " | ".join(result.tail[-5:])
            raise HelperOpError(code, f"{message}: {'timed out' if result.timed_out else detail or f'exit {result.returncode}'}")
        return result

    def _write(self, path: PurePosixPath, content: str, mode: int, owner: str | None = None) -> None:
        """Atomic write (temp + rename) with explicit mode and optional chown."""
        target = self.fs(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.tmp")
        tmp.write_text(content, encoding="utf-8")
        os.chmod(tmp, mode)
        os.replace(tmp, target)
        if owner:
            self._must(["chown", owner, str(path)], "chown_failed", f"cannot set owner of {path}")

    def _which(self, binary: str) -> bool:
        return self.which(binary) is not None

    def _uid(self, user: str) -> int:
        result = self._must(["id", "-u", user], "no_user", f"user {user} does not exist", capture=True)
        try:
            return int(result.output.strip().splitlines()[-1])
        except (ValueError, IndexError) as exc:
            raise HelperOpError("no_user", f"cannot resolve uid of {user}") from exc

    # ------------------------------------------------------------ dispatch
    def dispatch(self, op: str, args: dict[str, Any], on_line: LineCallback | None = None) -> dict[str, Any]:
        handler = OPERATIONS.get(op)
        if handler is None:
            raise HelperOpError("unknown_op", f"operation {op!r} is not allowed")
        try:
            return handler(self, on_line=on_line or _noop, **args)
        except TypeError as exc:
            raise HelperOpError("bad_arguments", f"{op}: {exc}") from exc
        except (InvalidName, TemplateError) as exc:
            raise HelperOpError("invalid_input", str(exc)) from exc

    # -------------------------------------------------------- capabilities
    def capabilities(self, on_line: LineCallback) -> dict[str, Any]:
        caps: dict[str, Any] = {name: self._which(name) for name in ("git", "systemd-run", "systemctl", "nginx", "runuser", "useradd")}
        # Docker counts only if the daemon actually answers.
        caps["docker"], caps["docker_version"] = False, ""
        if self._which("docker"):
            info = self._run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=15, capture=True)
            if info.ok and info.output.strip():
                caps["docker"], caps["docker_version"] = True, info.output.strip().splitlines()[-1][:40]
        caps["docker_compose"] = caps["docker"] and self._run(["docker", "compose", "version"], timeout=15).ok
        # Rootless Podman additionally needs the uid-mapping helpers and lingering.
        caps["podman"] = all(self._which(b) for b in ("podman", "newuidmap", "newgidmap", "loginctl", "runuser"))
        caps["podman_version"] = ""
        if caps["podman"]:
            version = self._run(["podman", "--version"], timeout=15, capture=True)
            caps["podman_version"] = version.output.strip().rsplit(" ", 1)[-1][:40] if version.ok else ""
        caps["podman_compose"] = caps["podman"] and self._which("podman-compose")
        return caps

    # ------------------------------------------------------------- app setup
    def app_setup(self, app: str, engine: str | None = None, on_line: LineCallback = _noop) -> dict[str, Any]:
        """Create the app user and directory layout (idempotent)."""
        user = app_user(app)
        p = self.paths(app)
        if not self._run(["id", "-u", user], timeout=10).ok:
            self._must(
                ["useradd", "--system", "--no-create-home", "--home-dir", str(p.home),
                 "--shell", "/usr/sbin/nologin", "--comment", f"CodeOn app {app}", user],
                "useradd_failed", f"cannot create user {user}",
            )
            on_line(f"Created application user {user}")
        for directory, owner, mode in (
            (p.root, "root:root", 0o755),
            (p.releases, f"root:{user}", 0o750),
            (p.config, f"root:{user}", 0o750),
            (p.shared, f"{user}:{user}", 0o750),
            (p.shared / "logs", f"{user}:{user}", 0o750),
            (p.shared / "storage", f"{user}:{user}", 0o750),
            (p.shared / "uploads", f"{user}:{user}", 0o750),
            (p.home, f"{user}:{user}", 0o700),
        ):
            self.fs(directory).mkdir(parents=True, exist_ok=True)
            os.chmod(self.fs(directory), mode)
            self._must(["chown", owner, str(directory)], "chown_failed", f"cannot set owner of {directory}")
        if engine == "podman":
            self._prepare_rootless(user)
        return {"user": user, "root": str(p.root)}

    def _prepare_rootless(self, user: str) -> None:
        """Rootless Podman needs subordinate ids and a lingering user session."""
        subuid = self.fs("/etc/subuid")
        existing = subuid.read_text(encoding="utf-8") if subuid.exists() else ""
        if not any(line.split(":")[0] == user for line in existing.splitlines()):
            ends = [int(f[1]) + int(f[2]) for f in (line.split(":") for line in existing.splitlines()) if len(f) == 3 and f[1].isdigit() and f[2].isdigit()]
            start = max([200000, *ends])
            self._must(["usermod", "--add-subuids", f"{start}-{start + 65535}", "--add-subgids", f"{start}-{start + 65535}", user],
                       "subuid_failed", "cannot allocate subordinate ids")
        self._must(["loginctl", "enable-linger", user], "linger_failed", "cannot enable lingering for the app user")

    def release_prepare(self, app: str, release: str, on_line: LineCallback = _noop) -> dict[str, Any]:
        p = self.paths(app)
        target = self.fs(p.release(release))
        if target.exists():
            raise HelperOpError("release_exists", f"release {release} already exists")
        target.mkdir(parents=True)
        os.chmod(target, 0o750)
        self._must(["chown", f"{app_user(app)}:{app_user(app)}", str(p.release(release))], "chown_failed", "cannot own release dir")
        return {"path": str(p.release(release))}

    # ------------------------------------------------------------ sandboxing
    def _sandbox_argv(
        self, app: str, release: str, *, workdir: str, timeout: int, memory_mb: int | None, cpu: float | None,
        env_file: PurePosixPath | None, extra_env: dict[str, str] | None = None, unit_suffix: str = "build",
    ) -> list[str]:
        user = app_user(app)
        p = self.paths(app)
        release_dir = p.release(release)
        argv = [
            "systemd-run", "--quiet", "--wait", "--pipe", "--collect",
            f"--unit=codeon-{unit_suffix}-{app}-{release[-6:]}-{int(time.time()) % 100000}",
            f"--uid={user}", f"--gid={user}",
            f"--working-directory={workdir}",
            f"--property=RuntimeMaxSec={int(timeout)}",
            "--property=NoNewPrivileges=yes", "--property=ProtectSystem=strict", "--property=ProtectHome=yes",
            "--property=PrivateTmp=yes", "--property=PrivateDevices=yes", "--property=ProtectKernelTunables=yes",
            "--property=ProtectKernelModules=yes", "--property=ProtectControlGroups=yes",
            "--property=RestrictSUIDSGID=yes", "--property=CapabilityBoundingSet=", "--property=TasksMax=1024",
            f"--property=ReadWritePaths={release_dir} {p.shared}",
            f"--property=MemoryMax={int(memory_mb) if memory_mb else 2048}M",
            f"--property=CPUQuota={int((cpu or 2) * 100)}%",
            f"--setenv=HOME={p.home}", "--setenv=CI=1", f"--setenv=CODEON_APP={app}", f"--setenv=CODEON_RELEASE={release}",
        ]
        if env_file is not None and self.fs(env_file).exists():
            argv.append(f"--property=EnvironmentFile={env_file}")
        for key, value in (extra_env or {}).items():
            argv.append(f"--setenv={key}={value}")
        return argv

    def git_checkout(
        self, app: str, release: str, url: str, ref: str, commit: str | None = None, token: str | None = None,
        on_line: LineCallback = _noop,
    ) -> dict[str, Any]:
        """Fetch exactly one commit into the release dir, as the app user.

        Hardening: https only, no credential in the URL, credential helpers
        and hooks disabled, only the https protocol allowed (no file://,
        ext::, ssh), no submodules, terminal prompts disabled. A token is
        handed to git through GIT_ASKPASS reading a 0400 file owned by the
        app user, deleted afterwards. It never appears in argv or logs.
        """
        if not url.startswith("https://") or "@" in url.split("/")[2] or any(c in url for c in " \n\r\t"):
            raise HelperOpError("invalid_url", "repository URL must be https:// without credentials")
        if ref.startswith("-") or not all(c.isalnum() or c in "._/-" for c in ref):
            raise HelperOpError("invalid_ref", "invalid branch or ref")
        if commit is not None and not (7 <= len(commit) <= 40 and all(c in "0123456789abcdefABCDEF" for c in commit)):
            raise HelperOpError("invalid_commit", "invalid commit")
        user = app_user(app)
        p = self.paths(app)
        rel_dir = p.release(release)
        secret_dir = PurePosixPath(self.config.tmp_root) / f"git-{app}-{release}"
        extra_env = {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "https"}
        try:
            if token:
                if any(c in token for c in "\r\n\x00"):
                    raise HelperOpError("invalid_token", "credential contains control characters")
                self.fs(secret_dir).mkdir(parents=True, exist_ok=True)
                os.chmod(self.fs(secret_dir), 0o700)
                self._write(secret_dir / "token", token, 0o400)
                self._write(secret_dir / "askpass.sh", '#!/bin/sh\ncat "$(dirname "$0")/token"\n', 0o500)
                self._must(["chown", "-R", f"{user}:{user}", str(secret_dir)], "chown_failed", "cannot prepare credentials")
                extra_env["GIT_ASKPASS"] = str(secret_dir / "askpass.sh")
            git = ["git", "-c", "credential.helper=", "-c", "core.hooksPath=/dev/null", "-c", "protocol.allow=never",
                   "-c", "protocol.https.allow=always", "-c", "submodule.recurse=false", "-c", "advice.detachedHead=false"]
            target = commit or ref
            steps = [
                git + ["init", "--quiet", "."],
                git + ["remote", "add", "origin", url],
                git + ["fetch", "--depth=1", "--no-tags", "--no-recurse-submodules", "origin", target],
                git + ["checkout", "--quiet", "--detach", "FETCH_HEAD"],
            ]
            for step in steps:
                argv = self._sandbox_argv(app, release, workdir=str(rel_dir), timeout=GIT_TIMEOUT, memory_mb=1024, cpu=1,
                                          env_file=None, extra_env=extra_env, unit_suffix="git") + ["--", *step]
                self._must(argv, "git_failed", f"git {step[len(git)]} failed", timeout=GIT_TIMEOUT + 30, on_line=on_line)
            head = self._must(
                self._sandbox_argv(app, release, workdir=str(rel_dir), timeout=60, memory_mb=256, cpu=1, env_file=None,
                                   extra_env=extra_env, unit_suffix="git") + ["--", *git, "rev-parse", "HEAD"],
                "git_failed", "cannot read HEAD", capture=True,
            )
            sha = head.output.strip().splitlines()[-1].strip() if head.output.strip() else ""
            if len(sha) != 40:
                raise HelperOpError("git_failed", "could not determine the checked-out commit")
            if commit and not sha.lower().startswith(commit.lower()):
                raise HelperOpError("commit_mismatch", f"checked out {sha} but {commit} was requested")
            # The checkout must not carry git metadata into the running app.
            _rmtree(self.fs(rel_dir / ".git"))
            return {"commit_sha": sha.lower()}
        finally:
            _rmtree(self.fs(secret_dir))

    def run_build(
        self, app: str, release: str, command: str, workdir: str = "", timeout: int = 1800,
        memory_mb: int | None = None, cpu: float | None = None, on_line: LineCallback = _noop,
    ) -> dict[str, Any]:
        """Run an admin-configured build/install command as the app user, sandboxed."""
        if not command or any(c in command for c in "\r\n\x00"):
            raise HelperOpError("invalid_command", "command must be a non-empty single line")
        p = self.paths(app)
        cwd = p.release(release) / check_relative(workdir) if workdir else p.release(release)
        if not self.fs(cwd).is_dir():
            raise HelperOpError("missing_workdir", f"working directory {workdir or '.'} does not exist in the repository")
        argv = self._sandbox_argv(app, release, workdir=str(cwd), timeout=timeout, memory_mb=memory_mb, cpu=cpu,
                                  env_file=p.env_file(release)) + ["--", "/bin/sh", "-c", command]
        result = self._run(argv, timeout=timeout + 30, on_line=on_line)
        if not result.ok:
            reason = "timed out" if result.timed_out else f"exited with status {result.returncode}"
            raise HelperOpError("build_failed", f"command {reason}")
        return {"truncated": result.truncated}

    # ---------------------------------------------------- release metadata
    def write_release_config(self, app: str, release: str, env: dict[str, str], manifest: dict[str, Any],
                             on_line: LineCallback = _noop) -> dict[str, Any]:
        p = self.paths(app)
        group = f"root:{app_user(app)}"
        self._write(p.env_file(release), systemd_env_file(env), 0o640, group)
        try:
            docker_env = docker_env_file(env)
        except TemplateError:
            docker_env = None  # multi-line values: only usable by native deployments
        if docker_env is not None:
            self._write(p.env_file(release, "docker"), docker_env, 0o640, group)
        self._write(p.manifest(release), json.dumps(_clean_manifest(manifest), indent=2), 0o640, group)
        return {"docker_env": docker_env is not None}

    def read_manifest(self, app: str, release: str, on_line: LineCallback = _noop) -> dict[str, Any]:
        path = self.fs(self.paths(app).manifest(release))
        if not path.exists():
            raise HelperOpError("release_missing", f"release {release} has no manifest on this server")
        return _clean_manifest(json.loads(path.read_text(encoding="utf-8")))

    # -------------------------------------------------------------- systemd
    def install_service(self, app: str, slot: str, release: str, port: int, on_line: LineCallback = _noop) -> dict[str, Any]:
        manifest = self.read_manifest(app, release)
        if manifest.get("static"):
            raise HelperOpError("static_release", "static releases have no service")
        p = self.paths(app)
        workdir = p.release(release) / manifest.get("root_directory", "") if manifest.get("root_directory") else p.release(release)
        if not self.fs(workdir).is_dir():
            raise HelperOpError("release_missing", f"release {release} is not on disk")
        unit = render_unit(
            app=app, slot=slot, release=release, port=port, start_command=manifest["start_command"],
            workdir=str(workdir), release_dir=str(p.release(release)), shared_dir=str(p.shared), home_dir=str(p.home),
            env_file=str(p.env_file(release)), memory_mb=manifest.get("memory_limit_mb"), cpu=manifest.get("cpu_limit"),
        )
        final = PurePosixPath(self.config.systemd_dir) / unit_name(app, slot)
        candidate = PurePosixPath(self.config.tmp_root) / f"verify-{unit_name(app, slot)}"
        self._write(candidate, unit, 0o644)
        try:
            verify = self._run(["systemd-analyze", "verify", str(candidate)], timeout=30)
            if not verify.ok:
                raise HelperOpError("unit_invalid", "generated unit failed verification: " + " | ".join(verify.tail[-3:]))
        finally:
            self.fs(candidate).unlink(missing_ok=True)
        self._write(final, unit, 0o644, "root:root")
        self._must(["systemctl", "daemon-reload"], "systemd_failed", "daemon-reload failed")
        return {"unit": unit_name(app, slot)}

    def service(self, app: str, slot: str, action: str, on_line: LineCallback = _noop) -> dict[str, Any]:
        if action not in ("start", "stop", "restart", "enable", "disable", "status"):
            raise HelperOpError("invalid_action", f"action {action!r} not allowed")
        unit = unit_name(app, slot)
        if action == "status":
            result = self._run(["systemctl", "is-active", unit], timeout=15, capture=True)
            state = result.output.strip().splitlines()[-1] if result.output.strip() else "unknown"
            return {"unit": unit, "state": state, "running": state == "active"}
        if action in ("start", "restart"):
            self._run(["systemctl", "reset-failed", unit], timeout=15)  # clear a previous failure state; harmless if none
        self._must(["systemctl", action, unit], "systemd_failed", f"systemctl {action} {unit} failed", timeout=60)
        return {"unit": unit, "action": action}

    def remove_service(self, app: str, slot: str, on_line: LineCallback = _noop) -> dict[str, Any]:
        unit = unit_name(app, slot)
        self._run(["systemctl", "disable", "--now", unit], timeout=60)
        self.fs(PurePosixPath(self.config.systemd_dir) / unit).unlink(missing_ok=True)
        self._must(["systemctl", "daemon-reload"], "systemd_failed", "daemon-reload failed")
        return {"unit": unit, "removed": True}

    # -------------------------------------------------------------- traffic
    def switch_upstream(self, app: str, port: int, on_line: LineCallback = _noop) -> dict[str, Any]:
        """Point the app's Nginx upstream at ``port``; restore on any failure."""
        if not self._which("nginx"):
            return {"switched": False, "reason": "nginx is not installed; routing is deferred to domain setup"}
        path = PurePosixPath(self.config.nginx_upstream_dir) / f"{check_slug(app)}.conf"
        target = self.fs(path)
        previous = target.read_text(encoding="utf-8") if target.exists() else None
        self._write(path, nginx_upstream(app, port), 0o644, "root:root")
        test = self._run(["nginx", "-t"], timeout=30)
        reload_ok = test.ok and self._run(["systemctl", "reload", "nginx"], timeout=30).ok
        if not reload_ok:
            if previous is None:
                target.unlink(missing_ok=True)
            else:
                self._write(path, previous, 0o644, "root:root")
            self._run(["systemctl", "reload", "nginx"], timeout=30)
            raise HelperOpError("switch_failed", "nginx rejected the new upstream; previous routing restored: " + " | ".join(test.tail[-3:]))
        return {"switched": True, "port": int(port)}

    def set_current(self, app: str, release: str, on_line: LineCallback = _noop) -> dict[str, Any]:
        """Atomically repoint ``current`` (symlink created beside it, then renamed over it)."""
        p = self.paths(app)
        if not self.fs(p.release(release)).is_dir():
            raise HelperOpError("release_missing", f"release {release} is not on disk")
        tmp = p.root / ".current.tmp"
        self._must(["ln", "-sfn", f"releases/{release}", str(tmp)], "symlink_failed", "cannot create symlink")
        self._must(["mv", "-Tf", str(tmp), str(p.current)], "symlink_failed", "cannot switch current")
        return {"current": release}

    def static_check(self, app: str, release: str, output_dir: str = "", on_line: LineCallback = _noop) -> dict[str, Any]:
        """A static release is healthy when its output directory has an index.html."""
        p = self.paths(app)
        directory = p.release(release) / check_relative(output_dir) if output_dir else p.release(release)
        index = self.fs(directory / "index.html")
        if not index.is_file():
            raise HelperOpError("static_missing", f"{output_dir or '.'}/index.html not found after the build")
        return {"path": str(directory), "index_bytes": index.stat().st_size}

    # --------------------------------------------------------------- state
    def app_state(self, app: str, on_line: LineCallback = _noop) -> dict[str, Any]:
        p = self.paths(app)
        releases_dir = self.fs(p.releases)
        releases = sorted(d.name for d in releases_dir.iterdir() if d.is_dir() and _is_release(d.name)) if releases_dir.exists() else []
        current = None
        link = self.fs(p.current)
        try:
            current = os.readlink(link).rsplit("/", 1)[-1] if link.is_symlink() else _read_fake_link(link)
        except OSError:
            current = None
        units = {}
        for slot in SLOTS:
            unit_file = self.fs(PurePosixPath(self.config.systemd_dir) / unit_name(app, slot))
            if unit_file.exists():
                for line in unit_file.read_text(encoding="utf-8").splitlines():
                    if line.startswith("Environment=CODEON_RELEASE="):
                        units[slot] = line.split("=", 2)[2]
        return {"releases": releases, "current": current, "slot_releases": units}

    def remove_release(self, app: str, release: str, protect: list[str] | None = None, on_line: LineCallback = _noop) -> dict[str, Any]:
        """Delete one release directory and its config, never a protected,
        current or slot-referenced release, and never ``shared/``."""
        check_release(release)
        state = self.app_state(app)
        protected = set(protect or []) | {state["current"]} | set(state["slot_releases"].values())
        if release in protected:
            raise HelperOpError("release_protected", f"release {release} is in use or protected")
        p = self.paths(app)
        target = self.fs(p.release(release))
        if target.exists():
            _rmtree(target)
        for f in (p.env_file(release), p.env_file(release, "docker"), p.manifest(release),
                  p.config / f"{release}.compose.json"):
            self.fs(f).unlink(missing_ok=True)
        return {"removed": release}

    def cleanup_tmp(self, max_age_seconds: int = 86400, on_line: LineCallback = _noop) -> dict[str, Any]:
        root = self.fs(self.config.tmp_root)
        removed = 0
        if root.exists():
            cutoff = time.time() - max_age_seconds
            for entry in root.iterdir():
                if entry.stat().st_mtime < cutoff:
                    _rmtree(entry) if entry.is_dir() else entry.unlink(missing_ok=True)
                    removed += 1
        return {"removed": removed}

    # ------------------------------------------------------------ containers
    def _engine(self, engine: str, app: str) -> list[str]:
        if engine == "docker":
            return ["docker"]
        if engine == "podman":
            user = app_user(app)
            uid = self._uid(user)
            return ["runuser", "-u", user, "--", "env", f"XDG_RUNTIME_DIR=/run/user/{uid}", "podman"]
        raise HelperOpError("invalid_engine", f"engine {engine!r} not supported")

    def container_build(self, app: str, release: str, engine: str, dockerfile: str, context: str = "",
                        timeout: int = 1800, on_line: LineCallback = _noop) -> dict[str, Any]:
        p = self.paths(app)
        ctx = p.release(release) / check_relative(context) if context else p.release(release)
        dockerfile_path = p.release(release) / check_relative(dockerfile)
        if not self.fs(dockerfile_path).is_file():
            raise HelperOpError("missing_dockerfile", f"{dockerfile} not found in the repository")
        image = f"{image_name(app)}:{release}"
        argv = self._engine(engine, app) + [
            "build", "--pull", "--label", f"codeon.app={app}", "--label", f"codeon.release={release}",
            "-t", image, "-f", str(dockerfile_path), str(ctx),
        ]
        env = dict(self.runner.default_env, DOCKER_BUILDKIT="1") if engine == "docker" else None
        result = self._run(argv, timeout=timeout, on_line=on_line, env=env)
        if not result.ok:
            raise HelperOpError("build_failed", f"image build {'timed out' if result.timed_out else 'failed'}")
        return {"image": image}

    def container_run(self, app: str, release: str, engine: str, slot: str, host_port: int, container_port: int,
                      memory_mb: int | None = None, cpu: float | None = None, on_line: LineCallback = _noop) -> dict[str, Any]:
        p = self.paths(app)
        name = container_name(app, slot)
        base = self._engine(engine, app)
        self._run(base + ["rm", "-f", name], timeout=60)  # the inactive slot only (never the serving one)
        env_file = p.env_file(release, "docker")
        if not self.fs(env_file).exists():
            raise HelperOpError("env_unsupported", "environment has multi-line values, which containers cannot receive")
        argv = base + [
            "run", "-d", "--name", name,
            "--label", f"codeon.app={app}", "--label", f"codeon.release={release}", "--label", f"codeon.slot={slot}",
            "-p", f"127.0.0.1:{int(host_port)}:{int(container_port)}",
            "--env-file", str(env_file), "-e", f"PORT={int(container_port)}", "-e", "CODEON_DATA_DIR=/data",
            "-v", f"{p.shared / 'storage'}:/data",
            "--restart", "unless-stopped", "--security-opt", "no-new-privileges", "--pids-limit", "512",
        ]
        if memory_mb:
            argv += ["--memory", f"{int(memory_mb)}m"]
        if cpu:
            argv += ["--cpus", str(float(cpu))]
        argv.append(f"{image_name(app)}:{release}")
        self._must(argv, "run_failed", "container failed to start", timeout=120, on_line=on_line)
        return {"container": name, "image": f"{image_name(app)}:{release}"}

    def container_action(self, app: str, engine: str, slot: str, action: str, on_line: LineCallback = _noop) -> dict[str, Any]:
        if action not in ("start", "stop", "restart", "status"):
            raise HelperOpError("invalid_action", f"action {action!r} not allowed")
        name = container_name(app, slot)
        base = self._engine(engine, app)
        if action != "status":
            self._must(base + [action, name], "container_failed", f"{action} {name} failed", timeout=90)
        inspect = self._run(base + ["inspect", "--format", "{{json .State}}", name], timeout=30, capture=True)
        state: dict[str, Any] = {}
        if inspect.ok:
            try:
                state = json.loads(inspect.output.strip().splitlines()[-1])
            except (ValueError, IndexError):
                state = {}
        health = (state.get("Health") or {}).get("Status") if isinstance(state.get("Health"), dict) else None
        return {"container": name, "state": state.get("Status", "missing"), "running": bool(state.get("Running")), "health": health}

    def compose_validate(self, app: str, release: str, engine: str, compose_file: str, service: str, on_line: LineCallback = _noop) -> dict[str, Any]:
        """Normalize with ``compose config`` and enforce CodeOn's safety rules."""
        p = self.paths(app)
        rel = p.release(release)
        file = rel / check_relative(compose_file)
        if not self.fs(file).is_file():
            raise HelperOpError("missing_compose", f"{compose_file} not found in the repository")
        cmd = (["docker", "compose"] if engine == "docker" else self._engine(engine, app)[:-1] + ["podman-compose"])
        result = self._must(cmd + ["-f", str(file), "--project-directory", str(rel), "config", "--format", "json"],
                            "compose_invalid", "compose file is invalid", capture=True, timeout=60)
        try:
            config = json.loads(result.output)
        except ValueError as exc:
            raise HelperOpError("compose_invalid", "compose config did not produce JSON") from exc
        validate_compose(config, service=service, allowed_roots=[str(rel), str(p.shared)])
        return {"services": sorted(config.get("services", {}))}

    def compose_up(self, app: str, release: str, engine: str, slot: str, compose_file: str, service: str,
                   host_port: int, container_port: int, timeout: int = 1800, on_line: LineCallback = _noop) -> dict[str, Any]:
        p = self.paths(app)
        rel = p.release(release)
        cmd = ["docker", "compose"] if engine == "docker" else self._engine(engine, app)[:-1] + ["podman-compose"]
        result = self._must(cmd + ["-f", str(rel / check_relative(compose_file)), "--project-directory", str(rel), "config", "--format", "json"],
                            "compose_invalid", "compose file is invalid", capture=True, timeout=60)
        config = json.loads(result.output)
        validate_compose(config, service=service, allowed_roots=[str(rel), str(p.shared)])
        rewritten = rewrite_compose(config, app=app, release=release, slot=slot, service=service,
                                    host_port=host_port, container_port=container_port, env_file=str(p.env_file(release, "docker")))
        out = p.config / f"{release}.compose.json"
        self._write(out, json.dumps(rewritten, indent=2), 0o640, f"root:{app_user(app)}")
        project = compose_project(app, slot)
        self._run(cmd + ["-p", project, "-f", str(out), "down", "--remove-orphans"], timeout=120)  # inactive slot only; keeps volumes
        self._must(cmd + ["-p", project, "-f", str(out), "up", "-d", "--build", "--remove-orphans"],
                   "compose_failed", "compose up failed", timeout=timeout, on_line=on_line)
        return {"project": project}

    def compose_action(self, app: str, release: str, engine: str, slot: str, action: str, on_line: LineCallback = _noop) -> dict[str, Any]:
        if action not in ("start", "stop", "restart", "down"):
            raise HelperOpError("invalid_action", f"action {action!r} not allowed")
        p = self.paths(app)
        out = p.config / f"{check_release(release)}.compose.json"
        cmd = ["docker", "compose"] if engine == "docker" else self._engine(engine, app)[:-1] + ["podman-compose"]
        args = ["down"] if action == "down" else [action]  # never `down -v`: volumes hold user data
        self._must(cmd + ["-p", compose_project(app, slot), "-f", str(out), *args], "compose_failed", f"compose {action} failed", timeout=120)
        return {"project": compose_project(app, slot), "action": action}

    def image_remove(self, app: str, engine: str, keep_releases: list[str], on_line: LineCallback = _noop) -> dict[str, Any]:
        """Remove this app's images except ``keep_releases``; only images labelled codeon.app=<app>."""
        base = self._engine(engine, app)
        listing = self._run(base + ["images", "--filter", f"label=codeon.app={app}", "--format", "{{.Repository}}:{{.Tag}}"],
                            timeout=60, capture=True)
        keep = {f"{image_name(app)}:{check_release(r)}" for r in keep_releases}
        removed = []
        for ref in (line.strip() for line in listing.output.splitlines()):
            if not ref.startswith(f"{image_name(app)}:") or ref in keep:
                continue
            tag = ref.split(":", 1)[1]
            if not _is_release(tag):
                continue
            if self._run(base + ["rmi", ref], timeout=120).ok:
                removed.append(tag)
        return {"removed_release_ids": removed}


def _is_release(name: str) -> bool:
    try:
        check_release(name)
        return True
    except InvalidName:
        return False


def _read_fake_link(path: Path) -> str | None:
    """Test support: fake runners represent symlinks as files containing the target."""
    if path.is_file():
        return path.read_text(encoding="utf-8").strip().rsplit("/", 1)[-1]
    return None


_MANIFEST_KEYS = {"start_command", "root_directory", "static", "static_output_directory", "memory_limit_mb",
                  "cpu_limit", "app_port", "method", "commit_sha", "compose_file_path", "compose_service", "framework"}


def _clean_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    clean = {k: v for k, v in manifest.items() if k in _MANIFEST_KEYS}
    if clean.get("root_directory"):
        clean["root_directory"] = check_relative(clean["root_directory"])
    if clean.get("static_output_directory"):
        clean["static_output_directory"] = check_relative(clean["static_output_directory"])
    if any(c in str(clean.get("start_command", "")) for c in "\r\n\x00"):
        raise HelperOpError("invalid_manifest", "start command must be a single line")
    return clean


# --------------------------------------------------------- compose policy
def validate_compose(config: dict[str, Any], *, service: str, allowed_roots: list[str]) -> None:
    services = config.get("services")
    if not isinstance(services, dict) or not services:
        raise HelperOpError("compose_invalid", "compose file defines no services")
    if service not in services:
        raise HelperOpError("compose_invalid", f"service {service!r} not found in compose file")
    for name, svc in services.items():
        if not isinstance(svc, dict):
            raise HelperOpError("compose_invalid", f"service {name} is malformed")
        bad = FORBIDDEN_COMPOSE_KEYS & set(svc)
        if bad:
            raise HelperOpError("compose_forbidden", f"service {name} uses forbidden option(s): {', '.join(sorted(bad))}")
        if svc.get("network_mode") in ("host",) or str(svc.get("network_mode", "")).startswith(("container:", "service:")):
            raise HelperOpError("compose_forbidden", f"service {name}: network_mode {svc.get('network_mode')} is not allowed")
        for opt in svc.get("security_opt") or []:
            if "unconfined" in str(opt) or "disable" in str(opt):
                raise HelperOpError("compose_forbidden", f"service {name}: security_opt {opt} is not allowed")
        if svc.get("ports"):
            raise HelperOpError("compose_forbidden", f"service {name} publishes ports; CodeOn publishes {service} itself")
        for vol in svc.get("volumes") or []:
            if not isinstance(vol, dict):
                continue
            if vol.get("type") == "bind":
                source = str(vol.get("source", ""))
                if "docker.sock" in source or "podman.sock" in source:
                    raise HelperOpError("compose_forbidden", f"service {name} mounts a container engine socket")
                if not any(source == root or source.startswith(root.rstrip("/") + "/") for root in allowed_roots):
                    raise HelperOpError("compose_forbidden", f"service {name} bind-mounts {source} outside the app directory")


def rewrite_compose(config: dict[str, Any], *, app: str, release: str, slot: str, service: str, host_port: int,
                    container_port: int, env_file: str) -> dict[str, Any]:
    """Publish only the web service on 127.0.0.1, pin named volumes to stable
    per-app names (so both slots share data), and label everything."""
    config = json.loads(json.dumps(config))
    config.pop("name", None)
    for name, svc in config["services"].items():
        labels = svc.get("labels") or {}
        if isinstance(labels, list):
            labels = dict(item.split("=", 1) if "=" in item else (item, "") for item in labels)
        labels.update({"codeon.app": app, "codeon.release": release, "codeon.slot": slot})
        svc["labels"] = labels
        env_files = svc.get("env_file") or []
        if isinstance(env_files, (str, dict)):
            env_files = [env_files]
        svc["env_file"] = [*env_files, {"path": env_file, "required": True}] if env_files else [{"path": env_file, "required": True}]
        svc.setdefault("restart", "unless-stopped")
        sec = list(svc.get("security_opt") or [])
        if "no-new-privileges:true" not in sec:
            sec.append("no-new-privileges:true")
        svc["security_opt"] = sec
    config["services"][service]["ports"] = [
        {"target": int(container_port), "published": str(int(host_port)), "host_ip": "127.0.0.1", "protocol": "tcp"}
    ]
    for vol_name, vol in (config.get("volumes") or {}).items():
        vol = vol or {}
        if not vol.get("external"):
            vol["name"] = f"codeon-{app}-{vol_name}"
        config["volumes"][vol_name] = vol
    return config


OPERATIONS: dict[str, Callable[..., dict[str, Any]]] = {
    "capabilities": HelperOps.capabilities,
    "app_setup": HelperOps.app_setup,
    "release_prepare": HelperOps.release_prepare,
    "git_checkout": HelperOps.git_checkout,
    "run_build": HelperOps.run_build,
    "write_release_config": HelperOps.write_release_config,
    "read_manifest": HelperOps.read_manifest,
    "install_service": HelperOps.install_service,
    "service": HelperOps.service,
    "remove_service": HelperOps.remove_service,
    "switch_upstream": HelperOps.switch_upstream,
    "set_current": HelperOps.set_current,
    "static_check": HelperOps.static_check,
    "app_state": HelperOps.app_state,
    "remove_release": HelperOps.remove_release,
    "cleanup_tmp": HelperOps.cleanup_tmp,
    "container_build": HelperOps.container_build,
    "container_run": HelperOps.container_run,
    "container_action": HelperOps.container_action,
    "compose_validate": HelperOps.compose_validate,
    "compose_up": HelperOps.compose_up,
    "compose_action": HelperOps.compose_action,
    "image_remove": HelperOps.image_remove,
}
