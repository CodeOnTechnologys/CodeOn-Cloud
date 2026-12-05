# Deployment Troubleshooting

Start with the deployment page: the failing stage, the error and the full log (searchable and downloadable). On the server:

```bash
journalctl -u codeon-agent -f          # agent: job claims, progress, results
journalctl -u codeon-helper -f         # helper: every privileged operation (op=… app=…)
systemctl status codeon-app-<app>-blue codeon-app-<app>-green
journalctl -u codeon-app-<app>-blue -n 100
ls -l /opt/codeon/apps/<app>/current /opt/codeon/apps/<app>/releases
cat /etc/nginx/codeon/upstreams/<app>.conf && nginx -t
```

| Symptom | Likely cause / fix |
|---|---|
| "has no enrolled agent" / "is offline" | Enroll the agent; check `journalctl -u codeon-agent`. Deployments need a fresh heartbeat. |
| "Docker/Podman is not available on this server" | Capabilities come from the helper: Docker needs a reachable daemon; Podman needs `uidmap` (`newuidmap`) and `loginctl`. |
| Deployment stays *Queued*, then fails "Expired before an agent claimed it" | The agent is not polling: offline, revoked, or its clock is skewed (`timedatectl`). |
| "deployments are disabled on this server" in agent logs | `codeon-helper.socket` is not installed or active. Rerun the installer without `--no-deployments`; `systemctl status codeon-helper.socket`. |
| Fails in *validating*: "missing required tools" | Install `git`; `systemd-run` and `useradd` are part of systemd/passwd on supported distributions. |
| Fails in *cloning*: authentication | Private repository without a Git credential, or the token has expired or lacks `repo` scope. |
| *cloning*: "commit_mismatch" | The pinned commit is not reachable from the branch, or a short SHA is ambiguous. Use the full 40-character SHA. |
| Fails in *building* | See the build log: the command failed as the app user. Common causes: a missing runtime (`python3-venv`, `node`), the build trying to write outside its release (read-only by design), memory limit (`MemoryMax`), timeout. |
| *building*: "command timed out" | Raise the project's deploy timeout, or speed up the build (caches live in `shared/.home`). |
| *health_checking* fails, deployment **Rolled back** | The app didn't answer on `$PORT` (it must bind `127.0.0.1:$PORT`), returned a different status, or crashed. Check `journalctl -u codeon-app-<app>-<slot>`. Increase retries or the interval for slow starts. |
| *switching_traffic*: "nginx rejected the new upstream" | The previous routing was restored automatically. Run `nginx -t` to see what else in your Nginx config is broken. |
| Routing shown as *deferred* | Nginx isn't installed, or the CodeOn include was rejected at install time. The app runs on `127.0.0.1:<slot port>`; public routing comes with domains (Phase 5). |
| "multi-line values are not supported for container deployments" | Containers receive env vars via `--env-file`. Remove newlines (e.g. base64-encode certificates). |
| Compose: "uses forbidden option(s)" / "publishes ports" / "bind-mounts … outside" | See the policy in DOCKER_DEPLOYMENT.md. Remove `ports:` (CodeOn publishes the web service) and use named volumes or `shared/`. |
| Cancel button has no effect | Cancellation is honoured only before *starting*. Later stages finish or roll back on their own. |
| "Agent reported success without a verified health check" | Protocol safeguard. Should never happen with a genuine agent; check agent versions. |
| A deployment failed with "Agent did not report a result in time" | The agent was stopped or crashed mid-job. The previous release keeps serving. A new instance may be left running in the inactive slot; it is replaced by the next deployment. |
| Disk filling up | Lower `release_retention`, then deploy (cleanup runs after each success). Docker: `docker system df`. Only `codeon.app`-labelled images are removed by CodeOn. |
