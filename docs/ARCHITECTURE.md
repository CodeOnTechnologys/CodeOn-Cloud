# CodeOn Cloud — Architecture

CodeOn Cloud is a self-hosted platform for deploying Git repositories to one or more VPS servers, either **natively** (systemd + Nginx) or in **containers** (Docker or Podman). It is a single-administrator tool, not a multi-tenant SaaS.

## 1. Components

```mermaid
flowchart LR
  subgraph CP["Control Plane VPS"]
    N[Nginx :443] --> D[Daphne/Uvicorn ASGI<br/>Django + DRF + Channels]
    D --> PG[(PostgreSQL)]
    D --> R[(Redis<br/>cache · broker · channel layer)]
    C[Celery workers + beat] --> R
    C --> PG
    LA[Local Worker Agent]
  end
  subgraph V1["Managed VPS"]
    A1[Worker Agent<br/>non-root, systemd] --> RT1[Native / Docker / Podman runtime]
  end
  LA -- HTTPS, signed --> N
  A1 -- HTTPS, signed, outbound only --> N
  GH[GitHub] -- webhook HMAC --> N
```

| Component | Responsibility |
|---|---|
| Django (templates + HTMX + Alpine) | Admin UI. Views stay thin and business logic lives in `services` modules. |
| DRF API | Endpoints for UI interactions and the agent protocol. |
| Channels | WebSocket push for live events and logs. Only authenticated sessions can connect. |
| Celery | Orchestration and maintenance (job dispatch, timeouts, metric roll-ups, retention, backups). Long work never runs inside an HTTP request. |
| Worker Agent | Lightweight Python daemon on every managed VPS, with no Django dependency. It connects outbound only, polls for typed jobs, runs them through runtime adapters, and reports status, logs and metrics. |

### Trust boundaries
- Repository code is **untrusted**. It never runs on the Control Plane, only on the target VPS inside the project's build/run environment.
- The Control Plane never connects to remote Docker sockets, and no Docker TCP API is exposed.
- The agent accepts only allowlisted, typed jobs (`DeploymentJob.JobType`). There is no remote-shell endpoint.

## 2. Agent protocol (implemented in Phase 2)

Full specification: [AGENT_PROTOCOL.md](AGENT_PROTOCOL.md). Threat model: [AGENT_SECURITY.md](AGENT_SECURITY.md).

1. The admin creates an enrollment for a server. A 256-bit token is shown once and only its SHA-256 hash is stored. It is single-use (conditional `UPDATE`) with a configurable TTL.
2. The agent generates an **Ed25519** key pair locally and enrolls with the token. The request is signed by the new key as proof of possession. The Control Plane stores only public keys.
3. Every later request is signed over `method | path | timestamp | nonce | sha256(body) | agent_id`. Requests outside ±60 s or with a reused nonce are rejected. The nonce store is Redis `SET NX`; if it is unavailable, requests are rejected.
4. Jobs are signed by the Control Plane's Ed25519 key, allowlisted, expiring and idempotent. The agent verifies the signature, recipient, expiry and payload schema before running anything.
5. Key rotation: a request signed by the current key carries a proof from the new key. The old key stays valid for a 5-minute grace period.
6. Reconnects use one shared exponential backoff (2 s → 60 s cap, ±20 % jitter) driven by the heartbeat. Metrics are buffered while offline.

### Code map
| Concern | Control Plane | Agent |
|---|---|---|
| Canonical signing | `apps/agents/protocol.py` | `codeon_agent/security/signing.py` |
| Request authentication | `apps/agents/authentication.py` | `codeon_agent/client.py` |
| Endpoints + schemas | `apps/agents/api.py`, `schemas.py` | — |
| Enrollment / revocation / rotation | `apps/agents/services/identity.py` | `codeon_agent/enrollment.py`, `identity.py` |
| Jobs | `apps/agents/services/jobs.py` | `codeon_agent/jobs/` |
| Heartbeat / liveness | `apps/servers/services.py`, `tasks.py` | `codeon_agent/heartbeat.py`, `scheduler.py` |
| Metrics | `apps/monitoring/services.py`, `tasks.py` | `codeon_agent/metrics/` |

## 3. Deployment engine (implemented in Phase 3)

Full description: [DEPLOYMENT_ENGINE.md](DEPLOYMENT_ENGINE.md). Security model: [BUILD_SECURITY.md](BUILD_SECURITY.md).

```mermaid
flowchart LR
  UI[Projects UI] --> SVC[deployments.services]
  SVC -->|Celery| JOB[(DeploymentJob)]
  AG[Agent main loop] -->|signed poll| JOB
  AG --> RUN[DeploymentRunner<br/>worker threads]
  RUN --> AD[Native / Docker / Podman adapter]
  AD -->|typed ops, Unix socket| HLP[codeon-helper (root)]
  HLP --> SYS[systemd-run · systemctl · nginx · docker · podman as app user]
  RUN -->|signed progress + result| SVC
  SVC -->|Channels| UI
```

- **One signed job per deployment**, whose stages are reported as progress. Separate jobs for rollback, start/stop/restart and cleanup.
- **Privilege separation:** the agent stays unprivileged and fully sandboxed. A socket-activated root helper performs a fixed set of typed operations, reachable only by the agent's uid. Project commands run as a per-app user inside sandboxed transient systemd units, never as root.
- **Blue/green slots** with agent-assigned ports. Health-gated Nginx upstream switching with automatic restore. The previous release keeps serving until the new one is healthy.
- **Releases** are immutable (`releases/<id>` or `codeon/<app>:<id>`). Each keeps its own env file and manifest, so rollback restores code and configuration together. Persistent data lives in `shared/` and named volumes, and is never deleted.

### State machine (`apps/deployments/state_machine.py`)

```
created → queued → validating → cloning → building → deploying → starting
        → health_checking → switching_traffic → successful
forward skips allowed only up to health_checking (static sites, rollbacks)
any in-progress state → failed
created … building → cancelled            (nothing on the server has changed yet)
starting / health_checking / switching_traffic → rolling_back → rolled_back | failed
```

Manual rollback creates a **new** deployment with `trigger=rollback`, so history is never rewritten. The partial unique index `deploy_one_active_per_project` guarantees at most one in-flight deployment per project at the database level. Transitions take a row lock. The Control Plane accepts a success result only in `switching_traffic` with a passing health result.

## 4. Data model (ERD)

```mermaid
erDiagram
  User ||--o{ UserSession : has
  User ||--o{ AuditEvent : performs
  User ||--o{ Notification : receives
  Server }o--o{ ServerTag : tagged
  Server ||--o{ Agent : "identities (max 1 active)"
  Server ||--o{ AgentEnrollment : tokens
  Server ||--o{ Project : hosts
  Server ||--o{ ServerMetric : reports
  Server ||--o{ DeploymentJob : executes
  GitCredential |o--o{ Project : authenticates
  Project ||--o| GitIntegration : webhook
  GitIntegration ||--o{ WebhookDelivery : receives
  Project ||--o{ Deployment : has
  Project }o--o{ EnvironmentGroup : uses
  Project ||--o{ EnvironmentVariable : "project scope"
  EnvironmentGroup ||--o{ EnvironmentVariable : "group scope"
  Deployment ||--o{ EnvironmentVariable : "override scope"
  Deployment ||--o{ DeploymentJob : dispatches
  Deployment ||--o{ DeploymentLog : logs
  Project ||--o{ Domain : serves
  Project ||--o{ ApplicationMetric : reports
  Project ||--o| ApplicationHealth : "current health"
  BackupSchedule |o--o{ Backup : produces
```

| Table | Constraint / index | Purpose |
|---|---|---|
| deployments_deployment | unique (project, number); partial unique (project) where status is active | Numbering; concurrent-deploy protection |
| deployments_deploymentjob | unique idempotency_key; index (server, status, -priority, created_at) | Idempotent dispatch; fast polling |
| deployments_deploymentlog | unique (deployment, sequence) | Safe resend of log batches after a reconnect |
| agents_agent | partial unique (server) where active; unique key_fingerprint | One live identity per server |
| agents_agentenrollment | unique token_hash | Lookup by hash, never by plaintext |
| environment_environmentvariable | check: exactly one scope; partial unique key per scope | No ambiguous variables |
| git_integrations_webhookdelivery | unique (provider, delivery_id) | Replay and duplicate protection |
| monitoring_*metric | unique (entity, resolution, timestamp) | Bounded, indexed time series |

**Metric retention:** RAW samples are kept for 48 h and rolled up into HOURLY averages kept for 90 days (Celery beat, Phase 6).

## 5. Secrets

- `EncryptedTextField` uses AES-256-GCM. The associated data is `<app>.<model>.<field>`, so a ciphertext moved into another column fails authentication.
- The keyring comes from `CODEON_ENCRYPTION_KEYS` or `CODEON_ENCRYPTION_KEY_FILE`, which lives outside the database. Each ciphertext is tagged with its key id. To rotate: add a new primary key, run `manage.py codeon_rotate_secrets`, then remove the old key.
- `apps.core.redaction` scrubs tokens, URL credentials, `*_SECRET=`-style values and known secret values from logs and audit metadata. A logging filter applies it to every record.

## 6. Repository layout

```
backend/            Django control plane
  config/           settings (base/dev/prod/test), urls, asgi, celery, routing
  apps/             core, accounts, audit, dashboard, servers, agents, projects,
                    git_integrations, deployments, environment, domains,
                    monitoring, notifications, backups
  templates/ static/ requirements/
frontend/           Tailwind config + vendoring script (output committed to backend/static)
worker-agent/       standalone agent package (agent, deployment runner/adapters, root helper)
installer/          installers and maintenance scripts (Phase 7)
infrastructure/     nginx / systemd / traefik templates (Phases 5 and 7)
scripts/            Windows CMD developer scripts
docs/
```

Changes from the module list in the master prompt:
- `logs` is merged into `deployments.DeploymentLog`. Application logs are added in Phase 6.
- `build_system`'s framework presets live in `backend/apps/projects/frameworks.py`. They fill blank commands at save time, so the exact commands are visible in the UI; the agent never invents commands.
