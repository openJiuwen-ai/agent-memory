# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed EE bootstrap diagnostics before the application logger is installed."""

import runpy
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from jiuwen_memory.common.security.protection.protection_impl.semaphore_guard import (
    SemaphoreWorkloadGuard,
)
from jiuwen_memory.config.host_snapshot import HostSnapshots

pytestmark = pytest.mark.unit
_TOKEN = "fake-control-value"
_KEY = "fake-gateway-value"
_PRIVATE = "private-configuration"
_BODY = "private-response-body"


@pytest.fixture(scope="module", name="entry")
def ee_entry():
    path = Path(__file__).resolve().parents[3] / "docker/jiuwenswarm-ee/serve.py"
    return runpy.run_path(str(path))


@pytest.fixture(name="ee")
def configured_entry(entry, monkeypatch):
    logger = entry["control_logger"]
    previous_level = logger.level
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setattr(logger, "propagate", True)
    monkeypatch.setenv("AGENT_RUNTIME_URL", "http://runtime")
    monkeypatch.setenv("AGENT_MEMORY_CONTROL_TOKEN", _TOKEN)
    monkeypatch.setenv("JIUWEN_MEMORY_API_KEY", _KEY)
    try:
        yield entry
    finally:
        logger.setLevel(previous_level)


@pytest.fixture(name="host")
def waiting_host():
    return SimpleNamespace(server=None, good=None, applied=0, stopping=False, status=lambda: {})


@pytest.fixture(name="cold_host")
def saved_snapshot_host(tmp_path):
    def build(host, config):
        if config.get("rerank_enabled") is False:
            raise RuntimeError(_PRIVATE)
        host.bind_deployment_guard(SemaphoreWorkloadGuard())
        host.bind_deployment_limiter(Mock(bucket_defaults=lambda: None))
        host.bind(Mock(), SimpleNamespace(tasks=0))
        return Mock()

    def create():
        return HostSnapshots(
            tmp_path, "pod", "uid", build,
            base_embedder=dict(provider="hashing", model="hashing", dimension=64),
        )

    create().apply_host_snapshot(17, "previous", {})
    return create()


def _snapshot(**config):
    return dict(release_revision=18, snapshot_hash=_BODY, pod_uid="uid", desired_config=config)


def _response(code, body=None):
    request = httpx.Request("POST", f"http://runtime/{_PRIVATE}")
    return httpx.Response(code, request=request, json=body if body is not None else _BODY)


def _poll(ee, monkeypatch, host, replies):
    intervals = []
    stopped = SimpleNamespace(
        is_set=lambda: host.stopping or len(intervals) >= len(replies),
        wait=intervals.append,
        monotonic=lambda: len(intervals),
    )
    monkeypatch.setitem(ee["reconcile"].__globals__, "time", stopped)
    client = SimpleNamespace(post=Mock(side_effect=replies))
    monkeypatch.setattr(httpx, "Client", Mock(return_value=nullcontext(client)))
    ee["_configure_control_logging"]()
    ee["reconcile"](host, _TOKEN, stopped)
    return intervals


def _lines(capsys):
    output = capsys.readouterr().err
    for secret in (_TOKEN, _KEY, _PRIVATE, _BODY):
        assert secret not in output
    assert "Traceback" not in output
    return output.splitlines()


def test_waiting_is_visible_once_before_application_logging(ee, host, monkeypatch, capsys):
    ee["_configure_control_logging"]()
    assert not ee["control_logger"].propagate
    assert _poll(ee, monkeypatch, host, [_response(503)] * 3) == [1, 1, 1]
    line, = _lines(capsys)
    assert "INFO" in line and "HTTP 503" in line and "first configuration" in line
    assert ":8137 is not open" in line and host.server is None


def test_reconcile_logs_only_changed_failures_and_resets_after_success(
    ee, host, monkeypatch, capsys,
):
    offline = httpx.ConnectError(f"{_TOKEN} {_KEY} {_PRIVATE}")
    replies = [_response(403)] * 2 + [offline] * 2
    replies.extend([_response(502), _response(200, {}), _response(502)])
    _poll(ee, monkeypatch, host, replies)
    denied, network, upstream, repeated = _lines(capsys)
    assert "WARNING" in denied and "HTTP 403" in denied and "Pod identity" in denied
    assert "WARNING" in network and "ConnectError" in network
    assert "WARNING" in upstream and "HTTP 502" in upstream and repeated == upstream


def test_remote_activation_logs_only_first_applied_revision(ee, cold_host, monkeypatch, capsys):
    replies = [
        _response(200, _snapshot(api_key=_PRIVATE)),
        _response(200, _snapshot()),
        _response(200, dict(_snapshot(), release_revision=19)),
        _response(503),
    ]
    assert _poll(ee, monkeypatch, cold_host, replies) == [1, 30, 30, 30]
    failed, ready, unavailable = _lines(capsys)
    assert "WARNING" in failed and "ValueError" in failed
    assert "INFO" in ready and "release_revision=18" in ready and ":8137" in ready
    assert cold_host.applied == 19
    assert "INFO" in unavailable and "HTTP 503" in unavailable and "not open" not in unavailable


def test_empty_200_responses_restore_lkg_without_reporting_outage(
    ee, cold_host, monkeypatch, capsys,
):
    replies = [_response(200, {})] * 17
    assert _poll(ee, monkeypatch, cold_host, replies) == [1] * 15 + [30, 30]
    assert cold_host.applied == 17
    restored, = _lines(capsys)
    assert "Runtime unavailable" not in restored
    assert "INFO" in restored and "Timed out waiting for a configuration snapshot" in restored
    assert "Restored local LKG release_revision=17" in restored and "Opening :8137" in restored


def test_local_recovery_deduplicates_failures_independently(ee, cold_host, monkeypatch, capsys):
    restore = cold_host.restore_last_good

    def retry_restore():
        if cold_host.restore_last_good.call_count < 3:
            raise RuntimeError(_PRIVATE)
        return restore()

    monkeypatch.setattr(cold_host, "restore_last_good", Mock(side_effect=retry_restore))
    replies = [httpx.ConnectError(_TOKEN)] * 22
    assert _poll(ee, monkeypatch, cold_host, replies) == [1] * 21 + [30]
    offline, failed, ready = _lines(capsys)
    assert "ConnectError" in offline
    assert "WARNING" in failed and "RuntimeError" in failed and "LKG" in failed
    assert "INFO" in ready and "LKG" in ready and "release_revision=17" in ready
    assert ":8137" in ready


def test_shutdown_during_restore_omits_opening_log(ee, cold_host, monkeypatch, capsys):
    build = cold_host.build

    def stop_during_build(host, config):
        host.stop_admission()
        return build(host, config)

    cold_host.build = stop_during_build
    _poll(ee, monkeypatch, cold_host, [httpx.ConnectError(_TOKEN)] * 16)
    assert cold_host.stopping and cold_host.applied == 17
    assert "Opening :8137" not in "\n".join(_lines(capsys))


def test_continuous_503_reports_active_state_once_after_restore(ee, cold_host, monkeypatch, capsys):
    _poll(ee, monkeypatch, cold_host, [_response(503)] * 18)
    waiting, restored, active = _lines(capsys)
    assert "HTTP 503" in waiting and ":8137 is not open" in waiting
    assert "LKG" in restored and "release_revision=17" in restored
    assert "HTTP 503" in active and "Keeping the active configuration" in active


def test_push_wins_before_local_restore(ee, cold_host, monkeypatch, capsys):
    restore = cold_host.restore_last_good
    with ThreadPoolExecutor(1) as pool:
        def restore_after_push():
            pool.submit(ee["_apply_remote_snapshot"], cold_host, _snapshot()).result(timeout=3)
            return restore()

        monkeypatch.setattr(cold_host, "restore_last_good", restore_after_push)
        _poll(ee, monkeypatch, cold_host, [httpx.ConnectError(_TOKEN)] * 16)
    assert restore() is False
    offline, ready = _lines(capsys)
    assert "ConnectError" in offline and "release_revision=18" in ready
    assert "LKG" not in ready and "Opening :8137" in ready


def test_only_one_concurrent_remote_publication_announces_startup(
    ee, cold_host, monkeypatch, capsys,
):
    ee["_configure_control_logging"]()
    apply = cold_host.apply_host_snapshot
    both_ready = Barrier(2, timeout=3)

    def concurrent_apply(*args, **kwargs):
        both_ready.wait()
        return apply(*args, **kwargs)

    monkeypatch.setattr(cold_host, "apply_host_snapshot", concurrent_apply)
    with ThreadPoolExecutor(2) as pool:
        calls = [
            pool.submit(ee["_apply_remote_snapshot"], cold_host, _snapshot()) for _ in range(2)
        ]
        assert all(call.result(timeout=5)["apply_state"] == "synced" for call in calls)
    ready, = _lines(capsys)
    assert "release_revision=18" in ready and "Opening :8137" in ready


def test_remote_assembly_failure_announces_local_revision(ee, cold_host, monkeypatch, capsys):
    reply = _response(200, _snapshot(rerank_enabled=False))
    _poll(ee, monkeypatch, cold_host, [reply, reply])
    assert cold_host.status()["apply_state"] == "apply_failed"
    ready, = _lines(capsys)
    assert "INFO" in ready and "LKG" in ready and "release_revision=17" in ready
    assert "Remote configuration failed" in ready
    assert "Timed out" not in ready and "First configuration" not in ready
