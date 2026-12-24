"""Scheduled sync retains synchronous writes and retries explicit rejections."""

import json
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from jiuwen_memory_entry.local import service as service_module
from jiuwen_memory_entry.local.home import MemoryHome

pytestmark = pytest.mark.unit


def test_scheduled_sync_extends_only_the_write_timeout(tmp_path, monkeypatch):
    home = MemoryHome(tmp_path)
    install = home.installs_dir / "codex-1"
    install.mkdir(parents=True)
    (install / "install.json").write_text(
        '{"sync": {"allowed": true, "interval": 60}}', encoding="utf-8",
    )
    (install / "token").write_text("test-token", encoding="utf-8")
    for pending in ("paused", "cleanup", "restore_failed"):
        suspended = home.installs_dir / pending
        suspended.mkdir()
        data = {"sync": {"allowed": True, "interval": 60}, "swarm_pending": pending}
        (suspended / "install.json").write_text(json.dumps(data), encoding="utf-8")
        (suspended / "token").write_text("revoked", encoding="utf-8")
    calls = []
    targets = []
    waits = iter([False, True])

    class Client:
        def __init__(self, discovery, token):
            pass

        @staticmethod
        def post(_path, payload, *, timeout=None):
            calls.append((payload, timeout))
            return 200, {"plan_id": "plan-1"}

    def thread(*, target, **_kwargs):
        targets.append(target)
        return SimpleNamespace(start=lambda: None)

    monkeypatch.setattr(service_module, "ServiceClient", Client)
    monkeypatch.setattr(service_module.discovery, "live_discovery", lambda _home: object())
    monkeypatch.setattr(service_module.threading, "Thread", thread)
    monkeypatch.setattr(
        service_module.threading, "Event",
        lambda: SimpleNamespace(wait=lambda _seconds: next(waits), is_set=lambda: False),
    )
    instance = SimpleNamespace(home=home, _sync_last={})
    service_module.LocalService._start_sync_scheduler(instance)  # pylint: disable=protected-access
    targets[0]()
    assert calls == [({"dry_run": True}, None), ({"plan_id": "plan-1"}, 120.0)]


@pytest.mark.parametrize("outcome", [200, 409, "timeout"])
def test_three_installs_do_not_lose_a_cycle_when_one_submission_is_rejected(
    tmp_path, monkeypatch, outcome,
):
    home = MemoryHome(tmp_path)
    for install_id in ("codex-1", "codex-2", "codex-3"):
        directory = home.installs_dir / install_id
        directory.mkdir(parents=True)
        (directory / "install.json").write_text(
            '{"sync": {"allowed": true, "interval": 60}}', encoding="utf-8",
        )
        (directory / "token").write_text(install_id, encoding="utf-8")
    attempts = {}
    targets = []
    tick_times = iter([1000.0, 1000.0, 1000.0, 1061.0, None])
    snapshots = []
    clock = SimpleNamespace(now=1000.0)
    instance = SimpleNamespace(home=home, _sync_last={})

    def wait(_seconds):
        snapshots.append(dict(attempts))
        next_tick = next(tick_times)
        if next_tick is None:
            return True
        clock.now = next_tick
        return False

    class Client:
        def __init__(self, discovery, token):
            self.install_id = token

        def post(self, path, payload, *, timeout=None):
            assert path == "/local/sync" and "task_id" not in payload
            if payload.get("dry_run"):
                return 200, {"plan_id": self.install_id}
            attempts[self.install_id] = attempts.get(self.install_id, 0) + 1
            if self.install_id == "codex-3" and attempts[self.install_id] == 1 and outcome != 200:
                if outcome == "timeout":
                    raise service_module.discovery.ServiceUnavailable("request timed out")
                return 409, {"error": "busy"}
            return 200, {"added": 1}

    monkeypatch.setattr(service_module, "ServiceClient", Client)
    monkeypatch.setattr(service_module.discovery, "live_discovery", lambda home: object())
    monkeypatch.setattr(service_module.time, "time", lambda: clock.now)
    monkeypatch.setattr(service_module, "threading", SimpleNamespace(
        Thread=lambda *, target, **kwargs: (
            targets.append(target) or SimpleNamespace(start=lambda: None)
        ),
        Event=lambda: SimpleNamespace(wait=wait, is_set=lambda: False),
    ))
    # Exercise scheduler wiring with a controlled clock and tick source while
    # preserving the HTTP submission boundary.
    service_module.LocalService._start_sync_scheduler(instance)  # pylint: disable=protected-access
    targets[0]()
    first_cycle = {"codex-1": 1, "codex-2": 1, "codex-3": 1 + int(outcome == 409)}
    next_cycle = {key: count + 1 for key, count in first_cycle.items()}
    assert snapshots == [
        {},
        dict.fromkeys(first_cycle, 1),
        first_cycle,
        first_cycle,
        next_cycle,
    ], "only explicit rejections retry within a cycle; every install runs again after 60s"
    assert attempts == next_cycle


@pytest.mark.parametrize("phase", ["preview", "write"])
@pytest.mark.parametrize("restart", [False, True])
def test_sync_scheduler_stops_after_in_flight_request(tmp_path, monkeypatch, phase, restart):
    # pylint: disable=protected-access
    home = MemoryHome(tmp_path)
    for install_id in ("codex-1", "codex-2"):
        install = home.installs_dir / install_id
        install.mkdir(parents=True)
        (install / "install.json").write_text(
            '{"sync": {"allowed": true, "interval": 60}}', encoding="utf-8",
        )
        (install / "token").write_text("test-token", encoding="utf-8")
    entered = threading.Event()
    release = threading.Event()
    new_requested = threading.Event()
    threads = []
    errors = []
    old_calls = []

    class SchedulerStop:
        def __init__(self):
            self.event = threading.Event()

        def wait(self, _timeout):
            return self.event.wait(0.01)

        def is_set(self):
            return self.event.is_set()

        def set(self):
            self.event.set()

    def make_thread(*, target, **kwargs):
        def run():
            try:
                target()
            except Exception as exc:  # noqa: BLE001 - assert worker failures in the test thread
                errors.append(exc)

        worker = threading.Thread(target=run, **kwargs)
        threads.append(worker)
        return worker

    class Client:
        def __init__(self, _discovery, _token):
            pass

        @staticmethod
        def post(_path, payload, *, timeout=None):
            current_phase = "preview" if payload.get("dry_run") else "write"
            if threading.current_thread() is threads[0]:
                old_calls.append(current_phase)
                if current_phase == phase:
                    entered.set()
                    if not release.wait(15.0):
                        raise TimeoutError("test did not release the blocked sync request")
            else:
                new_requested.set()
            return 200, {"plan_id": "plan-1"}

    monkeypatch.setattr(service_module, "ServiceClient", Client)
    monkeypatch.setattr(service_module.discovery, "live_discovery", lambda _home: object())
    monkeypatch.setattr(
        service_module, "threading", SimpleNamespace(Event=SchedulerStop, Thread=make_thread),
    )
    stopped = threading.Event()
    stopped.set()
    pending = []
    instance = SimpleNamespace(
        home=home, _sync_last={}, _stop=stopped, _swarm_generation="worker", _swarm_pending=pending
    )
    service_module.LocalService._start_sync_scheduler(instance)
    old_thread = threads[0]
    try:
        assert entered.wait(2.0), "old scheduler did not reach the blocked request"
        # The request cannot finish before release. Simulate only the expired join,
        # then restore the real join for the worker-exit assertion and cleanup.
        with patch.object(old_thread, "join", return_value=None) as blocked_join:
            service_module.LocalService._stop_sync_scheduler(instance)
            blocked_join.assert_called_once_with(timeout=5.0)
            assert pending == ["sync_scheduler"]
        assert old_thread.is_alive(), "request should remain blocked after bounded shutdown"
        if restart:
            service_module.LocalService._start_sync_scheduler(instance)
            assert new_requested.wait(2.0), "new scheduler did not issue a request"
        release.set()
        old_thread.join(timeout=1.0)
        assert not old_thread.is_alive(), "old scheduler survived the completed request"
        expected = ["preview"] if phase == "preview" else ["preview", "write"]
        assert old_calls == expected, "stopped scheduler issued another request"
        assert not errors, f"scheduler raised instead of exiting cleanly: {errors}"
    finally:
        release.set()
        service_module.LocalService._stop_sync_scheduler(instance)
        for worker in threads:
            worker.join(timeout=2.0)
