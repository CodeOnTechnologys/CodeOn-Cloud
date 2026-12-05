# Docker Deployment

## Requirements
- Docker Engine with BuildKit, and the `docker compose` plugin for Compose projects, installed on the server.
- The agent installed with deployments enabled. The **root helper** drives Docker. The agent user is *not* added to the `docker` group, and Docker is reported as available only when `docker info` succeeds through the helper.
- No Docker TCP API is used or required. Django never touches the Docker socket. Containers never get the socket mounted (Compose files that try are rejected).

## Dockerfile projects
1. **validating / cloning**: same as native (app user, release directory, exact commit).
2. **building**: `docker build --pull -t codeon/<app>:<release> --label codeon.app=<app> --label codeon.release=<release> -f <dockerfile> <context>` with `DOCKER_BUILDKIT=1`. Tags are unique per release.
3. **starting**: the container for the new release runs in the inactive slot:
   ```
   docker run -d --name codeon-<app>-<slot> --label codeon.app=<app> …
     -p 127.0.0.1:<slot port>:<app_port> --env-file config/<release>.docker.env -e PORT=<app_port>
     -v /opt/codeon/apps/<app>/shared/storage:/data --restart unless-stopped
     --security-opt no-new-privileges --pids-limit 512 [--memory …] [--cpus …] codeon/<app>:<release>
   ```
   Ports are published on **127.0.0.1 only**. Nginx is the public entry point.
4. **health_checking**: HTTP/TCP against the slot port. If the image defines `HEALTHCHECK`, the container must also report `healthy`.
5. **switching_traffic**: Nginx upstream switch (tested, restored on failure), then the old slot's container is stopped. It is kept, not removed, so its image remains available for rollback.

Persistent data belongs in `/data` (mounted from `shared/storage`) or a named volume. Container filesystems are disposable.

## Compose projects
Set **Compose file** and **Compose service** (the service that serves HTTP, default `web`) and its container port as the application port.
- `docker compose config --format json` normalizes the file, then CodeOn's policy **rejects**:
  - `privileged`, `cap_add`, `devices`, `pid`/`ipc`/`userns_mode`, `cgroup_parent`, `sysctls`;
  - `network_mode: host` or `container:`/`service:`;
  - `security_opt` containing `unconfined` or `disable`;
  - any `ports`, because CodeOn publishes the web service itself;
  - bind mounts outside the release directory or `shared/`, and any Docker/Podman socket mount.
- The accepted configuration is rewritten:
  - the web service is published on `127.0.0.1:<slot port>`;
  - the release's env file is added;
  - `no-new-privileges` and `restart: unless-stopped` are set;
  - everything is labelled `codeon.*`;
  - named volumes are **pinned to `codeon-<app>-<volume>`** so the blue and green slots share data instead of each creating empty volumes.
- The new slot comes up as project `codeon-<app>-<slot>` with `up -d --build`. The old slot is stopped after the switch with `stop`, never `down -v`, so volumes are kept.

## Limitations
- Build arguments are not configurable yet. Use the environment at runtime, or ARG defaults in the Dockerfile. Secrets must never be passed as build args, because they persist in image layers.
- Multi-line environment values cannot be passed to containers (`--env-file` limitation). The deployment fails with a clear message.
- Docker builds run through the root daemon. A Dockerfile's `RUN` steps execute as root *inside* the build container. See [BUILD_SECURITY.md](BUILD_SECURITY.md).

## Cleanup
After each successful deployment, `cleanup_release` removes old release directories and `codeon/<app>:<release>` images beyond the retention. It only touches images labelled `codeon.app=<app>` with a release-id tag, and never the current, slot-referenced or protected releases, volumes or `shared/`.
