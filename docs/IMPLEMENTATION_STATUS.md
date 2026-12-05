# Implementation Status

"Done" means implemented **and** covered by tests that were actually run. Linux behaviour is listed separately because there is no Linux environment on the development machine.

| Phase | Scope | Status |
|---|---|---|
| 0 | Repository inspection | Done (2026-12-05) |
| 1 | Foundation | Done (2026-12-05) |
| 2 | VPS management, Worker Agent, agent API, heartbeat, metrics | Done (2026-12-06) |
| 3 | Deployment engine: native, Docker, Podman | **Implemented and tested on Windows (2026-12-06). Linux verification pending** |
| 4 | Git integration: credential UI, webhooks, auto-deploy | Next (the pipeline already supports PATs and pinned commits) |
| 5 | Domains & SSL (Nginx server blocks, Traefik, Certbot) | Models only; Nginx upstreams exist |
| 6 | Monitoring UI, app health polling, notifications inbox | Partial |
| 7 | Backups, Control Plane installer, hardening | Agent installer done |

## Phase 3: completed

### Control Plane
- **Models:** `Release` (unique per project, at most one active); `Deployment` progress, failure stage, previous release, health result and log accounting; `Project` health-check settings, retention, static output and Compose service.
- **Deployment service:** start (validates the project, a fresh server heartbeat and the method reported by the agent), Celery dispatch (idempotent), signed claim with secrets resolved at claim time, progress (legal transitions only, redacted and capped logs, cancel flag), results (success only after `switching_traffic` with a passing health result), cancellation, rollback, app actions, cleanup, orphan reaper.
- **State machine:** forward skips allowed up to `health_checking`; health check → switch → success strictly sequential.
- **Live logs:** Channels consumer at `/ws/deployments/<id>/` (staff only), with an HTTP polling fallback, search, pagination, download and retention.
- **UI:**
  - Project list, create and edit (framework presets, server-aware method filter, immutable slug);
  - Project detail: current release, health, history, rollback, deploy/restart/stop/start, environment variables (masked and encrypted), configuration, recent actions;
  - Deployment page: live log, stage tracker, cancel, redeploy commit, download;
  - Safeguarded delete.

### Worker Agent
- **Runner:** deployments run in worker threads, so heartbeats, metrics and polling continue. Jobs for the same app are serialized in claim order. Outcomes are persisted before reporting and resent after network failures or restarts.
- **Adapters:**
  - common health-gated pipeline (`validate → prepare → clone → build → configure → start → health → switch`) with automatic recovery;
  - Native: systemd blue/green slots, static sites via the `current` symlink;
  - Docker: Dockerfile and Compose;
  - Podman: rootless, as the per-app user.
- **Health checks:** HTTP/TCP/process, fixed to `127.0.0.1` and the agent-assigned port, no redirects, bounded body, retries; the process must still be running.
- **Root helper (`codeon-helper`):**
  - socket-activated; peer-uid checked; ~23 typed operations;
  - sandboxed builds via `systemd-run` as the app user; hardened git checkout;
  - template-rendered units, env files and upstreams, with Nginx switch-and-restore;
  - Compose policy and rewrite; label-scoped image cleanup; protected release removal.
- **Capabilities:** Docker and Podman availability now come from the helper (daemon reachable, rootless prerequisites present).

### Infrastructure
- `infrastructure/systemd/codeon-helper.{socket,service}`, `infrastructure/nginx/codeon-upstreams.conf`.
- `installer/agent-install.sh` installs the helper, `/opt/codeon/{apps,tmp}` and the Nginx include; `--no-deployments` gives a monitoring-only install.
- The agent unit is unchanged; its sandbox was not relaxed.
- `.gitattributes` keeps shell and systemd files LF on Windows checkouts.

### Migrations (additive)
- `projects.0002_phase3_deploy_settings`
- `deployments.0004_phase3_releases` (adds `Release`)

### Tests (Windows 11, Python 3.12.7, run 2026-12-06)
| Suite | Result |
|---|---|
| Control Plane | **206 passed** (162 Phase 1–2 + 44 Phase 3) |
| Worker Agent | **166 passed, 2 skipped** (85 Phase 1–2 + 81 Phase 3; the 2 skips are POSIX permission-bit tests) |
| End-to-end deployment (`apps/deployments/tests/test_e2e_deploy.py`) | 3 tests, **passed 5 of 5 consecutive runs** |

**What the end-to-end tests cover:**
- Real Django views, services and signed protocol.
- Real AgentRuntime, DeploymentRunner thread, NativeAdapter and HelperOps (file layout, units, env files, upstream files).
- Real HTTP servers on real ports for health checks.
- Flow: create project → deploy → progress → health → switch → success → cleanup → second blue/green deploy → UI rollback → broken release rolled back automatically → stop/start, plus build failure and cancellation during a build.

**What is simulated** (`worker-agent/tests/fakesystem.py`): the Linux commands themselves (`useradd`, `systemctl`, `systemd-run`, `nginx`, `git`, `docker`, `podman`). Their argv are recorded and asserted.

### Bugs found by these tests and fixed
- The deploy precondition read a stale cached server object, so a server that had just come online appeared offline.
- New projects had their slug locked, because a UUID primary key exists before the first save.
- Concurrent writes to the processed-jobs store from the main loop and a deployment thread collided on one temp file. Writes now use a unique temp file per write and a lock.
- The runner rejected a deployment claimed together with that app's cleanup job. Jobs are now serialized per app.
- Read-only credential files could survive cleanup. Removal now clears permissions first.

## ⚠ Linux verification: NOT done
No Linux, WSL, Docker or Podman is available on the development machine. **None of the following has been executed for real:**
- `agent-install.sh` (passes `bash -n` only), `codeon-helper.socket` / `.service`, `SO_PEERCRED` peer checks.
- `useradd`, `systemd-run` sandbox properties, `systemd-analyze verify` on generated units, real `systemctl` blue/green switching.
- Nginx `-t`/reload with the generated upstreams; real `git fetch` with `GIT_ASKPASS`.
- Docker BuildKit builds, `docker run`, `docker compose config/up`; rootless Podman (`subuid`, linger, `runuser … podman`), `podman-compose`.

Before production use, run the end-to-end flow on a disposable Ubuntu 24.04 VM for each method. The test suites define the expected behaviour.

### Known limitations
- No webhook-triggered deployments yet (Phase 4). Private repositories need a Git credential, and creating one has no UI yet: there is only the model and its encryption (Phase 4).
- Nginx server blocks, domains and TLS are Phase 5. Until then, process apps run behind an upstream that nothing publicly routes to; reach them via `127.0.0.1:<slot port>` on the server.
- PHP and Laravel presets use the built-in PHP server (not production-grade); PHP-FPM pools are not managed.
- Docker build arguments are not configurable. Multi-line environment values are not supported for containers.
- If the agent stops mid-deployment, a new instance can remain in the inactive slot until the next deployment replaces it.
- No periodic application health polling yet (health is set by deployments and actions); that is Phase 6.
