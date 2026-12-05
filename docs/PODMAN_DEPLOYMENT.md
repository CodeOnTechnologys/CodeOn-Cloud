# Podman Deployment (rootless)

Podman deployments run **rootless as the per-app user** (`codeon-app-<app>`). Container processes therefore have no root privileges on the host, even if the image runs as root inside.

## How the Phase 2 sandbox problem was solved
Phase 2's agent unit sets `RestrictNamespaces=yes` and `NoNewPrivileges=yes`, which prevents rootless Podman inside the agent. Removing those protections from the agent would have weakened the component that talks to the network. Instead:
- The **agent's unit is unchanged.** It never runs Podman.
- The root **helper** (`codeon-helper.service`, socket-activated, reachable only by the agent's uid) runs Podman as the app user: `runuser -u codeon-app-<app> -- env XDG_RUNTIME_DIR=/run/user/<uid> podman …`.
- On first use per app, the helper allocates a **subordinate uid/gid range** (65,536 ids, non-overlapping with existing `/etc/subuid` entries) and runs `loginctl enable-linger`, so the user's containers survive logout and reboot.

**Trade-off:** the minimum privilege needed (creating users and namespaces for them) lives in the helper, which is root. Its exposure is limited to the fixed, typed operation set and to the agent's uid. See [AGENT_SECURITY.md](AGENT_SECURITY.md) and [BUILD_SECURITY.md](BUILD_SECURITY.md).

## Requirements
- `podman`, `uidmap` (`newuidmap`/`newgidmap`), `systemd` (`loginctl`), and `podman-compose` for Compose projects.
- **Capability reporting is real:** Podman is offered for a server only if the helper finds all of these tools. Being installed is not enough on its own.

## Behaviour
Identical to [Docker](DOCKER_DEPLOYMENT.md): unique image tags, a blue/green container per slot on `127.0.0.1`, health-gated switching, the old container stopped after the switch, the same Compose policy and rewrite, and the same cleanup rules.

## Limitations
- Rootless networking uses user-mode networking. Throughput is lower than rootful Docker, but sufficient for typical web apps behind Nginx.
- Images and containers live in the app user's storage (under its home in `shared/.home`), so they count against that app's disk usage.
- `podman-compose` supports less of the Compose specification than Docker Compose. Unsupported keys fail at `config` time with the tool's message.
- **Not verified on Linux yet** (see IMPLEMENTATION_STATUS.md).
