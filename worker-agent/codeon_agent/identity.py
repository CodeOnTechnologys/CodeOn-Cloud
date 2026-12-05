"""Persistent agent identity.

Layout of ``state_dir`` (directory mode 0700, files 0600 on POSIX)::

    identity.json        agent_id, server_id, control plane public key (not secret)
    agent.key            Ed25519 private key, PKCS#8 PEM (secret)
    agent.key.pending    new key during rotation, until the Control Plane confirms

The identity is created once at enrollment and reused across restarts; the
agent never silently generates a new identity. Writes are atomic
(write temp file → fsync → rename) so a crash cannot leave a torn key.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    load_pem_private_key,
)

IDENTITY_FILE = "identity.json"
KEY_FILE = "agent.key"
PENDING_KEY_FILE = "agent.key.pending"
POSIX = os.name == "posix"


class IdentityError(Exception):
    pass


class NotEnrolledError(IdentityError):
    pass


class InsecurePermissionsError(IdentityError):
    pass


@dataclass
class Identity:
    agent_id: str
    server_id: str
    server_name: str
    control_plane_public_key: str
    private_key: Ed25519PrivateKey = field(repr=False)
    enrolled_at: float
    key_created_at: float
    pending_private_key: Ed25519PrivateKey | None = field(default=None, repr=False)

    def key_age_days(self, now: float | None = None) -> float:
        return ((now or time.time()) - self.key_created_at) / 86400


def _private_bytes(key: Ed25519PrivateKey) -> bytes:
    return key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())


def secure_write(path: Path, data: bytes) -> None:
    """Atomically write ``data`` to ``path`` with owner-only permissions."""
    # Unique per write: the main loop and deployment threads may write the
    # same file concurrently; a shared temp name would let writes collide.
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    if POSIX:
        flags |= os.O_NOFOLLOW
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if POSIX:
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise


def _check_permissions(path: Path) -> None:
    """On POSIX, refuse key files readable by group/others or not owned by us."""
    if not POSIX:
        return  # Windows: rely on the ProgramData ACLs set by the installer/administrator
    st = path.stat()
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise InsecurePermissionsError(f"{path} is accessible by group/others (mode {oct(st.st_mode & 0o777)}); chmod 600 it.")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise InsecurePermissionsError(f"{path} is not owned by the agent user.")


class IdentityStore:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir

    @property
    def identity_path(self) -> Path:
        return self.state_dir / IDENTITY_FILE

    @property
    def key_path(self) -> Path:
        return self.state_dir / KEY_FILE

    @property
    def pending_path(self) -> Path:
        return self.state_dir / PENDING_KEY_FILE

    def ensure_dir(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if POSIX:
            os.chmod(self.state_dir, 0o700)

    def exists(self) -> bool:
        return self.identity_path.is_file() and self.key_path.is_file()

    def _load_key(self, path: Path) -> Ed25519PrivateKey:
        _check_permissions(path)
        key = load_pem_private_key(path.read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise IdentityError(f"{path} does not contain an Ed25519 key.")
        return key

    def load(self) -> Identity:
        if not self.exists():
            raise NotEnrolledError("Agent is not enrolled. Run: codeon-agent enroll")
        _check_permissions(self.identity_path)
        try:
            meta = json.loads(self.identity_path.read_text(encoding="utf-8"))
            identity = Identity(
                agent_id=meta["agent_id"],
                server_id=meta["server_id"],
                server_name=meta.get("server_name", ""),
                control_plane_public_key=meta["control_plane_public_key"],
                private_key=self._load_key(self.key_path),
                enrolled_at=float(meta["enrolled_at"]),
                key_created_at=float(meta.get("key_created_at", meta["enrolled_at"])),
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise IdentityError(f"Identity file is corrupt: {exc}") from exc
        if self.pending_path.is_file():
            identity.pending_private_key = self._load_key(self.pending_path)
        return identity

    def save(self, identity: Identity) -> None:
        self.ensure_dir()
        # Key first: identity.json is the "enrolled" marker, written last.
        secure_write(self.key_path, _private_bytes(identity.private_key))
        meta = {
            "agent_id": identity.agent_id,
            "server_id": identity.server_id,
            "server_name": identity.server_name,
            "control_plane_public_key": identity.control_plane_public_key,
            "enrolled_at": identity.enrolled_at,
            "key_created_at": identity.key_created_at,
        }
        secure_write(self.identity_path, json.dumps(meta, indent=2).encode("utf-8"))

    def save_pending(self, key: Ed25519PrivateKey) -> None:
        self.ensure_dir()
        secure_write(self.pending_path, _private_bytes(key))

    def promote_pending(self, identity: Identity) -> Identity:
        """Make the pending key current (after the Control Plane accepted it)."""
        if identity.pending_private_key is None:
            raise IdentityError("No pending key to promote.")
        identity.private_key = identity.pending_private_key
        identity.pending_private_key = None
        identity.key_created_at = time.time()
        self.save(identity)
        self.clear_pending()
        return identity

    def clear_pending(self) -> None:
        try:
            self.pending_path.unlink()
        except FileNotFoundError:
            pass

    def delete(self) -> None:
        for path in (self.identity_path, self.key_path, self.pending_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
