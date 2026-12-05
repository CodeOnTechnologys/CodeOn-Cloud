# CodeOn Cloud

Self-hosted, multi-VPS deployment and management platform. You manage your servers from one dashboard and deploy Git repositories to them, either natively (systemd + Nginx) or with Docker or Podman.

> **Status:** Phase 3 (deployment engine) is implemented and tested on Windows; **Linux verification is pending**. See [docs/IMPLEMENTATION_STATUS.md](docs/IMPLEMENTATION_STATUS.md).

## Features available now
- Administrator login with throttling, session management and an audit log.
- Dashboard with real, heartbeat-verified server status and fleet metrics.
- **VPS management:** add, edit and remove servers, one-time enrollment tokens, agent revocation, maintenance mode, per-server metrics charts, agent logs, diagnostic jobs. See [docs/VPS_MANAGEMENT.md](docs/VPS_MANAGEMENT.md).
- **Deployments** ([docs/DEPLOYMENT_ENGINE.md](docs/DEPLOYMENT_ENGINE.md)):
  - Methods: native (systemd + Nginx), Docker (Dockerfile and Compose), or rootless Podman, chosen per project.
  - Releases: blue/green with health-gated traffic switching, automatic recovery, one-click rollback, release retention.
  - Live and downloadable logs; encrypted environment variables.
- **Worker Agent** ([worker-agent/](worker-agent/)): Ed25519-signed outbound HTTPS, heartbeats, psutil metrics, runtime detection (Docker, Podman, Node.js, PHP, …), signed allowlisted jobs, automatic key rotation, hardened systemd service.

## Highlights
- **Control Plane + Worker Agent:** one central dashboard and a lightweight, outbound-only agent on each VPS.
- **Hybrid deployments:** native, Docker or Podman, chosen per project. Docker is never required.
- **Secure by design:** Ed25519-signed agent requests, typed job allowlist with no remote shell, AES-256-GCM secrets, audit log, strict CSP.
- **Zero-downtime releases:** a new release must pass its health check before traffic moves, and the previous release is kept for rollback.

## Technology
Python 3.12 · Django 5.2 LTS · DRF · Channels · Celery · Redis · PostgreSQL · Pydantic · HTTPX · cryptography · Tailwind CSS · Alpine.js (CSP build) · HTMX · Chart.js · Lucide

## Architecture
See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for components, the agent protocol, the deployment state machine and the ERD.

## Local development (Windows CMD)

Requires Python 3.12+. Node.js is only needed if you change templates or CSS.

```bat
scripts\dev-setup.cmd
myenv\Scripts\python.exe backend\manage.py createsuperuser
scripts\dev-run.cmd
```

Open http://127.0.0.1:8000. Run both test suites (Control Plane and Worker Agent) with `scripts\dev-test.cmd`.

To try a real agent locally against the dev server, see [docs/AGENT_INSTALLATION.md → Local development](docs/AGENT_INSTALLATION.md#local-development-windows).

Without `DATABASE_URL` and `REDIS_URL`, development uses SQLite, an in-memory cache and channel layer, and runs Celery tasks eagerly. To use the real services, set the two variables in `.env` and start a worker:

```bat
cd backend
..\myenv\Scripts\celery.exe -A config worker -l info --pool=solo
```

Front-end assets:

```bat
npm install
npm run build        &REM or: npm run watch:css
```

The built CSS and vendored JS in `backend/static` are committed, so servers don't need Node.js.

## Configuration
All configuration comes from environment variables. See [.env.example](.env.example). Never commit `.env` or encryption keys.

| Variable | Purpose |
|---|---|
| `DJANGO_SETTINGS_MODULE` | `config.settings.dev` or `config.settings.prod` |
| `DJANGO_SECRET_KEY` | Django signing key |
| `DATABASE_URL` / `REDIS_URL` | PostgreSQL / Redis (required in prod) |
| `CODEON_ENCRYPTION_KEYS` or `CODEON_ENCRYPTION_KEY_FILE` | AES-256 keyring for secrets |
| `CODEON_HTTPS_ENABLED`, `CODEON_HSTS_SECONDS` | HTTPS enforcement; HSTS is opt-in after HTTPS is verified |
| `CODEON_SIGNING_KEY` or `CODEON_SIGNING_KEY_FILE` | Ed25519 seed used to sign agent jobs (`manage.py codeon_generate_signing_key`) |
| `CODEON_PUBLIC_URL` | HTTPS URL agents use to reach the Control Plane |
| `CODEON_HEARTBEAT_OFFLINE_AFTER_SECONDS` | Heartbeat age after which a server counts as offline (default 90) |
| `CODEON_AGENT_*`, `CODEON_METRICS_*` | Agent protocol and retention tuning (see `backend/config/settings/base.py`) |

## Installation on a VPS
- **Worker Agent (managed servers):** `sudo ./installer/agent-install.sh --control-plane-url https://… --source ./worker-agent`. See [docs/AGENT_INSTALLATION.md](docs/AGENT_INSTALLATION.md).
- **Control Plane:** the `installer/main-install.sh` installer arrives in Phase 7.
- Deployment docs: [native](docs/NATIVE_DEPLOYMENT.md) · [Docker](docs/DOCKER_DEPLOYMENT.md) · [Podman](docs/PODMAN_DEPLOYMENT.md) · [rollback](docs/ROLLBACK.md) · [build security](docs/BUILD_SECURITY.md) · [jobs](docs/DEPLOYMENT_JOBS.md) · [troubleshooting](docs/DEPLOYMENT_TROUBLESHOOTING.md)

## Security notes
- No public registration. The administrator is created at install time.
- PostgreSQL, Redis and the Docker API must never be exposed publicly.
- Repository code is untrusted. It runs only on the target VPS, as a per-app user in a sandbox, never on the Control Plane and never as root. Containers are not a complete security boundary, so prefer rootless Podman for untrusted code. See [docs/BUILD_SECURITY.md](docs/BUILD_SECURITY.md).
- Application rollbacks never revert databases; see [docs/ROLLBACK.md](docs/ROLLBACK.md).

## Screenshots
_Coming soon._

## Troubleshooting
- **`ImproperlyConfigured: No encryption keys configured`**: run `scripts\dev-setup.cmd` or add `CODEON_ENCRYPTION_KEYS` (generate with `python backend\manage.py codeon_generate_key`).
- **Celery on Windows hangs:** use `--pool=solo`.
- **`/healthz` returns 503:** the database or cache is unreachable. Check the server logs.
- **`No Control Plane signing key`**: add `CODEON_SIGNING_KEY` to `.env` (`python backend\manage.py codeon_generate_signing_key`).
- **Agent problems** (clock skew, revoked, token unusable, offline): see [docs/AGENT_INSTALLATION.md → Troubleshooting](docs/AGENT_INSTALLATION.md#troubleshooting).
