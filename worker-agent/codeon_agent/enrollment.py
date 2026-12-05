"""First-time enrollment."""

from __future__ import annotations

import logging
import re
import socket
import time

from .client import ControlPlaneClient
from .identity import Identity, IdentityError, IdentityStore
from .security import signing

logger = logging.getLogger("codeon_agent.enrollment")

TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-]{20,200}$")


class AlreadyEnrolledError(IdentityError):
    pass


def enroll(client: ControlPlaneClient, store: IdentityStore, token: str, *, force: bool = False) -> Identity:
    """Generate a key pair locally, prove possession to the Control Plane and
    persist the identity. The private key never leaves this machine; the
    token is never logged or written to disk."""
    token = token.strip()
    if not TOKEN_RE.match(token):
        raise ValueError("Enrollment token has an invalid format.")
    if store.exists() and not force:
        raise AlreadyEnrolledError(
            f"Agent already enrolled (identity in {store.state_dir}). Use --force to replace it."
        )
    store.ensure_dir()
    private_key = signing.generate_private_key()
    data = client.enroll(token=token, private_key=private_key, hostname=socket.gethostname())
    now = time.time()
    identity = Identity(
        agent_id=str(data["agent_id"]),
        server_id=str(data["server_id"]),
        server_name=str(data.get("server_name", "")),
        control_plane_public_key=str(data["control_plane_public_key"]),
        private_key=private_key,
        enrolled_at=now,
        key_created_at=now,
    )
    store.save(identity)
    store.clear_pending()
    logger.info("enrolled agent_id=%s server=%s", identity.agent_id, identity.server_name)
    return identity
