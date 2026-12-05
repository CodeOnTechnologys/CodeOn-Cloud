# Deployment Engine

CodeOn deploys a Git repository to one server per project, using one of three methods: **native** (systemd + Nginx), **Docker**, or **Podman** (rootless). Django never runs deployment commands. It records intent, dispatches **one signed, typed job** per deployment, and applies the progress and results the server's agent reports, always through the state machine.

```
Browser ──POST /projects/<id>/deploy/──► Django (validates, creates Deployment + Release)
                                             │ on commit
                                             ▼
                                   Celery: dispatch_deployment ──► DeploymentJob (pending, no secrets)
                                                                        │ agent polls (signed)
Worker Agent ◄── signed envelope (+ secrets resolved at claim time) ────┘
   │  DeploymentRunner (worker thread, one job per app at a time)
   │    Native / Docker / Podman adapter ──typed ops──► codeon-helper (root, Unix socket)
   │                                                      ├ app user, dirs, git checkout
   │                                                      ├ sandboxed builds (systemd-run)
   │                                                      ├ systemd units / containers
   │                                                      └ Nginx upstream switch
   ├──► POST jobs/<id>/progress/   (stage + redacted log batches; returns cancel flag)
   └──► POST jobs/<id>/result/     (succeeded/failed + health result)
Django: state machine → SUCCESSFUL | FAILED | ROLLED_BACK | CANCELLED, Release bookkeeping,
        live updates over Channels (/ws/deployments/<id>/), notifications, audit.
```

## Components

| Layer | Code | Responsibility |
|---|---|---|
| Orchestration | `backend/apps/deployments/services.py` | start, dispatch, progress, results, cancel, rollback, app actions, cleanup |
| Payload contract | `backend/apps/deployments/payloads.py` ↔ `worker-agent/codeon_agent/deploy/models.py` | Strict, independently validated on both sides |
| State machine | `backend/apps/deployments/state_machine.py` | Legal transitions; health check can never be skipped |
| Agent runner | `codeon_agent/deploy/runner.py` | Off-loop execution, per-app serialization, durable results |
| Adapters | `codeon_agent/deploy/adapters/{base,native,container}.py` | Shared health-gated pipeline plus method specifics |
| Root helper | `codeon_agent/privileged/{ops,ipc,templates,naming,runner}.py` | The only root code; fixed typed operations |
| UI | `backend/apps/projects/` + `templates/projects/` | Projects, deployments, live logs, actions |

## Data model
- **Project**: repository, branch or pinned commit, method, framework, commands, ports, health check, retention, resource limits.
- **Deployment**: one attempt. Holds status, trigger, user, timestamps, commit (as checked out by the agent), release id, previous release, health result, failure stage and reason, and log size.
- **Release**: one immutable build on the server (`releases/<id>` or the `codeon/<app>:<id>` image). Statuses: `building → active | available | failed | removed`. The database allows at most one active release per project.
- **DeploymentJob**: the signed unit of work. It stores no secrets.
- **DeploymentLog**: ordered, redacted lines, unique by `(deployment, sequence)` so resends are harmless.

Release ids look like `20261206T120000-3fa2c1` (UTC timestamp plus 24 random bits). They are collision-resistant and sort chronologically, which cleanup relies on.

## State machine
```
created → queued → validating → cloning → building → deploying → starting → health_checking → switching_traffic → successful
```
- Forward skips are allowed up to `health_checking` (a static site has no `starting`; a rollback has no `cloning` or `building`).
- `health_checking → switching_traffic → successful` is strictly sequential.
- The Control Plane accepts `succeeded` only when the deployment is in `switching_traffic` **and** the reported health result has `passed: true`. Otherwise the deployment is marked failed.
- `failed` is reachable from any in-progress state. `cancelled` is reachable only before `starting`. `rolling_back → rolled_back` applies when the agent recovered after the new instance had started.
- The database's `deploy_one_active_per_project` constraint still prevents concurrent deployments.

## Zero-downtime switching (blue/green)
Every app has two slots, blue and green, each with a stable port from 20000–29999 allocated by the agent:
1. The new release starts in the **inactive** slot. The serving slot is untouched.
2. Health checks run against the new slot's own port on `127.0.0.1`.
3. Only then is the Nginx upstream re-pointed. The helper writes the new upstream, runs `nginx -t`, reloads, and **restores the previous file** if any step fails.
4. The previous slot is stopped only after the switch. Its release stays on disk for rollback.

Apps must listen on `$PORT`. Running two instances side by side is never assumed to work on a fixed port.

## Concurrency and reliability
- One deployment per project (database constraint) and one job per app at a time on the agent (per-app lock, in claim order).
- `max_concurrent_deployments` (default 2) bounds parallel work across apps.
- Heartbeats, metrics and polling keep running during builds, because jobs run in worker threads.
- Outcomes are persisted before they are reported, and resent every 30 s if delivery fails, including after an agent restart. A finished deployment is never re-executed.
- `fail_orphaned_deployments` (every 60 s) fails deployments whose job expired unclaimed, timed out, or was cancelled by revocation.

## Live progress
Progress batches are capped at 500 lines or 256 KiB each, 4000 characters per line, and 5 MiB per deployment (`CODEON_DEPLOY_LOG_MAX_BYTES`), after which a truncation marker is added. They are redacted on the agent (pattern rules plus this deployment's secret values) and again on the Control Plane, then pushed to `/ws/deployments/<id>/`. The page falls back to polling `…/logs/?format=json`. Logs can be searched, paginated and downloaded, and are retained for `CODEON_DEPLOY_LOG_RETENTION_DAYS` (default 90).

See also: [NATIVE_DEPLOYMENT](NATIVE_DEPLOYMENT.md) · [DOCKER_DEPLOYMENT](DOCKER_DEPLOYMENT.md) · [PODMAN_DEPLOYMENT](PODMAN_DEPLOYMENT.md) · [BUILD_SECURITY](BUILD_SECURITY.md) · [ROLLBACK](ROLLBACK.md) · [DEPLOYMENT_JOBS](DEPLOYMENT_JOBS.md) · [DEPLOYMENT_TROUBLESHOOTING](DEPLOYMENT_TROUBLESHOOTING.md)
