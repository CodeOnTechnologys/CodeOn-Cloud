# VPS Management

All server pages require a **staff** account. Every change is audited.

## Pages
| Page | URL | Contents |
|---|---|---|
| Server list | `/servers/` | Name, IP, OS, location, agent version, status, CPU/RAM/disk, last heartbeat, runtime capabilities. Search, status and tag filters; refreshes every 20 s. |
| Add server | `/servers/new/` | Name, hostname, IP, location, tags, notes, control-plane flag. Leads straight to enrollment. |
| Overview | `/servers/<id>/` | Current usage, system facts, network interfaces, agent identity, capabilities, revoke, maintenance |
| Metrics | `/servers/<id>/metrics/` | CPU, memory and disk % plus network throughput charts (1h–30d) |
| Jobs | `/servers/<id>/jobs/` | Queue allowlisted diagnostic jobs, view results, cancel pending ones; refreshes every 10 s |
| Agent logs | `/servers/<id>/logs/` | Search and level filter, paginated, retained 14 days |
| Enrollment | `/servers/<id>/enrollment/` | Generate a token (shown once), install instructions, token history |
| Edit | `/servers/<id>/edit/` | Metadata only. Agent-reported facts are never editable. |
| Remove | `/servers/<id>/delete/` | Safeguarded deletion |

## Server states
| State | Meaning |
|---|---|
| Pending Enrollment | No active agent (new, or revoked) |
| Online | Stored ONLINE **and** a verified heartbeat within 90 s |
| Offline | Enrolled but not reporting (stale heartbeat, never sent one, or graceful stop) |
| Maintenance | Set by an admin; never counted as online and no offline notifications |
| Error | The agent reported `error`; cleared when it reports `running` |

A server is never shown online just because it exists. See [AGENT_PROTOCOL.md §4](AGENT_PROTOCOL.md#4-heartbeat-lifecycle).

## Audited actions
`server.created`, `server.updated`, `server.deleted`, `server.maintenance_enabled/disabled`, `server.online`, `server.offline`, `agent.enrollment_token_created`, `agent.enrolled`, `agent.enrollment_failed`, `agent.revoked`, `agent.key_rotated`, `agent.state_*`, `job.created`, `job.succeeded`, `job.failed`, `job.cancelled`.

## Deleting a server
Refused while the server has in-progress deployments, projects targeting it, or deployment history. You must type the exact server name. Deletion revokes the agent first, then removes the server with its metrics, jobs and agent logs. **Nothing on the VPS is changed**; uninstall the agent there separately.

## Revoking an agent
See [AGENT_SECURITY.md → Revocation](AGENT_SECURITY.md#revocation).

## Diagnostic jobs
| Job | What the agent does |
|---|---|
| Collect metrics | Takes one sample immediately and stores it |
| Health check | Self-check (state dir writable, disk ≥ 5 % free), or an HTTP GET to a **local** URL with an expected status |
| Report agent status | Version, uptime, buffered samples and logs, last network error |
| Detect runtimes | Re-runs runtime detection and updates the server's capabilities |

Jobs expire if unclaimed after 10 minutes, run with a timeout, and retry once on failure.
