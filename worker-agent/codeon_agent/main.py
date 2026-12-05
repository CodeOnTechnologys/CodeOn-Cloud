"""``codeon-agent`` command-line entry point.

Commands:
  enroll       Read a token from stdin (default) or --token-file and enroll.
  run          Run the agent loop (used by the systemd service).
  status       Show local identity information (never prints secrets).
  rotate-key   Rotate the agent key now.
  verify       Send one signed heartbeat (used by the installer).
  check-config Validate configuration and exit.
  version      Print the agent version.

Exit codes: 0 ok · 1 error · 2 configuration error · 3 revoked · 4 not enrolled.
Enrollment tokens are never accepted as command-line arguments (they would
be visible in the process list and shell history).
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import signal
import sys
import time
from pathlib import Path

from . import __version__
from .client import ApiError, ControlPlaneClient
from .config import ConfigError, load_config
from .enrollment import AlreadyEnrolledError, enroll
from .identity import IdentityError, IdentityStore, NotEnrolledError
from .jobs.dispatcher import JobDispatcher, ProcessedJobs
from .jobs.handlers import HandlerContext, build_handlers
from .logging_config import configure_logging
from .metrics.collector import MetricsCollector
from .runtime.detection import RuntimeDetector
from .scheduler import AgentRuntime
from .security.signing import public_key_fingerprint

logger = logging.getLogger("codeon_agent.main")

EXIT_ERROR, EXIT_CONFIG, EXIT_NOT_ENROLLED = 1, 2, 4


def _read_token(args: argparse.Namespace) -> str:
    if args.token_file:
        path = Path(args.token_file)
        token = path.read_text(encoding="utf-8").strip()
        if args.delete_token_file:
            path.unlink(missing_ok=True)
        return token
    if sys.stdin.isatty():
        return getpass.getpass("Enrollment token (input hidden): ")
    return sys.stdin.readline().strip()


def cmd_enroll(args, config) -> int:
    store = IdentityStore(config.state_dir)
    client = ControlPlaneClient(config, store)
    try:
        token = _read_token(args)
        identity = enroll(client, store, token, force=args.force)
    except AlreadyEnrolledError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_ERROR
    except (ValueError, OSError, ApiError, IdentityError) as exc:
        print(f"Enrollment failed: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        client.close()
    print(json.dumps({"enrolled": True, "agent_id": identity.agent_id, "server": identity.server_name}))
    return 0


def _build_runtime(config, shipping=None) -> AgentRuntime:
    store = IdentityStore(config.state_dir)
    identity = store.load()
    client = ControlPlaneClient(config, store)
    client.identity = identity
    collector = MetricsCollector(config.disk_path)
    from .privileged.ipc import HelperClient

    helper = HelperClient(config.helper_socket)
    detector = RuntimeDetector(helper=helper if helper.available() else None)
    runtime_holder: dict = {}
    ctx = HandlerContext(
        collector=collector,
        detector=detector,
        state_dir=config.state_dir,
        started_at=time.time(),
        status_provider=lambda: runtime_holder["rt"].status_snapshot(),
    )
    processed = ProcessedJobs(config.state_dir / "processed_jobs.json")
    runner = build_deployment_runner(config, client, processed)
    dispatcher = JobDispatcher(identity, build_handlers(ctx), processed,
                               async_types=runner.job_types if runner else frozenset())
    runtime = AgentRuntime(config, client, store, identity, collector, detector, dispatcher, shipping, runner=runner)
    runtime_holder["rt"] = runtime
    return runtime


def build_deployment_runner(config, client, processed):
    """Deployments need the root helper socket (Linux). Without it the agent
    still runs, reporting metrics and diagnostics, and rejects deployment jobs."""
    from .deploy.adapters.container import DockerAdapter, PodmanAdapter
    from .deploy.adapters.native import NativeAdapter
    from .deploy.runner import DeploymentRunner
    from .deploy.state import AppStateStore
    from .privileged.ipc import HelperClient

    helper = HelperClient(config.helper_socket)
    if not helper.available():
        logger.warning("privileged helper socket %s not found: deployments are disabled on this server", config.helper_socket)
        return None
    states = AppStateStore(config.state_dir)
    adapters = {"native": NativeAdapter(helper, states), "docker": DockerAdapter(helper, states),
                "podman": PodmanAdapter(helper, states)}
    return DeploymentRunner(client, adapters, processed, max_workers=config.max_concurrent_deployments)


def cmd_helper(args, config) -> int:
    """Run the privileged helper (root). Normally started by codeon-helper.socket."""
    import os

    from .privileged.ipc import HelperServer, listener_from_systemd_or_path
    from .privileged.ops import HelperOps

    configure_logging(config.log_level, config.log_format)
    if os.geteuid() != 0:
        logger.error("the helper must run as root")
        return EXIT_ERROR
    import pwd  # POSIX only

    allowed = {0, pwd.getpwnam(args.agent_user).pw_uid}
    server = HelperServer(HelperOps(), allowed)
    listener = listener_from_systemd_or_path(config.helper_socket)

    def _stop(signum, _frame):
        server.stop()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    logger.info("helper listening on %s", config.helper_socket)
    server.serve(listener)
    return 0


def cmd_run(args, config) -> int:
    shipping = configure_logging(config.log_level, config.log_format)
    try:
        runtime = _build_runtime(config, shipping)
    except NotEnrolledError as exc:
        logger.error("%s", exc)
        return EXIT_NOT_ENROLLED
    except IdentityError as exc:
        logger.error("cannot load identity: %s", exc)
        return EXIT_ERROR

    def _handle_signal(signum, _frame):
        logger.info("received signal %s; shutting down", signum)
        runtime.stop()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)
    try:
        return runtime.run()
    finally:
        runtime.client.close()


def cmd_status(args, config) -> int:
    store = IdentityStore(config.state_dir)
    try:
        identity = store.load()
    except NotEnrolledError:
        print(json.dumps({"enrolled": False}))
        return EXIT_NOT_ENROLLED
    print(
        json.dumps(
            {
                "enrolled": True,
                "agent_id": identity.agent_id,
                "server_id": identity.server_id,
                "server": identity.server_name,
                "key_fingerprint": public_key_fingerprint(identity.private_key),
                "key_age_days": round(identity.key_age_days(), 1),
                "rotation_pending": identity.pending_private_key is not None,
                "control_plane_url": config.control_plane_url,
                "version": __version__,
            },
            indent=2,
        )
    )
    return 0


def cmd_rotate(args, config) -> int:
    configure_logging(config.log_level, "text")
    try:
        runtime = _build_runtime(config)
    except IdentityError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_NOT_ENROLLED
    try:
        return 0 if runtime.rotate_key() else EXIT_ERROR
    finally:
        runtime.dispatcher.shutdown()
        runtime.client.close()


def cmd_verify(args, config) -> int:
    """Send one signed heartbeat and report whether the Control Plane accepted it."""
    from .heartbeat import build_heartbeat

    store = IdentityStore(config.state_dir)
    try:
        identity = store.load()
    except NotEnrolledError:
        print(json.dumps({"verified": False, "error": "not_enrolled"}))
        return EXIT_NOT_ENROLLED
    client = ControlPlaneClient(config, store)
    client.identity = identity
    try:
        data = client.heartbeat(build_heartbeat(MetricsCollector(config.disk_path), RuntimeDetector()))
    except ApiError as exc:
        print(json.dumps({"verified": False, "error": exc.code, "message": exc.message}))
        return 3 if exc.code == "agent_revoked" else EXIT_ERROR
    finally:
        client.close()
    print(json.dumps({"verified": True, "server_status": data.get("server_status"), "agent_id": identity.agent_id}))
    return 0


def build_parser() -> argparse.ArgumentParser:
    # allow_abbrev=False: otherwise "--token <secret>" would be accepted as an
    # abbreviation of --token-file, leaking the token into process arguments.
    parser = argparse.ArgumentParser(prog="codeon-agent", description="CodeOn Cloud Worker Agent", allow_abbrev=False)
    parser.add_argument("--config", type=Path, help="Path to config.toml")
    sub = parser.add_subparsers(dest="command", required=True)
    p_enroll = sub.add_parser("enroll", allow_abbrev=False, help="Enroll this machine (token read from stdin)")
    p_enroll.add_argument("--token-file", help="Read the token from this file instead of stdin")
    p_enroll.add_argument("--delete-token-file", action="store_true", help="Delete --token-file after reading")
    p_enroll.add_argument("--force", action="store_true", help="Replace an existing identity")
    sub.add_parser("run", allow_abbrev=False, help="Run the agent")
    sub.add_parser("status", allow_abbrev=False, help="Show identity status")
    sub.add_parser("rotate-key", allow_abbrev=False, help="Rotate the agent key now")
    sub.add_parser("verify", allow_abbrev=False, help="Send one signed heartbeat to verify connectivity")
    p_helper = sub.add_parser("helper", allow_abbrev=False, help="Run the privileged deployment helper (root only)")
    p_helper.add_argument("--agent-user", default="codeon-agent", help="Only this user (and root) may connect")
    sub.add_parser("check-config", allow_abbrev=False, help="Validate configuration")
    sub.add_parser("version", allow_abbrev=False, help="Print version")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "version":
        print(__version__)
        return 0
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_CONFIG
    if args.command == "check-config":
        print(json.dumps({"valid": True, "control_plane_url": config.control_plane_url, "state_dir": str(config.state_dir)}))
        return 0
    handlers = {
        "enroll": cmd_enroll, "run": cmd_run, "status": cmd_status, "rotate-key": cmd_rotate, "verify": cmd_verify, "helper": cmd_helper,
    }
    return handlers[args.command](args, config)


if __name__ == "__main__":
    sys.exit(main())
