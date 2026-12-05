"""Metrics, runtime detection, logging and cross-platform behaviour.

These use the real psutil on whatever OS runs the tests (Windows in local
development, Linux in CI/production)."""

from __future__ import annotations

import importlib
import io
import json
import logging
import pkgutil
import time

import pytest

import codeon_agent
from codeon_agent.config import default_disk_path
from codeon_agent.logging_config import JsonFormatter, RedactFilter, ShippingBuffer
from codeon_agent.metrics.collector import MetricsCollector
from codeon_agent.metrics.network import NetworkRateTracker
from codeon_agent.runtime.detection import RuntimeDetector, parse_version
from codeon_agent.service.linux import sd_notify


def test_real_metric_sample_matches_backend_schema_ranges():
    collector = MetricsCollector(default_disk_path())
    time.sleep(0.2)
    s = collector.collect()
    assert 0 <= s["cpu_percent"] <= 100 and s["cpu_count"] >= 1
    assert s["memory_total_bytes"] > 0 and 0 <= s["memory_percent"] <= 100
    assert s["memory_used_bytes"] + s["memory_available_bytes"] == s["memory_total_bytes"]
    assert s["disk_total_bytes"] > 0 and s["disk_free_bytes"] <= s["disk_total_bytes"]
    assert s["net_bytes_sent_total"] >= 0 and s["net_sent_bytes_per_sec"] >= 0
    assert s["uptime_seconds"] > 0
    json.dumps(s)  # serializable


def test_system_info():
    info = MetricsCollector(default_disk_path()).system_info()
    assert info["os_name"] and info["hostname"] and info["python_version"].startswith("3.")
    assert isinstance(info["network_interfaces"], list)
    assert all(len(i["addresses"]) <= 16 for i in info["network_interfaces"])


def test_network_rate_handles_counter_reset(monkeypatch):
    from types import SimpleNamespace

    import codeon_agent.metrics.network as net

    values = iter([(1000, 2000), (3000, 6000), (10, 20)])
    monkeypatch.setattr(net.psutil, "net_io_counters", lambda: SimpleNamespace(**dict(zip(("bytes_sent", "bytes_recv"), next(values)))))
    t = iter([0.0, 2.0, 4.0])
    tracker = NetworkRateTracker(clock=lambda: next(t))
    tracker.collect()
    second = tracker.collect()
    assert second["net_sent_bytes_per_sec"] == 1000 and second["net_recv_bytes_per_sec"] == 2000
    third = tracker.collect()  # counters went backwards (reboot): no negative rate
    assert third["net_sent_bytes_per_sec"] == 0


def test_runtime_detection_uses_argv_without_shell():
    calls = []

    def runner(argv, timeout):
        calls.append(argv)
        if argv[0].endswith("node"):
            return 0, "v20.11.1"
        if argv[0].endswith("docker"):
            return 0, "27.3.1"
        return 1, ""

    which = {"node": "/usr/bin/node", "docker": "/usr/bin/docker"}.get
    result = RuntimeDetector(which=which, runner=runner).detect(force=True)
    assert result["runtimes"] == {"node": "20.11.1"}
    assert result["docker"] == {"available": True, "version": "27.3.1"}
    assert result["podman"]["available"] is False
    assert all(isinstance(a, list) for a in calls)


def test_docker_without_daemon_access_is_unavailable():
    det = RuntimeDetector(which=lambda b: "/usr/bin/docker" if b == "docker" else None, runner=lambda a, t: (1, "permission denied"))
    assert det.detect(force=True)["docker"]["available"] is False


def test_detection_is_cached():
    n = []
    det = RuntimeDetector(which=lambda b: None, runner=lambda a, t: (1, ""))
    det.which = lambda b: n.append(b) or None
    det.detect()
    det.detect()
    assert len(n) == len(set(n))  # second call served from cache


@pytest.mark.parametrize("text,expected", [("Python 3.12.3", "3.12.3"), ("nginx version: nginx/1.24.0", "1.24.0"), ("garbage", "")])
def test_parse_version(text, expected):
    assert parse_version(text) == expected


def test_logs_are_redacted_in_output_and_shipping_buffer():
    stream = io.StringIO()
    logger = logging.getLogger("codeon_agent.test_redaction")
    handler = logging.StreamHandler(stream)
    handler.addFilter(RedactFilter())
    handler.setFormatter(JsonFormatter())
    buffer = ShippingBuffer()
    buffer.addFilter(RedactFilter())
    logger.addHandler(handler)
    logger.addHandler(buffer)
    logger.setLevel(logging.INFO)
    try:
        token = "coe_" + "Z" * 43
        logger.info("enroll token %s and DB_PASSWORD=s3cret", token)
    finally:
        logger.removeHandler(handler)
        logger.removeHandler(buffer)
    out = stream.getvalue()
    assert token not in out and "s3cret" not in out
    shipped = buffer.take()
    assert shipped and token not in shipped[0]["message"] and "s3cret" not in shipped[0]["message"]
    json.loads(out.strip())  # valid JSON line


def test_shipping_buffer_is_bounded():
    buffer = ShippingBuffer(capacity=10)
    logger = logging.getLogger("codeon_agent.bounded")
    logger.addHandler(buffer)
    logger.setLevel(logging.INFO)
    try:
        for i in range(50):
            logger.info("line %d", i)
    finally:
        logger.removeHandler(buffer)
    assert len(buffer) == 10


def test_sd_notify_is_noop_without_systemd(monkeypatch):
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    assert sd_notify("READY=1") is False


def test_every_module_imports_on_this_platform():
    """Windows compatibility: no Linux-only import at module import time."""
    for module in pkgutil.walk_packages(codeon_agent.__path__, prefix="codeon_agent."):
        importlib.import_module(module.name)


def test_cli_version(capsys):
    from codeon_agent.main import main

    assert main(["version"]) == 0
    assert capsys.readouterr().out.strip() == codeon_agent.__version__


def test_cli_check_config_reports_invalid(tmp_path, capsys, monkeypatch):
    from codeon_agent.main import main

    cfg = tmp_path / "c.toml"
    cfg.write_text('control_plane_url = "http://remote.example"\n')
    assert main(["--config", str(cfg), "check-config"]) == 2
