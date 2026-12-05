# CodeOn Cloud Worker Agent

A lightweight daemon that runs on every managed VPS. It enrolls once, then sends signed heartbeats, metrics and logs **outbound** over HTTPS, and executes **typed, allowlisted, Control-Plane-signed** jobs. It has no Django, database, Redis or Node.js dependency.

Dependencies: Python ≥ 3.12, `httpx`, `pydantic`, `psutil`, `cryptography`.

```
codeon_agent/
  main.py            CLI: enroll | run | status | verify | rotate-key | check-config | version
  config.py          TOML + env configuration, strictly validated
  identity.py        Ed25519 identity storage (0700 dir, 0600 keys, atomic writes)
  client.py          Signed HTTPS client, typed errors, pending-key fallback
  enrollment.py      Local key generation + proof-of-possession enrollment
  scheduler.py       Main loop, shared exponential backoff with jitter, buffering
  heartbeat.py       Heartbeat payload
  logging_config.py  JSON logs, redaction, bounded shipping buffer
  metrics/           cpu, memory, disk, network, collector (psutil)
  security/          signing (canonical requests), verification (job envelopes), redaction
  jobs/              models (envelope + payload schemas), dispatcher, handlers
  runtime/           runtime detection (fixed argv probes, no shell)
  service/linux.py   sd_notify (no-op off systemd)
```

Install on a server with `installer/agent-install.sh` (see `docs/AGENT_INSTALLATION.md`). The protocol is specified in `docs/AGENT_PROTOCOL.md` and the threat model in `docs/AGENT_SECURITY.md`.

## Development

```bat
myenv\Scripts\pip install -e worker-agent
cd worker-agent
..\myenv\Scripts\python -m pytest
```
