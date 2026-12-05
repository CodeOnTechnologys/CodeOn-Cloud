# Worker Agent Security

## Threat model

| Asset | Threat | Control |
|---|---|---|
| Agent identity | Database leak used to impersonate agents | The Control Plane stores **public keys only** (Ed25519). Private keys never leave the VPS. |
| Enrollment token | Interception or reuse | 256-bit random, shown once, stored as SHA-256, single-use (conditional `UPDATE`), 5–60 min TTL, new token revokes older unused ones, rate-limited per IP. |
| Enrollment | Someone with the token registers a key they don't hold | Enrollment request must be signed by the submitted key (proof of possession). |
| Agent requests | Replay, tampering, forgery | Signature over method, path, timestamp, nonce, body hash and agent ID; ±60 s window; nonce store with atomic `SET NX`; fails closed if Redis is down. |
| Server binding | Agent reports data for another server | Server is derived **only** from the authenticated key. Bodies cannot name a server, and unknown fields are rejected. |
| Jobs | Injected or modified jobs (TLS-terminating proxy compromise, bugs) | Jobs signed by the Control Plane key; the agent verifies signature, recipient, expiry, allowlisted type and strict payload. |
| Remote execution | Control Plane used as a remote shell | **No command job type exists.** The diagnostic jobs are read-only. Runtime probes use fixed argv lists from the agent's own code, never a shell. |
| SSRF via health checks | Probing cloud metadata or internal networks | Health check URLs must target `127.0.0.1`, `localhost` or `::1`, validated on both the Control Plane and the agent. Redirects are not followed. |
| Secrets in logs | Tokens and keys leaking to journald or the Control Plane | Redaction filters on every log handler (agent and Control Plane). Tokens are never logged, never in argv (`allow_abbrev=False` prevents `--token` matching `--token-file`), never on disk. |
| Key files | Read by other local users | State dir 0700, key files 0600 written atomically; the agent refuses to start if a key file is group- or world-accessible or owned by another user (Linux). |
| Compromised agent | Abuse of the API | Revocation (immediate 403), per-agent rate limits, body size limit (512 KiB), bounded schemas, server-side redaction of everything stored. |
| Compromised host | — | Out of scope: whoever has root on a VPS controls its agent. Revoke the agent and rebuild the host. |

## Process hardening (systemd)

`infrastructure/systemd/codeon-agent.service` runs the agent as the dedicated `codeon-agent` system user (no login shell, no home) with these restrictions:
- `NoNewPrivileges`, an empty `CapabilityBoundingSet`, `RestrictSUIDSGID`.
- `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`, `PrivateDevices`. Only `StateDirectory=/var/lib/codeon-agent` is writable.
- Kernel tunables, modules, logs, clock and hostname protected; `SystemCallFilter=@system-service`.
- `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK`, `RestrictNamespaces=yes`.
- `MemoryMax=256M`, `CPUQuota=50%`, `TasksMax=64`.
- `Restart=on-failure`, but no restart on exit codes 2 (bad config), 3 (revoked) or 4 (not enrolled).
- A systemd watchdog restarts a hung agent.

## Docker group warning

The installer does **not** add the agent user to the `docker` group unless `--enable-docker-group` is passed and confirmed. Membership in `docker` is equivalent to root on that host. Without it, Docker is reported as unavailable (the daemon is unreachable), which is accurate. Phase 3 will design the privileged container operations explicitly, either through a separate narrowly-scoped helper or rootless Podman.

## Revocation

Revoke from **Servers → server → Agent → Revoke agent**, typing the server name to confirm. Effects, all immediate and atomic:
- every request from the agent gets 403 `agent_revoked`, and the agent stops with exit code 3 (systemd does not restart it);
- pending and claimed jobs are cancelled;
- unused enrollment tokens are revoked;
- the server returns to *Pending Enrollment*;
- an `agent.revoked` audit event is recorded with the reason.

To bring the server back: generate a new token, then run `sudo ./installer/agent-install.sh … --reenroll` on the host.

## Remaining risks

- **Untrusted code (Phase 3+).** Building and running repository code on a VPS executes untrusted code there. Containers are not a complete security boundary. Deployment adapters will add isolation, resource limits and timeouts, but a malicious repository can still compromise the host it runs on. Keep untrusted projects on separate servers.
- **Clock skew.** Agents need roughly correct time (NTP). Skew beyond 60 s is rejected as `timestamp_out_of_window`, and the agent backs off and logs an error.
- **Dev-mode nonce store.** Without Redis, nonces are tracked per process (LocMem). That is fine for single-process development. Production requires Redis, and `config.settings.prod` refuses to start without it.
- **Windows key permissions.** On Windows (development only) the agent can't enforce POSIX modes and relies on `%PROGRAMDATA%` ACLs.
- **Job execution blocks the loop.** A long diagnostic job delays heartbeats for at most its timeout. Phase 3 deployment jobs will run asynchronously.
