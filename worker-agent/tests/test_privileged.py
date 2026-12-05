"""Security properties of the root helper: naming, templating, git, compose
policy, cleanup protection, command execution limits."""

from __future__ import annotations

import sys

import pytest

from codeon_agent.privileged import naming, templates
from codeon_agent.privileged.ipc import HelperError
from codeon_agent.privileged.ops import HelperOpError, rewrite_compose, validate_compose
from codeon_agent.privileged.runner import CommandRunner

from .deploy_helpers import Env, release_id


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.fake.shutdown()


# -------------------------------------------------------------- naming
@pytest.mark.parametrize("bad", ["../etc", "A", "-x", "x" * 64, "a/b", "a b", ""])
def test_invalid_slugs(bad):
    with pytest.raises(naming.InvalidName):
        naming.check_slug(bad)


@pytest.mark.parametrize("bad", ["../../etc", "/etc/passwd", "a/../../b", "a b", "a;rm -rf /"])
def test_relative_path_traversal_rejected(bad):
    with pytest.raises(naming.InvalidName):
        naming.check_relative(bad)


@pytest.mark.parametrize("bad", ["../x", "20261206T120000-ABCDEF", "latest", "20261206T120000-abcde"])
def test_release_ids_validated(bad):
    with pytest.raises(naming.InvalidName):
        naming.check_release(bad)


def test_app_user_name_fits_linux_limit():
    assert naming.app_user("demo") == "codeon-app-demo"
    long = naming.app_user("a" * 63)
    assert len(long) <= 32 and long.startswith("cap-")
    assert naming.app_user("a" * 63) != naming.app_user("a" * 62 + "b")


# ----------------------------------------------------------- templates
def test_systemd_quote_prevents_directive_injection():
    with pytest.raises(templates.TemplateError):
        templates.systemd_quote("run\nExecStartPre=/bin/rm -rf /")
    quoted = templates.systemd_quote('echo "%h $HOME" \\')
    assert quoted == '"echo \\"%%h $$HOME\\" \\\\"'


def test_unit_rejects_unsafe_paths():
    kwargs = dict(app="demo", slot="blue", release=release_id(), port=20001, start_command="x", workdir="/opt/a b",
                  release_dir="/opt/a", shared_dir="/opt/s", home_dir="/opt/h", env_file="/opt/e", memory_mb=None, cpu=None)
    with pytest.raises(templates.TemplateError):
        templates.render_unit(**kwargs)


def test_env_file_escaping_and_validation():
    text = templates.systemd_env_file({"A": 'quote " back \\ dollar $X\nnew'})
    assert 'A="quote \\" back \\\\ dollar \\$X\\nnew"' in text
    with pytest.raises(templates.TemplateError):
        templates.systemd_env_file({"BAD-KEY": "x"})
    with pytest.raises(templates.TemplateError):
        templates.docker_env_file({"A": "multi\nline"})


# ----------------------------------------------------------------- git
@pytest.mark.parametrize(
    "url",
    ["file:///etc/passwd", "ext::sh -c id", "http://github.com/a/b", "https://user:pw@github.com/a/b",
     "https://github.com/a/b c", "ssh://git@github.com/a/b"],
)
def test_git_rejects_dangerous_urls(env, url):
    env.helper.call("app_setup", {"app": "demo"})
    rel = release_id()
    env.helper.call("release_prepare", {"app": "demo", "release": rel})
    with pytest.raises(HelperError):
        env.helper.call("git_checkout", {"app": "demo", "release": rel, "url": url, "ref": "main"})


def test_git_hardening_flags(env):
    env.helper.call("app_setup", {"app": "demo"})
    rel = release_id()
    env.helper.call("release_prepare", {"app": "demo", "release": rel})
    env.helper.call("git_checkout", {"app": "demo", "release": rel, "url": "https://github.com/a/b.git", "ref": "main"})
    fetch = next(a for a in env.fake.argv_log if "fetch" in a)
    for flag in ("credential.helper=", "core.hooksPath=/dev/null", "protocol.allow=never", "protocol.https.allow=always"):
        assert flag in fetch
    assert "--no-recurse-submodules" in fetch
    assert "--setenv=GIT_ALLOW_PROTOCOL=https" in fetch


def test_git_option_injection_in_ref_rejected(env):
    env.helper.call("app_setup", {"app": "demo"})
    rel = release_id()
    env.helper.call("release_prepare", {"app": "demo", "release": rel})
    with pytest.raises(HelperError):
        env.helper.call("git_checkout", {"app": "demo", "release": rel, "url": "https://github.com/a/b", "ref": "--upload-pack=id"})


def test_commit_mismatch_detected(env):
    env.helper.call("app_setup", {"app": "demo"})
    rel = release_id()
    env.helper.call("release_prepare", {"app": "demo", "release": rel})
    with pytest.raises(HelperError) as exc:
        env.helper.call("git_checkout", {"app": "demo", "release": rel, "url": "https://github.com/a/b", "ref": "main", "commit": "b" * 40})
    assert exc.value.code == "commit_mismatch"


# --------------------------------------------------------- operations
def test_unknown_operation_rejected(env):
    with pytest.raises(HelperError) as exc:
        env.helper.call("run_shell", {"command": "id"})
    assert exc.value.code == "unknown_op"


def test_build_workdir_traversal_rejected(env):
    env.helper.call("app_setup", {"app": "demo"})
    rel = release_id()
    env.helper.call("release_prepare", {"app": "demo", "release": rel})
    with pytest.raises(HelperError):
        env.helper.call("run_build", {"app": "demo", "release": rel, "command": "make", "workdir": "../../../etc"})


def test_remove_release_refuses_current_and_protected(env):
    from .deploy_helpers import payload

    spec = payload()
    assert env.native.deploy(spec, env.ctx()).succeeded
    with pytest.raises(HelperError) as exc:
        env.helper.call("remove_release", {"app": "demo", "release": spec.release_id})
    assert exc.value.code == "release_protected"
    with pytest.raises(HelperError):
        env.helper.call("remove_release", {"app": "demo", "release": "../shared"})


def test_local_client_masks_token_in_call_log(env):
    env.helper.call("capabilities", {})
    try:
        env.helper.call("git_checkout", {"app": "demo", "release": release_id(), "url": "https://x/y/z", "ref": "main", "token": "ghp_secret"})
    except HelperError:
        pass
    assert all(args.get("token") in (None, "***") for _, args in env.helper.calls)


# -------------------------------------------------------- compose policy
@pytest.mark.parametrize(
    "service",
    [
        {"image": "x", "privileged": True},
        {"image": "x", "network_mode": "host"},
        {"image": "x", "cap_add": ["SYS_ADMIN"]},
        {"image": "x", "pid": "host"},
        {"image": "x", "ports": [{"target": 80, "published": "80"}]},
        {"image": "x", "volumes": [{"type": "bind", "source": "/var/run/docker.sock", "target": "/s"}]},
        {"image": "x", "volumes": [{"type": "bind", "source": "/etc", "target": "/etc"}]},
        {"image": "x", "security_opt": ["seccomp=unconfined"]},
    ],
)
def test_compose_policy_rejects(service):
    with pytest.raises(HelperOpError):
        validate_compose({"services": {"web": service}}, service="web", allowed_roots=["/opt/codeon/apps/demo/releases/r"])


def test_compose_policy_allows_app_bind_mount_and_requires_service():
    ok = {"services": {"web": {"image": "x", "volumes": [{"type": "bind", "source": "/opt/codeon/apps/demo/shared/storage", "target": "/d"}]}}}
    validate_compose(ok, service="web", allowed_roots=["/opt/codeon/apps/demo/shared"])
    with pytest.raises(HelperOpError):
        validate_compose(ok, service="api", allowed_roots=[])


def test_compose_rewrite_publishes_only_web_on_loopback_and_pins_volumes():
    config = {"services": {"web": {"image": "w"}, "db": {"image": "postgres", "volumes": [{"type": "volume", "source": "data", "target": "/var"}]}},
              "volumes": {"data": {}}}
    out = rewrite_compose(config, app="demo", release=release_id(), slot="green", service="web", host_port=21000,
                          container_port=8000, env_file="/opt/codeon/apps/demo/config/x.docker.env")
    assert out["services"]["web"]["ports"] == [{"target": 8000, "published": "21000", "host_ip": "127.0.0.1", "protocol": "tcp"}]
    assert "ports" not in out["services"]["db"]
    assert out["volumes"]["data"]["name"] == "codeon-demo-data"  # shared across blue/green, never re-created
    assert all("no-new-privileges:true" in s["security_opt"] for s in out["services"].values())


# ------------------------------------------------------ command runner
def test_command_runner_timeout_kills_process():
    result = CommandRunner(default_env=None).run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=1)
    assert result.timed_out and not result.ok


def test_command_runner_bounds_output():
    lines = []
    script = "import sys\nfor i in range(5000): print('x' * 100)"
    result = CommandRunner().run([sys.executable, "-c", script], timeout=30, on_line=lines.append, max_output_bytes=10_000,
                                 env=None)
    assert result.ok and result.truncated and len(lines) < 120 and len(result.tail) == 50


def test_command_runner_never_uses_a_shell():
    result = CommandRunner().run([sys.executable, "-c", "import sys; print(sys.argv[1:])", "$(id); rm -rf /"],
                                 timeout=10, capture=True, env=None)
    assert "$(id); rm -rf /" in result.output


def test_capabilities_reflect_real_readiness(env):
    caps = env.helper.call("capabilities", {})
    assert caps["docker"] is True and caps["docker_version"] == "27.3.1"
    assert caps["podman"] is True and caps["podman_version"] == "4.9.3"
    env.fake.missing_tools = {"newuidmap"}
    assert env.helper.call("capabilities", {})["podman"] is False  # installed but not usable rootless


def test_runtime_detector_prefers_helper_view(env):
    from codeon_agent.runtime.detection import RuntimeDetector

    detector = RuntimeDetector(which=lambda b: None, helper=env.helper)
    result = detector.detect(force=True)
    assert result["docker"] == {"available": True, "version": "27.3.1"}
    assert result["podman"]["available"] is True and result["podman"]["rootless"] is True
