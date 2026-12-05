# Rollback

## Automatic recovery (during a deployment)
If anything fails **after the new instance has started** (failed health check, process crash, Nginx rejecting the switch), the agent:
1. restores the previous Nginx upstream if it had already been switched;
2. stops the new instance;
3. reports `rolled_back: true`. The deployment ends **Rolled back** and the previous release never stopped serving.

Failures **before** `starting` (clone, build, configuration) end **Failed**. Nothing was started, so nothing needs restoring.

## Manual rollback
**Project → Rollback**, then pick a release marked *Available*. This creates a new deployment with trigger *Rollback*, so history is never rewritten. It runs the same health-gated path:
- Validate that the release's manifest exists on the server and was built with the same method.
- Native: install the inactive slot's unit pointing at that release directory and **that release's env file**. Docker/Podman: run a container from `codeon/<app>:<release>`. Compose: re-up the release's Compose file in the inactive slot.
- Start, health-check, switch traffic, then stop the replaced instance.

Rollback is refused when:
- the release isn't *Available* (failed, removed, or currently active);
- the deployment method changed;
- another deployment is running;
- the server is offline.

The currently working release is never stopped until the restored one has passed its health check.

## Retention
After each successful deployment, a cleanup job keeps:
- the active release;
- the newest `release_retention` releases (default 5, minimum 2);
- every release referenced by a slot or by `current`;
- releases the Control Plane marks as protected.

Older release directories, env files, manifests and (for containers) images are removed, and the Control Plane marks them *Removed*. It never marks the active release removed, whatever the agent reports. `shared/` and container volumes are **never** deleted.

## ⚠ Databases are not rolled back
An application rollback restores **code and environment only**. CodeOn never restores database backups or reverts migrations automatically, because migrations can be irreversible (dropped columns, data transformations) and automatic restores would lose data written since.

Recommended practice:
- Make migrations **backward compatible** (expand, then contract): add columns before code uses them, and remove them only in a later release.
- Treat destructive migrations as a separate, deliberate step with a fresh backup (backups arrive in Phase 7).
- If a migration must be reverted, do it explicitly with your framework's tools, then roll back the application.
