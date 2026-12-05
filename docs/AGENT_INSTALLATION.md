# Installing the Worker Agent

## Requirements
- Ubuntu 24.04+ or Debian 13+ (Python **3.12+**). Debian 12 ships Python 3.11 and is not supported without a newer Python.
- systemd, outbound HTTPS to the Control Plane, and roughly correct time (NTP).
- Root access for the installer. The agent itself runs unprivileged.

## 1. Register the server
In the dashboard: **Servers → Add server**, then go to **Enrollment → Generate enrollment token**. Copy the token; it is shown once.

## 2. Get the agent onto the VPS
Either copy the repository, or copy a release archive and verify it:

```bash
sha256sum codeon-cloud-<version>.tar.gz     # compare with the published checksum
```

Don't use `curl … | sudo bash`.

## 3. Run the installer

```bash
# From the repository root on the VPS:
sudo ./installer/agent-install.sh \
    --control-plane-url https://cloud.example.com \
    --source ./worker-agent

# Or from a release archive (checksum mandatory):
sudo ./installer/agent-install.sh \
    --control-plane-url https://cloud.example.com \
    --archive ./codeon-cloud-<version>.tar.gz --sha256 <64-hex-digest>
```

Paste the token at the hidden prompt. For automation, use `--token-file /root/token` (then delete that file). There is no `--token` flag, by design.

The installer:
1. detects Ubuntu or Debian and Python 3.12+, and installs `python3.x-venv` if needed;
2. creates the `codeon-agent` system user, plus `/opt/codeon-agent` (root, 0755), `/etc/codeon-agent` (root:codeon-agent, 0750) and `/var/lib/codeon-agent` (agent, 0700);
3. installs the agent into a virtual environment (`--wheelhouse DIR` installs offline);
4. writes `/etc/codeon-agent/config.toml` (0640, no secrets). An existing config is kept unless `--reconfigure` is passed and confirmed, and a backup is made;
5. enrolls the agent by piping the token on stdin. An existing identity is kept unless `--reenroll` is passed and confirmed;
6. installs and starts the hardened `codeon-agent.service`;
7. waits for the service, sends a signed verification heartbeat (`codeon-agent verify`), and prints a summary.

Re-running it is safe. Use it again to upgrade the code: the identity and config are preserved.

## Configuration (`/etc/codeon-agent/config.toml`)

| Key | Default | Notes |
|---|---|---|
| `control_plane_url` | — | Must be `https://`. `http://` only for localhost with `allow_insecure_http = true` |
| `state_dir` | `/var/lib/codeon-agent` | Absolute; `..` rejected |
| `heartbeat_interval` / `metrics_interval` / `job_poll_interval` | 30 / 30 / 10 s | The Control Plane may adjust them within 5–3600 s |
| `log_ship_interval` | 15 s | |
| `base_backoff` / `max_backoff` | 2 / 60 s | Exponential backoff with ±20 % jitter |
| `request_timeout` | 15 s | |
| `disk_path` | `/` | Filesystem reported in disk metrics |
| `key_rotation_days` | 30 | `0` disables automatic rotation |
| `max_buffered_samples` | 120 | Metrics kept while the Control Plane is unreachable |
| `ca_bundle` | system store | For private CAs |
| `log_level` / `log_format` | INFO / json | |

Every key can be overridden with `CODEON_AGENT_<KEY>` environment variables. Unknown keys are rejected.

## Operating the agent

```bash
systemctl status codeon-agent
journalctl -u codeon-agent -f
sudo -u codeon-agent /opt/codeon-agent/venv/bin/codeon-agent --config /etc/codeon-agent/config.toml status
sudo -u codeon-agent /opt/codeon-agent/venv/bin/codeon-agent --config /etc/codeon-agent/config.toml verify
sudo -u codeon-agent /opt/codeon-agent/venv/bin/codeon-agent --config /etc/codeon-agent/config.toml rotate-key
```

Exit codes: 0 OK · 1 error · 2 configuration error · 3 revoked · 4 not enrolled.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `timestamp_out_of_window` | Clock skew > 60 s. Enable NTP: `timedatectl set-ntp true`. |
| `token_unusable` | Token expired, already used, or replaced by a newer one. Generate a new one. |
| `invalid_token` | Wrong or mistyped token. |
| `agent_revoked`, service stopped | The agent was revoked in the dashboard. Generate a token and rerun the installer with `--reenroll`. |
| `InsecurePermissionsError` | Key file permissions were changed. Fix with `chmod 600 /var/lib/codeon-agent/*.key*` and `chown codeon-agent:`. |
| Docker shown as unavailable | Expected: the agent is not in the `docker` group (see AGENT_SECURITY.md). |
| Podman shown as unavailable | The hardened unit sets `RestrictNamespaces=yes`; rootless Podman support arrives in Phase 3. |
| Server stays *Offline* | Check `journalctl -u codeon-agent` for `network_error` (firewall/DNS/TLS) and run `codeon-agent verify`. |
| `unexpected_redirect` | `control_plane_url` points at a redirecting URL (e.g. http→https or missing path). Use the final HTTPS URL. |

## Local development (Windows)

The agent runs on Windows for development. There is no systemd; state lives in `%PROGRAMDATA%\CodeOnAgent`.

```bat
myenv\Scripts\pip install -e worker-agent
myenv\Scripts\codeon-agent --config dev-agent.toml enroll --token-file token.txt --delete-token-file
myenv\Scripts\codeon-agent --config dev-agent.toml run
```

with `dev-agent.toml`:
```toml
control_plane_url = "http://127.0.0.1:8000"
allow_insecure_http = true
state_dir = 'C:\Users\you\codeon-agent-state'
log_format = "text"
```
