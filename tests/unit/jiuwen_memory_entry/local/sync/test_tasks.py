"""Durable task identity, bounded execution, progress, and shutdown behavior."""

from contextlib import closing
from threading import Event, Thread
from time import monotonic

import pytest

from jiuwen_memory.api import ConflictError
from jiuwen_memory_entry.local.sync.plan import PlanChanged
from jiuwen_memory_entry.local.sync.tasks import SyncTaskError, SyncTaskManager, SyncTaskStore

pytestmark = pytest.mark.unit


def _finished(manager, task_id, install_id="i"):
    deadline = monotonic() + 3
    while monotonic() < deadline:
        task = manager.get(task_id, install_id)
        if task["state"] not in {"queued", "running"}:
            return task
        Event().wait(0.001)
    raise AssertionError("background task did not reach a terminal state")


def test_worker_stop_interrupts_sync_between_items_and_preserves_progress(tmp_path):
    stopping = Event()
    store = SyncTaskStore(tmp_path / "sync.db")

    def running(progress):
        progress(0, 3)
        stopping.set()
        progress(1, 3)
        pytest.fail("started another write after shutdown")

    key = "e" * 32
    with closing(SyncTaskManager(store, stopping=stopping.is_set)) as manager:
        manager.submit(key, "i", "p", running)
        task = _finished(manager, key)
        assert task.get("state") == "interrupted"
        assert task.get("progress") == {"phase": "interrupted", "completed": 1, "total": 3}


def test_store_replay_checks_both_install_and_plan(tmp_path):
    store = SyncTaskStore(tmp_path / "tasks.db")
    task, created = store.create("a" * 32, "i", "p")
    assert created and task["state"] == "queued"
    assert store.create("a" * 32, "i", "p")[1] is False
    assert store.existing("a" * 32, "i", "p") == task
    assert store.get("a" * 32, "other") is None
    for install_id, plan_id in (("i", "different"), ("other", "p")):
        with pytest.raises(SyncTaskError, match="already in use"):
            store.existing("a" * 32, install_id, plan_id)
        with pytest.raises(SyncTaskError, match="already in use"):
            store.create("a" * 32, install_id, plan_id)


def test_restart_interrupts_active_tasks_and_preserves_completed_results(tmp_path):
    path = tmp_path / "tasks.db"
    store = SyncTaskStore(path)
    for task_id in ("a" * 32, "b" * 32):
        store.create(task_id, task_id, "p")
    store.update_state("a" * 32, "running")
    store.update_state("b" * 32, "completed", result={"added": 2})
    restarted = SyncTaskStore(path)
    assert restarted.get("a" * 32, "a" * 32)["state"] == "interrupted"
    assert restarted.get("b" * 32, "b" * 32)["result"] == {"added": 2}


@pytest.mark.parametrize("result,state", [
    ({"added": 1}, "completed"),
    ({"failed": [["x", "write failed"]]}, "partial"),
    ({"unconfirmed": 1}, "partial"),
    ({"added": 0, "skipped": 0}, "completed"),
])
def test_manager_terminal_results(tmp_path, result, state):
    with closing(SyncTaskManager(SyncTaskStore(tmp_path / "tasks.db"))) as manager:
        manager.submit("a" * 32, "i", "p", lambda progress: result)
        task = _finished(manager, "a" * 32)
        assert task["state"] == state and task["result"] == result


@pytest.mark.parametrize("error,retryable,changed", [
    (ConflictError(message="source is busy"), True, False),
    (PlanChanged(added=["new"]), False, True),
    (RuntimeError("backend failed"), None, False),
])
def test_manager_preserves_retry_and_repreview_semantics(tmp_path, error, retryable, changed):
    def run(progress):
        raise error

    with closing(SyncTaskManager(SyncTaskStore(tmp_path / "tasks.db"))) as manager:
        manager.submit("a" * 32, "i", "p", run)
        task = _finished(manager, "a" * 32)
        assert task["state"] == "failed"
        assert task["error"] == type(error).__name__
        assert task["result"].get("retryable") is retryable
        assert task["result"].get("changed", False) is changed


def test_capacity_idempotency_and_pause_drain(tmp_path):
    entered = Event()
    second_entered = Event()
    release = Event()
    paused = Event()
    writes = []

    def run(progress):
        writes.append("once")
        if len(writes) == 2:
            second_entered.set()
        entered.set()
        assert release.wait(3)
        return {"added": 1}

    manager = SyncTaskManager(SyncTaskStore(tmp_path / "tasks.db"))
    shutdown = Thread(target=lambda: (manager.pause(), paused.set()))
    try:
        manager.submit("a" * 32, "i", "p", run)
        assert entered.wait(3)
        assert manager.get("a" * 32, "i")["state"] == "running"
        assert manager.get("a" * 32, "other") is None
        assert manager.active
        manager.submit("a" * 32, "i", "p", run)
        with pytest.raises(SyncTaskError, match="already active"):
            manager.submit("b" * 32, "i", "p", run)
        manager.submit("b" * 32, "j", "q", run)
        assert second_entered.wait(3)
        with pytest.raises(SyncTaskError, match="capacity"):
            manager.submit("c" * 32, "k", "r", run)
        shutdown.start()
        # Public submission probes only rejected admission; the callback cannot write.
        deadline = monotonic() + 3
        while monotonic() < deadline:
            try:
                manager.submit("c" * 32, "k", "r", run)
            except SyncTaskError as exc:
                if "restarting" in str(exc):
                    break
            Event().wait(0.001)
        else:
            pytest.fail("pause did not close admission")
        assert not paused.is_set(), "pause must wait for active workers before runtime release"
        release.set()
        shutdown.join(3)
        assert paused.is_set() and not manager.active
        assert writes == ["once", "once"]
        assert manager.get("a" * 32, "i")["state"] == "completed"
        manager.start()
        manager.submit("c" * 32, "k", "r", lambda progress: {})
        assert _finished(manager, "c" * 32, "k")["state"] == "completed"
    finally:
        release.set()
        if shutdown.ident is not None:
            shutdown.join(3)
        manager.close()


def test_progress_counts_actual_processed_sources_without_scaling(tmp_path):
    entered = Event()
    release = Event()

    def run(progress):
        # Ninety unchanged sources precede ten write candidates. This reports
        # processed sources, never nine completed writes out of ten.
        progress(90, 100)
        entered.set()
        assert release.wait(3)
        progress(100, 100)
        return {"added": 10, "skipped": 90}

    with closing(SyncTaskManager(SyncTaskStore(tmp_path / "tasks.db"))) as manager:
        try:
            manager.submit("a" * 32, "i", "p", run)
            assert entered.wait(3)
            assert manager.get("a" * 32, "i")["progress"] == {
                "phase": "processing_sources", "completed": 90, "total": 100,
            }
        finally:
            release.set()
        assert _finished(manager, "a" * 32)["progress"] == {
            "phase": "completed", "completed": 100, "total": 100,
        }
