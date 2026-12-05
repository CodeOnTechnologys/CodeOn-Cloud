"""Rendering of systemd units, environment files and Nginx upstreams.

Every value is validated or escaped here. Project configuration can only
influence *values* in fixed templates; it can never add directives (a
newline, ``%`` specifier or ``$`` expansion in a command cannot escape its
argument).
"""

from __future__ import annotations

import re

from .naming import app_user, check_release, check_slot, check_slug

ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
SAFE_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")


class TemplateError(ValueError):
    pass


def _safe_path(path: str) -> str:
    if not SAFE_PATH_RE.match(path) or "/../" in f"{path}/":
        raise TemplateError(f"unsafe path: {path!r}")
    return path


def systemd_quote(command: str) -> str:
    """Quote ``command`` as ONE argument for ExecStart.

    systemd processes C escapes inside double quotes, ``%`` specifiers and
    ``$VAR`` expansion. We escape all three so the string reaches
    ``/bin/sh -c`` byte-for-byte, where the *shell* expands ``$PORT``.
    """
    if any(c in command for c in "\r\n\x00"):
        raise TemplateError("command must be a single line")
    escaped = command.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{escaped}"'


def render_unit(
    *,
    app: str,
    slot: str,
    release: str,
    port: int,
    start_command: str,
    workdir: str,
    release_dir: str,
    shared_dir: str,
    home_dir: str,
    env_file: str,
    memory_mb: int | None,
    cpu: float | None,
) -> str:
    check_slug(app)
    check_slot(slot)
    check_release(release)
    if not (1024 <= int(port) <= 65535):
        raise TemplateError("port out of range")
    user = app_user(app)
    limits = []
    if memory_mb:
        limits.append(f"MemoryMax={int(memory_mb)}M")
    if cpu:
        limits.append(f"CPUQuota={int(float(cpu) * 100)}%")
    limit_lines = "\n".join(limits)
    return f"""# Managed by CodeOn Cloud. Do not edit: changes are overwritten on deploy.
[Unit]
Description=CodeOn app {app} ({slot} slot, release {release})
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={user}
Group={user}
WorkingDirectory={_safe_path(workdir)}
EnvironmentFile={_safe_path(env_file)}
Environment=PORT={int(port)}
Environment=CODEON_APP={app}
Environment=CODEON_RELEASE={release}
Environment=HOME={_safe_path(home_dir)}
ExecStart=/bin/sh -c {systemd_quote(start_command)}
Restart=on-failure
RestartSec=3
KillMode=mixed
TimeoutStopSec=20
UMask=0027
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
RestrictSUIDSGID=yes
RestrictRealtime=yes
LockPersonality=yes
CapabilityBoundingSet=
AmbientCapabilities=
ReadWritePaths={_safe_path(release_dir)} {_safe_path(shared_dir)}
TasksMax=512
{limit_lines}

[Install]
WantedBy=multi-user.target
"""


def systemd_env_file(env: dict[str, str]) -> str:
    """systemd EnvironmentFile: KEY="value" with C escapes (multi-line safe)."""
    lines = ["# Managed by CodeOn Cloud"]
    for key in sorted(env):
        if not ENV_KEY_RE.match(key):
            raise TemplateError(f"invalid variable name {key!r}")
        value = env[key]
        if "\x00" in value:
            raise TemplateError(f"{key} contains a NUL byte")
        escaped = (
            value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r").replace("$", "\\$")
        )
        lines.append(f'{key}="{escaped}"')
    return "\n".join(lines) + "\n"


def docker_env_file(env: dict[str, str]) -> str:
    """Docker/Podman --env-file: KEY=value, taken literally, one per line."""
    lines = []
    for key in sorted(env):
        if not ENV_KEY_RE.match(key):
            raise TemplateError(f"invalid variable name {key!r}")
        value = env[key]
        if any(c in value for c in "\r\n\x00"):
            raise TemplateError(f"{key}: multi-line values are not supported for container deployments")
        lines.append(f"{key}={value}")
    return "\n".join(lines) + "\n"


def nginx_upstream(app: str, port: int) -> str:
    check_slug(app)
    if not (1 <= int(port) <= 65535):
        raise TemplateError("port out of range")
    name = "codeon_app_" + app.replace("-", "_")
    return (
        "# Managed by CodeOn Cloud. Do not edit.\n"
        f"upstream {name} {{\n"
        f"    server 127.0.0.1:{int(port)};\n"
        "    keepalive 16;\n"
        "}\n"
    )
