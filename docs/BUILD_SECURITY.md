# Build Security

**Repository code and build scripts are untrusted.** CodeOn limits what they can reach, but executing someone's code on a server always carries risk. This document states precisely what is and is not protected.

## Where code runs
| Code | Runs on | As |
|---|---|---|
| Repository content and build/start commands | **Only the target VPS** | The per-app user `codeon-app-<app>` |
| Django / Celery | Control Plane | Never executes repository code, never clones |
| Worker Agent | VPS | `codeon-agent` (unprivileged, sandboxed). Never runs project commands |
| Root helper | VPS | root. Never runs a project command as root; never invokes a root shell |

## Native builds: what is enforced
Every git, install and build step runs through `systemd-run` as a transient unit with:
- `User`/`Group` set to the per-app user, never root and never the agent user;
- `NoNewPrivileges=yes`, an empty `CapabilityBoundingSet`, `RestrictSUIDSGID=yes`;
- `ProtectSystem=strict`, `ProtectHome=yes`, `PrivateTmp=yes`, `PrivateDevices=yes`, kernel tunable, module and cgroup protection;
- `ReadWritePaths=` limited to **this release's directory and `shared/`**, with the rest of the filesystem read-only;
- `RuntimeMaxSec` (deployment deadline), `MemoryMax` (project limit, or 2 GiB), `CPUQuota` (project limit, or 2 CPUs), `TasksMax=1024`;
- an environment containing only that release's env file plus `HOME`, `CI`, `CODEON_APP` and `CODEON_RELEASE`. Agent credentials, other projects' secrets and the helper's environment are never inherited.

Output is streamed with a per-line cap, a per-deployment cap (5 MiB) and redaction. The agent never buffers unbounded output.

**Isolation between apps:** each app has its own user. Release and `shared/` directories are 0750, owned by that user. Env files are `root:<app user>` 0640. The agent's key (`/var/lib/codeon-agent`, 0700) is unreadable to app users.

## What is *not* protected (remaining risks)
- **Network access.** Builds need the network (package registries), so malicious code can exfiltrate whatever *its own app* can read, including its own environment variables. Keep untrusted projects off servers that hold sensitive data.
- **Same-server attacks.** The sandbox is not a VM. A kernel or systemd vulnerability could allow escape. Untrusted projects belong on separate servers.
- **Shared kernel resources.** Limits bound CPU, memory, tasks and time, but not disk usage, which is only bounded by filesystem free space.
- **Your own commands.** Install, build and start commands are admin configuration and run as written (as the app user). They are validated as single lines, never as safe content.
- **Docker builds** run via the root Docker daemon. `RUN` steps execute as root inside the build container, and a container escape would be root on the host. Docker is not a complete security boundary. Prefer **Podman (rootless)** for untrusted code.
- **The root helper** is a trusted component. A compromised agent can ask it to perform any of its typed operations: deploy, stop or remove apps, create app users. It cannot get a root shell or write arbitrary files.

## Git hardening
- HTTPS URLs only, with no embedded credentials, no query or fragment, and no whitespace.
- `protocol.allow=never` + `protocol.https.allow=always` + `GIT_ALLOW_PROTOCOL=https` (blocks `file://`, `ext::`, `ssh://`).
- `credential.helper=` (no stored credentials), `core.hooksPath=/dev/null`, no submodules, `GIT_TERMINAL_PROMPT=0`, `GIT_CONFIG_NOSYSTEM=1`.
- Refs that start with `-` are rejected, which prevents option injection.
- Private repositories: the token is written to a 0400 file owned by the app user in a 0700 directory, read by a `GIT_ASKPASS` helper, and deleted afterwards, even if read-only, and even on failure. It never appears in argv, URLs or logs.
- After a pinned-commit checkout, the resolved `HEAD` must match. `.git` is removed from the release.

## Path and command safety
- Every on-disk path is derived from a validated slug, release id and slot (`privileged/naming.py`). Relative paths in configuration (`root_directory`, Dockerfile, Compose and output paths) reject absolute paths and `..` on both the Control Plane and the helper.
- Generated systemd units, env files and Nginx upstreams use fixed templates with escaped values. A project value cannot add a directive.
- The helper uses argv lists only. Its single use of `/bin/sh -c` is the project's own command, as the app user, inside the sandbox above.
