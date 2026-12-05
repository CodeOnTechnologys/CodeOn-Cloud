# Metrics

## Collection (agent)
The agent samples with `psutil` every `metrics_interval` seconds (default 30). It uses only cross-platform psutil APIs, guarded where a platform lacks a feature (for example `getloadavg` on Windows is emulated).

| Field | Source | Notes |
|---|---|---|
| `cpu_percent`, `cpu_count` | `cpu_percent(None)`, `cpu_count()` | Non-blocking; usage since the previous sample |
| `load_1/5/15` | `getloadavg()` | Omitted if unavailable |
| `memory_total/used/available_bytes`, `memory_percent` | `virtual_memory()` | `used = total − available`, consistent across OSes |
| `disk_total/used/free_bytes`, `disk_percent` | `disk_usage(disk_path)` | `disk_path` configurable (default `/`) |
| `net_bytes_sent/recv_total` | `net_io_counters()` | Cumulative since boot |
| `net_sent/recv_bytes_per_sec` | counter deltas / elapsed | Counter resets (reboot, wrap) produce 0, never negative values |
| `uptime_seconds`, `process_count` | `boot_time()`, `pids()` | |

Heartbeats carry slower-changing facts: OS name and version (from `/etc/os-release` on Linux), kernel, architecture, Python version, hostname, totals, boot time, network interfaces (≤ 32, ≤ 16 addresses each), and runtime capabilities (cached for 10 minutes).

While the Control Plane is unreachable, samples are buffered (`max_buffered_samples`, default 120, oldest dropped first) and uploaded in one batch once the connection returns.

## Ingestion (Control Plane)
`POST /api/v1/agents/metrics/` with 1–120 samples, strictly validated (percentages 0–100, non-negative byte counts).
- Samples with timestamps more than 60 s in the future, or older than the RAW retention window, are rejected and counted in the response.
- Rows are written with one `bulk_create(ignore_conflicts=True)`. The unique constraint `(server, resolution, timestamp)` makes re-sent samples idempotent.
- Indexed by `(server, resolution, -timestamp)`.

## Retention and roll-up
`apps.monitoring.tasks.rollup_and_prune_metrics` runs every 15 minutes:
1. Every **completed hour** of RAW samples is averaged into one HOURLY row per server (counters and totals use the max). Hours that already have an HOURLY row are skipped, so the task is idempotent.
2. RAW rows older than `CODEON_METRICS_RAW_RETENTION_HOURS` (48) are deleted.
3. HOURLY rows older than `CODEON_METRICS_HOURLY_RETENTION_DAYS` (90) are deleted.

Storage is therefore bounded at roughly `2 880 raw + 2 160 hourly` rows per server at the default 30 s interval.

## Display
- **Server → Metrics:** ranges 1h / 6h / 24h use RAW samples; 7d / 30d use HOURLY. Each query uses a single resolution, so hours are never counted twice. Series are down-sampled to ≤ 500 points.
- **Server list and dashboard:** latest RAW sample, shown only while the server is online. Offline servers show "—" rather than stale numbers.
- **Dashboard fleet chart:** hourly averages across servers for the last 24 h.

Agent logs (`AgentLogEntry`) are retained for `CODEON_AGENT_LOG_RETENTION_DAYS` (14) and purged every 6 hours.
