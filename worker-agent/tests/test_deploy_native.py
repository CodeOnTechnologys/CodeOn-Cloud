"""Native deployment pipeline: real helper code, real files, real HTTP health
checks against real sockets; only systemd/nginx/git are simulated."""

from __future__ import annotations

import socket

import pytest

from codeon_agent.deploy.models import RollbackPayload

from .deploy_helpers import Env, payload


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.fake.shutdown()


def _serving(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def test_successful_native_deploy(env):
    spec = payload()
    outcome = env.native.deploy(spec, env.ctx(spec.secrets.values()))
    assert outcome.succeeded, outcome.error
    assert env.client.stages == ["validating", "cloning", "building", "deploying", "starting", "health_checking", "switching_traffic"]
    r = outcome.result
    assert r["health"]["passed"] and r["health"]["http_status"] == 200
    assert r["commit_sha"] == "a" * 40 and r["slot"] == "blue" and r["routing"] == "nginx"
    # Upstream points at the blue port; current points at the release.
    upstream = env.path("/etc/nginx/codeon/upstreams/demo.conf").read_text()
    assert f"127.0.0.1:{r['port']}" in upstream
    assert env.path("/opt/codeon/apps/demo/current").read_text().endswith(spec.release_id)
    # Layout and persistent dirs exist; env file is not in the release dir.
    for d in ("releases", "shared/storage", "shared/uploads", "shared/logs", "config"):
        assert env.path(f"/opt/codeon/apps/demo/{d}").is_dir()
    env_file = env.path(f"/opt/codeon/apps/demo/config/{spec.release_id}.env").read_text()
    assert 'DATABASE_PASSWORD="s3cret-value-123"' in env_file
    assert _serving(r["port"])


def test_unit_runs_as_app_user_with_sandbox(env):
    spec = payload()
    env.native.deploy(spec, env.ctx())
    unit = env.path("/etc/systemd/system/codeon-app-demo-blue.service").read_text()
    assert "User=codeon-app-demo" in unit and "NoNewPrivileges=yes" in unit and "ProtectSystem=strict" in unit
    assert "MemoryMax=256M" in unit
    assert 'ExecStart=/bin/sh -c "gunicorn -b 127.0.0.1:$$PORT app:app"' in unit
    builds = [a for a in env.fake.argv_log if a[0] == "systemd-run" and "/bin/sh" in a]
    assert builds and all("--uid=codeon-app-demo" in a for a in builds)
    assert all("--property=NoNewPrivileges=yes" in a for a in builds)


def test_blue_green_switch_keeps_old_release_until_new_is_healthy(env):
    first = env.native.deploy(payload(), env.ctx()).result
    blue_port = first["port"]
    observed = {}
    original = env.native.health_check

    def spy(app, health, instance, ctx):
        observed["old_serving_during_check"] = _serving(blue_port)
        observed["upstream_during_check"] = env.path("/etc/nginx/codeon/upstreams/demo.conf").read_text()
        return original(app, health, instance, ctx)

    env.native.health_check = spy
    second = env.native.deploy(payload(), env.ctx())
    assert second.succeeded and second.result["slot"] == "green"
    assert observed["old_serving_during_check"] is True
    assert f":{blue_port};" in observed["upstream_during_check"]  # traffic not yet switched
    assert f":{second.result['port']};" in env.path("/etc/nginx/codeon/upstreams/demo.conf").read_text()
    assert not _serving(blue_port)  # old slot stopped only after the switch
    assert second.result["previous_release_id"] == first["release_id"]


def test_failed_health_check_keeps_previous_release_serving(env):
    first = env.native.deploy(payload(), env.ctx()).result
    env.fake.unhealthy = True
    outcome = env.native.deploy(payload(), env.ctx())
    assert not outcome.succeeded
    assert outcome.result["failed_stage"] == "health_checking" and outcome.result["rolled_back"] is True
    assert "switching_traffic" not in env.client.stages[-3:]
    assert f":{first['port']};" in env.path("/etc/nginx/codeon/upstreams/demo.conf").read_text()
    assert _serving(first["port"])  # old release untouched
    assert not env.fake.units_active.get("codeon-app-demo-green.service")  # failed instance stopped
    assert env.states.load("demo").active_release == first["release_id"]


def test_nginx_rejection_restores_previous_routing(env):
    first = env.native.deploy(payload(), env.ctx()).result
    before = env.path("/etc/nginx/codeon/upstreams/demo.conf").read_text()
    env.fake.nginx_ok = False
    outcome = env.native.deploy(payload(), env.ctx())
    assert not outcome.succeeded and outcome.result["failed_stage"] == "switching_traffic"
    assert env.path("/etc/nginx/codeon/upstreams/demo.conf").read_text() == before
    assert _serving(first["port"])


def test_build_failure_starts_nothing(env):
    env.fake.fail_build_on = "pip install"
    outcome = env.native.deploy(payload(), env.ctx())
    assert not outcome.succeeded and outcome.result == {"failed_stage": "building", "rolled_back": False, "commit_sha": "a" * 40}
    assert "starting" not in env.client.stages
    assert not any(a[:2] == ["systemctl", "start"] for a in env.fake.argv_log)


def test_cancellation_before_start(env):
    env.client.cancel = True
    outcome = env.native.deploy(payload(), env.ctx())
    assert not outcome.succeeded and outcome.result["cancelled"] is True
    assert not any(a[:2] == ["systemctl", "start"] for a in env.fake.argv_log)


def test_build_timeout_fails_deployment(env):
    env.fake.build_delay = 0.3
    spec = payload()
    ctx = env.ctx(timeout=0)  # deadline already exceeded once building begins
    outcome = env.native.deploy(spec, ctx)
    assert not outcome.succeeded and "timeout" in outcome.error.lower()


def test_secrets_redacted_from_build_logs(env):
    env.fake.build_lines = ["connecting with password s3cret-value-123", "token ghp_" + "x" * 36]
    spec = payload()
    env.native.deploy(spec, env.ctx(spec.secrets.values()))
    assert "s3cret-value-123" not in env.client.log_text
    assert "ghp_" not in env.client.log_text
    assert "[REDACTED]" in env.client.log_text


def test_git_token_never_in_argv_and_removed(env):
    spec = payload(secrets={"env": {}, "git_token": "ghp_" + "t" * 36})
    assert env.native.deploy(spec, env.ctx(spec.secrets.values())).succeeded
    assert not any("ghp_" in arg for argv in env.fake.argv_log for arg in argv)
    assert any(arg.startswith("--setenv=GIT_ASKPASS=") for argv in env.fake.argv_log for arg in argv)
    assert not list(env.path("/opt/codeon/tmp").glob("git-*")) if env.path("/opt/codeon/tmp").exists() else True


def test_static_site_switches_current_without_a_service(env):
    def make_index(release_dir):
        (release_dir / "build").mkdir(exist_ok=True)
        (release_dir / "build" / "index.html").write_text("<h1>hi</h1>")

    env.fake.build_release_hook = make_index
    spec = payload(framework="react", run={"static": True, "start_command": ""}, build={"static_output_directory": "build"})
    outcome = env.native.deploy(spec, env.ctx())
    assert outcome.succeeded, outcome.error
    assert "starting" not in env.client.stages and "health_checking" in env.client.stages
    assert env.path("/opt/codeon/apps/demo/current").read_text().endswith(spec.release_id)
    assert not any(a[:2] == ["systemctl", "start"] for a in env.fake.argv_log)


def test_static_site_without_index_fails(env):
    spec = payload(framework="react", run={"static": True, "start_command": ""}, build={"static_output_directory": "build"})
    outcome = env.native.deploy(spec, env.ctx())
    assert not outcome.succeeded and "index.html" in outcome.error


def test_manual_rollback_restores_previous_release(env):
    first = env.native.deploy(payload(), env.ctx()).result
    env.native.deploy(payload(), env.ctx())
    rb = RollbackPayload(deployment_id=first["release_id"].replace("T", "0")[:0] or "00000000-0000-4000-8000-000000000001",
                         app="demo", method="native", target_release_id=first["release_id"], health=payload().health)
    outcome = env.native.rollback(rb, env.ctx())
    assert outcome.succeeded, outcome.error
    state = env.states.load("demo")
    assert state.active_release == first["release_id"]
    unit = env.path(f"/etc/systemd/system/codeon-app-demo-{state.active_slot}.service").read_text()
    assert f"CODEON_RELEASE={first['release_id']}" in unit
    assert _serving(state.slots[state.active_slot].port)


def test_rollback_to_missing_release_fails_safely(env):
    first = env.native.deploy(payload(), env.ctx()).result
    rb = RollbackPayload(deployment_id="00000000-0000-4000-8000-000000000002", app="demo", method="native",
                         target_release_id="20200101T000000-abcdef", health=payload().health)
    outcome = env.native.rollback(rb, env.ctx())
    assert not outcome.succeeded
    assert _serving(first["port"])


def test_cleanup_keeps_current_protected_and_newest(env):
    releases = [env.native.deploy(payload(), env.ctx()).result["release_id"] for _ in range(5)]
    from codeon_agent.deploy.models import CleanupPayload

    result = env.native.cleanup(CleanupPayload(app="demo", method="native", keep=2, protect_release_ids=[releases[0]]))
    remaining = sorted(d.name for d in env.path("/opt/codeon/apps/demo/releases").iterdir())
    assert releases[0] in remaining and releases[-1] in remaining and releases[-2] in remaining
    assert set(result["removed_release_ids"]) == {releases[1], releases[2]}
    assert env.path("/opt/codeon/apps/demo/shared/storage").is_dir()  # persistent data untouched


def test_app_actions(env):
    env.native.deploy(payload(), env.ctx())
    from codeon_agent.deploy.models import AppActionPayload

    action = AppActionPayload(app="demo", method="native")
    assert env.native.app_action(action, "stop")["running"] is False
    assert env.native.app_action(action, "start")["running"] is True


def test_missing_tools_fail_validation(env):
    env.fake.missing_tools = {"systemd-run"}
    outcome = env.native.deploy(payload(), env.ctx())
    assert not outcome.succeeded and outcome.result["failed_stage"] == "validating" and "systemd-run" in outcome.error
