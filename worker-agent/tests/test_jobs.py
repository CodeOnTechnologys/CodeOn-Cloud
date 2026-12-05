from __future__ import annotations

import time

import pytest

from codeon_agent.jobs.dispatcher import JobDispatcher, JobRejected, ProcessedJobs
from codeon_agent.jobs.models import HealthCheckPayload
from codeon_agent.security import signing

from .conftest import make_envelope, sign_job


def _dispatcher(identity, tmp_path, handlers=None, clock=time.time):
    handlers = handlers or {
        "report_agent_status": lambda p: {"ok": True},
        "collect_metrics": lambda p: {"sample": {}},
        "runtime_detection": lambda p: {},
        "health_check": lambda p: {"healthy": True},
    }
    return JobDispatcher(identity, handlers, ProcessedJobs(tmp_path / "processed.json"), clock=clock)


def test_valid_job_executes(identity, cp_key, tmp_path):
    d = _dispatcher(identity, tmp_path)
    env, payload = d.validate(sign_job(cp_key, make_envelope(identity)))
    outcome, dup = d.execute(env, payload)
    assert outcome.status == "succeeded" and outcome.result == {"ok": True} and not dup


def test_unsigned_or_forged_job_rejected(identity, cp_key, tmp_path):
    d = _dispatcher(identity, tmp_path)
    attacker = signing.generate_private_key()
    with pytest.raises(JobRejected, match="signature"):
        d.validate(sign_job(attacker, make_envelope(identity)))
    item = sign_job(cp_key, make_envelope(identity))
    item["envelope"]["payload"] = {"url": "http://evil"}
    with pytest.raises(JobRejected, match="signature"):
        d.validate(item)


def test_expired_job_rejected(identity, cp_key, tmp_path):
    d = _dispatcher(identity, tmp_path)
    now = int(time.time())
    with pytest.raises(JobRejected, match="expired") as exc:
        d.validate(sign_job(cp_key, make_envelope(identity, issued_at=now - 700, expires_at=now - 100)))
    assert exc.value.reportable


def test_job_for_other_agent_rejected(identity, cp_key, tmp_path):
    d = _dispatcher(identity, tmp_path)
    with pytest.raises(JobRejected, match="different agent"):
        d.validate(sign_job(cp_key, make_envelope(identity, agent_id="00000000-0000-4000-8000-000000000000")))


def test_unknown_job_type_rejected(identity, cp_key, tmp_path):
    """There is no shell/command job type; anything unlisted is refused."""
    d = _dispatcher(identity, tmp_path)
    with pytest.raises(JobRejected, match="not allowed"):
        d.validate(sign_job(cp_key, make_envelope(identity, job_type="run_command", payload={"cmd": "id"})))


def test_payload_validated(identity, cp_key, tmp_path):
    d = _dispatcher(identity, tmp_path)
    bad = make_envelope(identity, job_type="health_check", payload={"url": "http://169.254.169.254/latest/meta-data"})
    with pytest.raises(JobRejected, match="invalid payload"):
        d.validate(sign_job(cp_key, bad))
    extra = make_envelope(identity, job_type="collect_metrics", payload={"unexpected": 1})
    with pytest.raises(JobRejected, match="invalid payload"):
        d.validate(sign_job(cp_key, extra))


def test_duplicate_job_not_reexecuted_even_after_restart(identity, cp_key, tmp_path):
    calls = []

    def handler(p):
        calls.append(1)
        return {"n": len(calls)}

    item = sign_job(cp_key, make_envelope(identity))
    d1 = _dispatcher(identity, tmp_path, {"report_agent_status": handler})
    first, _ = d1.execute(*d1.validate(item))
    d2 = _dispatcher(identity, tmp_path, {"report_agent_status": handler})  # simulated restart
    second, dup = d2.execute(*d2.validate(item))
    assert dup and calls == [1] and second.result == first.result


def test_job_timeout(identity, cp_key, tmp_path):
    d = _dispatcher(identity, tmp_path, {"report_agent_status": lambda p: time.sleep(3) or {}})
    env, payload = d.validate(sign_job(cp_key, make_envelope(identity, timeout_seconds=1)))
    outcome, _ = d.execute(env, payload)
    assert outcome.status == "failed" and "timed out" in outcome.error
    d.shutdown()


def test_handler_errors_are_redacted(identity, cp_key, tmp_path):
    def boom(p):
        raise RuntimeError("failed with DB_PASSWORD=supersecret")

    d = _dispatcher(identity, tmp_path, {"report_agent_status": boom})
    outcome, _ = d.execute(*d.validate(sign_job(cp_key, make_envelope(identity))))
    assert outcome.status == "failed" and "supersecret" not in outcome.error


def test_processed_store_is_bounded(tmp_path):
    store = ProcessedJobs(tmp_path / "p.json", limit=3)
    for i in range(5):
        store.add(str(i), {"status": "succeeded"})
    assert store.get("0") is None and store.get("4") is not None


@pytest.mark.parametrize("url", ["http://10.0.0.5/", "http://example.com/", "file:///etc/passwd", "http://u:p@localhost/"])
def test_health_check_url_must_be_local(url):
    with pytest.raises(ValueError):
        HealthCheckPayload(url=url)
