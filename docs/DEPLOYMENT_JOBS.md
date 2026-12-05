# Deployment Jobs

Deployment work uses the Phase 2 signed job protocol ([AGENT_PROTOCOL.md](AGENT_PROTOCOL.md)): Ed25519-signed envelopes, expiry, idempotency keys, atomic claims and idempotent results. Phase 3 adds job types, a progress endpoint and asynchronous execution on the agent.

## Job types

| Job type | Payload | Executed by | Retries |
|---|---|---|---|
| `deploy_native` / `deploy_docker` / `deploy_podman` | `DeployPayload` (+ `secrets` at claim) | Runner → adapter pipeline | **never** (start a new deployment) |
| `rollback_deployment` | `RollbackPayload` | Runner → adapter `rollback` | never |
| `start_application` / `stop_application` / `restart_application` | `AppActionPayload` | Runner → adapter `app_action` | never |
| `cleanup_release` | `CleanupPayload` | Runner → adapter `cleanup` | 2 attempts |
| `collect_metrics`, `health_check`, `report_agent_status`, `runtime_detection` | Phase 2 | Main loop | 2 attempts |

The master prompt's finer-grained operations (ValidateDeployment, CloneRepository, BuildNativeApplication, StartNativeApplication, HealthCheckApplication, SwitchApplicationTraffic) are **stages inside one deploy job**, reported through progress. They are not separate network jobs, for two reasons:
- The stages share local state (the workspace, the slot being started). Chaining them as separate network round-trips would allow half-finished deployments, for example a slot started by one job whose health-check job never arrived.
- The health-check → switch ordering is enforced in one place (`DeploymentAdapter.deploy`) and verified again by the Control Plane.

Anything not in `PAYLOAD_SCHEMAS` (Control Plane) or `PAYLOAD_MODELS` (agent) cannot be dispatched or executed. No job type carries a shell command.

## DeployPayload (abridged)
```json
{"deployment_id": "…", "project_id": "…", "app": "shop", "release_id": "20261206T120000-3fa2c1",
 "method": "native", "framework": "flask",
 "source": {"repository_url": "https://github.com/acme/shop.git", "ref": "main", "commit": null, "uses_credential": true},
 "build":  {"root_directory": "", "install_command": "…", "build_command": "…", "static_output_directory": "",
            "dockerfile_path": "", "compose_file_path": "", "compose_service": "", "timeout_seconds": 1800},
 "run":    {"start_command": "… $PORT …", "app_port": null, "cpu_limit": null, "memory_limit_mb": 512, "static": false},
 "health": {"type": "http", "path": "/health", "expected_status": 200, "expected_content": "",
            "timeout_seconds": 5, "retries": 10, "interval_seconds": 3},
 "retention": 5,
 "secrets": {"env": {"…": "…"}, "git_token": "…"}}
```
`secrets` is added **only when the agent claims the job**. It exists inside the signed envelope sent over TLS, never in the stored job row, logs, the processed-job store or the audit log.

## Progress endpoint
`POST /api/v1/agents/jobs/<job_id>/progress/` (signed). Only the claiming agent may report.
```json
{"stage": "building", "message": "Building release",
 "logs": [{"sequence": 17, "timestamp": 1733486400, "level": "info", "stream": "build", "stage": "building", "message": "…"}]}
```
- `stage` must be an in-progress state and a legal transition. Illegal transitions, such as skipping the health check, are ignored and logged. Terminal states can only come from the result endpoint.
- Lines are unique per `(deployment, sequence)`, so a resent batch is ignored.
- The response is `{"cancel_requested": bool, "status": "<current>"}`. The agent checks this flag at every safe point.

## Result semantics
| Agent result | Control Plane outcome |
|---|---|
| `succeeded` + `health.passed` + deployment in `switching_traffic` | `successful`; release active, previous release available, health recorded, cleanup scheduled |
| `succeeded` but no verified health/switch | `failed` ("success without a verified health check") |
| `failed` + `cancelled: true` | `cancelled` |
| `failed` + `rolled_back: true` | `rolling_back → rolled_back` (the previous release kept serving) |
| `failed` otherwise | `failed` with `failed_stage` |

## Timeouts
| Limit | Default | Where |
|---|---|---|
| Claim window | 15 min | `CODEON_DEPLOY_CLAIM_TIMEOUT_SECONDS` |
| Whole deployment | project `deploy_timeout_seconds` (1800 s) | Agent deadline; builds get the remaining time |
| Single build command | min(remaining, build timeout) | `systemd-run RuntimeMaxSec` + process-group kill |
| Git operations | 600 s | helper |
| Health check | retries × (timeout + interval) | project settings |
| No result at all | job timeout + 60 s | `reap_stale_jobs`, then `fail_orphaned_deployments` |

## Cancellation
- **Pending** (not yet claimed): cancelled immediately on the Control Plane.
- **Running before `starting`**: `cancel_requested_at` is set. The agent sees the flag on its next progress call, stops at the next safe point and reports `cancelled`. Nothing has been started, so the current release is untouched.
- **From `starting` onward**: refused. Interrupting a switch is riskier than letting the health-gated pipeline finish or recover.
