# Implementation Status

Updated after every phase. "Done" means implemented **and** covered by tests that were actually run.

| Phase | Scope | Status |
|---|---|---|
| 0 | Repository inspection | Done (2026-12-05) |
| 1 | Foundation | Done (2026-12-05) |
| 2 | VPS management + Worker Agent + agent API + heartbeat + metrics | **Done (2026-12-06)** |
| 3 | Deployment core: deploy jobs, adapters (native/docker/podman) | Next |
| 4 | Git integration: credentials UI, webhooks, auto-deploy | Models only |
| 5 | Domains & SSL (Nginx, Traefik, Certbot) | Models only |
| 6 | Monitoring UI, live logs, notifications UI | Partial (metrics, agent logs, notification records) |
| 7 | Backups, Control Plane installer, hardening, docs | Agent installer done |

## Phase 2 — completed

### Control Plane
- **Server management UI:** list (filters, live refresh), add, edit, overview, metrics charts, diagnostic jobs, agent logs, enrollment, maintenance, revoke (name confirmation), safeguarded delete. Staff-only.
- **Enrollment:** 256-bit single-use tokens (only the SHA-256 is stored, configurable TTL, conditional `UPDATE`), proof of possession, re-enrollment revokes the old agent, audit on success and failure.
- **Agent API v1:** enroll, heartbeat, metrics, status, jobs/poll, jobs/<id>/result, logs, rotate-key. Ed25519 signatures, ±60 s window, nonce replay protection (fails closed), body limit, rate limits, strict Pydantic schemas.
- **Liveness:** online only when stored ONLINE and the heartbeat is fresh. Idempotent offline beat task with one audit event and a de-duplicated notification per outage.
- **Metrics:** validated idempotent ingestion, hourly roll-up, 48 h raw / 90 d hourly retention.
- **Jobs:** allowlisted, signed by the Control Plane, atomic claim, idempotent results, retries, reaper.
- **Key rotation:** with grace period.

### Worker Agent
`worker-agent/` (package `codeon_agent`) is standalone. See [worker-agent/README.md](../worker-agent/README.md).

### Installation
`installer/agent-install.sh` and `infrastructure/systemd/codeon-agent.service`.

### Migrations (all additive)
- `servers.0002`
- `monitoring.0002`
- `agents.0002` (adds `AgentLogEntry`)
- `deployments.0003`

### Tests (Windows 11, Python 3.12.7, run 2026-12-06)
| Suite | Result |
|---|---|
| Control Plane (`backend/`) | **162 passed** (83 Phase 1 + 79 Phase 2) |
| Worker Agent (`worker-agent/`) | **85 passed, 2 skipped** (POSIX permission-bit tests; they run only on Linux) |
| End-to-end (inside the backend suite) | Real agent package ↔ real Django views via `httpx.WSGITransport` |
| Live HTTP run (manual) | `runserver` + `codeon-agent` CLI: enroll → verify → run loop with 3 signed jobs → graceful stop; no server errors |

### Known limitations
- `agent-install.sh` and the systemd unit have **not been executed on Ubuntu/Debian**: there is no Linux machine, WSL or container on the dev machine. They passed `bash -n` only. shellcheck could not be installed here.
- The 2 POSIX permission tests skip on Windows.
- `RestrictNamespaces=yes` prevents rootless Podman until a Phase 3 drop-in.
- The agent is not in the `docker` group by default (root-equivalent), so Docker shows as unavailable unless an admin opts in.
- There is no notifications inbox UI yet (Phase 6).
- Without Redis (dev), the nonce store and rate limits are per process.
- A diagnostic job blocks the agent loop for at most its timeout.
