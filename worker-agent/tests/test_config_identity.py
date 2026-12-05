from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from codeon_agent.config import AgentConfig, ConfigError, load_config
from codeon_agent.identity import IdentityStore, InsecurePermissionsError, NotEnrolledError
from codeon_agent.security import signing

POSIX = os.name == "posix"


# ------------------------------------------------------------------ config
def test_config_from_file_and_env(tmp_path: Path):
    state = tmp_path / "state"
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'control_plane_url = "https://cp.example.test/"\nstate_dir = {str(state)!r}\nheartbeat_interval = 45\n')
    config = load_config(cfg, environ={"CODEON_AGENT_METRICS_INTERVAL": "20"})
    assert config.control_plane_url == "https://cp.example.test"
    assert config.heartbeat_interval == 45 and config.metrics_interval == 20


@pytest.mark.parametrize(
    "url",
    [
        "http://cp.example.test",  # plain http to a remote host
        "https://user:pw@cp.example.test",
        "https://cp.example.test/?x=1",
        "ftp://cp.example.test",
        "https://cp.example.test/a/../b",
    ],
)
def test_config_rejects_unsafe_urls(tmp_path, url):
    with pytest.raises(ValueError):
        AgentConfig(control_plane_url=url, state_dir=tmp_path)


def test_http_allowed_only_for_localhost_with_flag(tmp_path):
    AgentConfig(control_plane_url="http://127.0.0.1:8000", state_dir=tmp_path, allow_insecure_http=True)
    with pytest.raises(ValueError):
        AgentConfig(control_plane_url="http://127.0.0.1:8000", state_dir=tmp_path)
    with pytest.raises(ValueError):
        AgentConfig(control_plane_url="http://evil.example", state_dir=tmp_path, allow_insecure_http=True)


@pytest.mark.parametrize("bad", ["relative/state", "/var/lib/../../etc"])
def test_config_rejects_path_traversal(bad):
    with pytest.raises(ValueError):
        AgentConfig(control_plane_url="https://cp.example.test", state_dir=Path(bad))


def test_config_rejects_unknown_keys(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text('control_plane_url = "https://cp.example.test"\nrun_as_root = true\n')
    with pytest.raises(ConfigError):
        load_config(cfg, environ={})


def test_backoff_bounds_validated(tmp_path):
    with pytest.raises(ValueError):
        AgentConfig(control_plane_url="https://cp.example.test", state_dir=tmp_path, base_backoff=30, max_backoff=10)


# ---------------------------------------------------------------- identity
def test_identity_roundtrip(store, identity):
    loaded = IdentityStore(store.state_dir).load()
    assert loaded.agent_id == identity.agent_id
    assert signing.public_key_b64(loaded.private_key) == signing.public_key_b64(identity.private_key)


def test_identity_persists_across_restarts(store, identity):
    """Loading twice yields the same key — no new identity on restart."""
    a = IdentityStore(store.state_dir).load()
    b = IdentityStore(store.state_dir).load()
    assert signing.public_key_b64(a.private_key) == signing.public_key_b64(b.private_key)


def test_not_enrolled(tmp_path):
    with pytest.raises(NotEnrolledError):
        IdentityStore(tmp_path / "empty").load()


@pytest.mark.skipif(not POSIX, reason="POSIX permission bits")
def test_key_file_permissions(store):
    mode = stat.S_IMODE(store.key_path.stat().st_mode)
    assert mode == 0o600
    assert stat.S_IMODE(store.state_dir.stat().st_mode) == 0o700


@pytest.mark.skipif(not POSIX, reason="POSIX permission bits")
def test_world_readable_key_refused(store):
    os.chmod(store.key_path, 0o644)
    with pytest.raises(InsecurePermissionsError):
        store.load()


def test_atomic_write_leaves_no_temp_files(store):
    leftovers = [p.name for p in store.state_dir.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_pending_key_promotion(store, identity):
    new = signing.generate_private_key()
    store.save_pending(new)
    loaded = store.load()
    assert loaded.pending_private_key is not None
    store.promote_pending(loaded)
    again = store.load()
    assert signing.public_key_b64(again.private_key) == signing.public_key_b64(new)
    assert again.pending_private_key is None and not store.pending_path.exists()


def test_private_key_not_in_identity_json(store):
    text = store.identity_path.read_text()
    assert "PRIVATE" not in text
