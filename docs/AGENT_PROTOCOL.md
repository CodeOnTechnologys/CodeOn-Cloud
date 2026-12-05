# Agent Protocol (v1)

The Worker Agent talks to the Control Plane over HTTPS. All connections are **outbound from the agent**, and no port is opened on managed servers. Every request after enrollment is signed with the agent's Ed25519 key, and every job the Control Plane hands out is signed with the Control Plane's Ed25519 key.

Reference implementations: `backend/apps/agents/protocol.py` (Control Plane) and `worker-agent/codeon_agent/security/signing.py` (agent). Both test suites check the same fixed test vector, so the two implementations can't drift apart unnoticed.

## 1. Endpoints

Base path: `/api/v1/agents/`. All endpoints accept only `POST` with `Content-Type: application/json`.

| Endpoint | Auth | Body schema | Purpose |
|---|---|---|---|
| `enroll/` | token + proof of possession | `EnrollRequest` | Register the agent's public key |
| `heartbeat/` | signed | `HeartbeatRequest` | Liveness + system facts; returns intervals |
| `metrics/` | signed | `MetricsRequest` (1–120 samples) | Store metric samples |
| `status/` | signed | `StatusRequest` | Self-reported state: running / degraded / error / stopping |
| `jobs/poll/` | signed | `JobPollRequest` | Claim up to N pending jobs (signed envelopes) |
| `jobs/<job_id>/result/` | signed | `JobResultRequest` | Report a job outcome (idempotent) |
| `logs/` | signed | `LogsRequest` (1–200 entries) | Ship agent log lines |
| `rotate-key/` | signed + new-key proof | `RotateKeyRequest` | Replace the agent key |

Schemas live in `backend/apps/agents/schemas.py`. Every model rejects unknown fields and bounds every string, list and number.

### Response envelope
```json
{"ok": true,  "data": { ... }}
{"ok": false, "error": {"code": "invalid_signature", "message": "...", "details": [...]}}
```
Validation errors list `loc` and `msg` only and never echo the submitted input.

### Status codes
| Code | Meaning | Agent behaviour |
|---|---|---|
| 200/201 | OK | — |
| 400 | Validation / malformed request | Log; do not retry the same body |
| 401 | Signature, timestamp, nonce or unknown agent | Exponential backoff (clock skew is the usual cause) |
| 403 `agent_revoked` | Agent was revoked | **Stop** (exit code 3); requires re-enrollment |
| 404/409 | Unknown job / not claimed by this agent | Log |
| 405/415/413 | Wrong method / content type / body too large | Log |
| 429 | Rate limited | Backoff |
| 503 | Auth backend (nonce store) unavailable | Backoff; the server **fails closed** |

## 2. Request signing

### Headers
| Header | Value |
|---|---|
| `X-CodeOn-Agent-ID` | Agent UUID (lower-case), or `enroll` during enrollment |
| `X-CodeOn-Timestamp` | Integer Unix seconds |
| `X-CodeOn-Nonce` | 32 lower-case hex characters (128 random bits, fresh per request) |
| `X-CodeOn-Signature` | Standard base64 of the 64-byte Ed25519 signature |

### Canonical request
Seven fields joined by a single `\n` (LF), UTF-8, with no trailing newline:

```
CODEON-AGENT-SIG-V1
POST
/api/v1/agents/heartbeat/
1700000000
00112233445566778899aabbccddeeff
<lower-case hex SHA-256 of the exact body bytes>
6f1c1d2e-0000-4000-8000-000000000001
```

Rules:
- **METHOD** is upper-case.
- **PATH** is the request path exactly as the server sees it, including any deployment prefix (e.g. `/codeon/api/v1/...`), with no query string. Agent paths are ASCII. Requests with a query string are rejected.
- **BODY_SHA256** is the hash of the exact bytes sent. The agent serializes JSON once and signs those bytes, so the server never re-serializes before verifying.
- **AGENT_ID** binds the signature to one identity. An agent cannot present another agent's ID.

### Test vector
Seed `0x01 × 32`; the arguments shown above with body `{"a":1}`:
- public key `iojj3XQJ8ZX9UtstPLpdcspnCb8dlBIb83SIAbQPb1w=`
- signature `K6aAz3YpO4OyknY+dird16Gp52TS0sYqySpHEdi/dyQEG66wiKBfKZs+Sz21upC/GFSbwaPIqGlNy5ymR5DaCQ==`

### Server-side verification order
1. Headers present and well-formed; no query string.
2. `|now − timestamp| ≤ CODEON_AGENT_MAX_CLOCK_SKEW_SECONDS` (default 60).
3. Agent exists → else 401. Agent active → else 403 `agent_revoked`.
4. Signature verifies with the current public key, or with the previous key during the post-rotation grace window.
5. Nonce recorded with an atomic `cache.add` (Redis `SET NX` in production) under a TTL of `2 × skew + 10` s. If it already exists, the request is rejected as `replayed_request`. Nonces are recorded **only after** the signature verifies, so an attacker can't burn legitimate nonces.
6. Per-agent rate limit (`CODEON_AGENT_RATE_LIMIT_PER_MINUTE`, default 240).

Admin session cookies are never consulted on these endpoints.

## 3. Enrollment

```
Admin UI ──create token (shown once; only SHA-256 stored; TTL 5–60 min)──► AgentEnrollment
Agent:  generate Ed25519 key pair locally
Agent ──POST enroll/ {token, public_key, version, hostname}
        signed with the NEW private key, AGENT_ID="enroll"──► Control Plane
CP:     verify signature with body.public_key   (proof of possession)
        consume nonce
        BEGIN
          SELECT enrollment BY sha256(token) FOR UPDATE
          UPDATE ... SET used_at=now WHERE id=? AND used_at IS NULL
                 AND revoked_at IS NULL AND expires_at > now   -- must affect exactly 1 row
          reject reused public keys
          revoke any previously active agent of this server
          INSERT agent (public key, fingerprint)
          server.status = OFFLINE  (online only after the first verified heartbeat)
        COMMIT
CP ──201 {agent_id, server_id, server_name, control_plane_public_key, intervals}──► Agent
Agent:  persist identity (0600 key, 0700 dir), start heartbeats
```

The conditional `UPDATE` guarantees single use even under concurrency, and even on databases without row locks. A failed enrollment (bad signature, invalid, expired or used token, reused key) is audited as `agent.enrollment_failed` and does not consume the token. Enrollment is rate-limited per IP (`CODEON_ENROLL_RATE_LIMIT_PER_10_MIN`, default 10).

## 4. Heartbeat lifecycle

- The agent sends a heartbeat every `heartbeat_interval` seconds (default 30). The response may adjust intervals within bounds (5–3600 s).
- A heartbeat updates the reported system facts and sets the stored status to ONLINE. It never clears ERROR; that only clears when the agent reports `running`.
- **Online** means stored ONLINE **and** `last_heartbeat_at` within `CODEON_HEARTBEAT_OFFLINE_AFTER_SECONDS` (default 90). Pending, maintenance and error states are never online.
- Celery beat runs `mark_silent_servers_offline` every 30 s. Each ONLINE→OFFLINE flip is a conditional `UPDATE`, so repeated or concurrent runs produce exactly one `server.offline` audit event. Admins get one notification per outage, de-duplicated while the previous one is unread.
- OFFLINE→ONLINE produces one `server.online` audit event.
- On graceful shutdown the agent reports `stopping`, and the server is shown as offline immediately.

## 5. Jobs

Phase 2 allowlist: `collect_metrics`, `health_check`, `report_agent_status`, `runtime_detection`. Deployment job types exist in the data model but are refused until their adapters ship (Phase 3). No job type carries a shell command.

### Envelope (signed by the Control Plane)
```json
{"version":1,"job_id":"<uuid>","job_type":"health_check","agent_id":"<uuid>","server_id":"<uuid>",
 "payload":{...},"issued_at":1700000000,"expires_at":1700000600,"timeout_seconds":120,
 "attempt":1,"idempotency_key":"health_check:<uuid>"}
```
Signature: Ed25519 over `b"CODEON-JOB-V1\n" + canonical_json(envelope)`, where canonical JSON means sorted keys, `(",", ":")` separators and UTF-8 with `ensure_ascii=False`. The agent receives the Control Plane public key at enrollment.

### Lifecycle
`pending → claimed → succeeded | failed`, plus `expired` (never claimed before `expires_at`) and `cancelled` (by an admin or by revocation).

- **Claim** is a conditional `UPDATE … WHERE status='pending' AND expires_at > now`, so a job is never handed out twice.
- **Agent checks** before running: valid signature, addressed to this agent and server, not expired, not issued in the future, allowlisted type, payload passes its strict schema, not already processed. Processed job IDs and outcomes are persisted, so a duplicate (for example after a restart) re-reports the stored outcome instead of running again.
- **Execution** is bounded by `timeout_seconds`.
- **Result** submission is idempotent: a second result for a finished job returns `duplicate: true`.
- **Retry policy:** a failure with attempts remaining (`max_attempts`, default 2) returns the job to `pending`. Claims with no result after `timeout + 60 s` are retried or failed by `reap_stale_jobs` (every 60 s).

## 6. Key rotation

1. The agent generates a new key and **persists it as `agent.key.pending` first**.
2. The agent calls `rotate-key/`. The request is signed with the current key. `proof` is a signature by the new key over `CODEON-ROTATE-V1\n<agent_id>\n<new_public_key>\n<request nonce>`, which binds the new key to this exact request.
3. The server stores the new key and keeps the old one valid for `CODEON_AGENT_KEY_ROTATION_GRACE_SECONDS` (default 300).
4. On success the agent promotes the pending key. If the response was lost, the next request signed with the old key fails after the grace period. The client then retries once with the pending key and promotes it if that succeeds.

The agent rotates automatically every `key_rotation_days` (default 30). An admin can force a rotation with `codeon-agent rotate-key`.
