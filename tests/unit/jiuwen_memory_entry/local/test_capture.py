"""Capture: freeze a turn, write once, replay by status (F17 D8)."""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.api import (
    BatchWriteOutcome,
    BatchWriteResult,
    MemoryUnit,
    PermissionDeniedError,
    Scope,
    Segment,
)
from jiuwen_memory.common.errors import ConflictError, WriteIncompleteError
from jiuwen_memory_entry.local.hooks import (
    CaptureRequest,
    HookService,
    InstallPolicy,
)
from jiuwen_memory_entry.local.turns import TurnKey, TurnStore, scene_route
from tests.support.whitebox import private

pytestmark = pytest.mark.unit

SCOPE = Scope(org="local", space="p1")
KEY = TurnKey("codex-1", "p1", "s1", "t1")


def _identity_bind_collective(security, *_args):
    return security


class FakeApi:
    def __init__(self):
        self.adds = []
        self.write_metadata = []
        self.state = "open"
        self.fail = None
        self.deny_get = False
        self.receipt = None
        self.recovered = []

    def get(self, unit_id, scope, *, security, as_of=None):
        if self.deny_get:
            raise PermissionDeniedError("get")
        return None

    def continuity_task(self, scope, request, *, security):
        return {
            "state": self.state,
            "bindings": [
                {"binding_id": "b1", "active": True, "connector_id": "codex-1",
                 "context_id": "s1"}
            ],
        }

    def continuity_recover(self, scope, *, security, recovery=None):
        self.recovered.append(recovery)
        return {"status": "recovered"}

    def continuity_receipt_status(self, scope, task_id, binding_id, event_id):
        if isinstance(self.receipt, Exception):
            raise self.receipt
        return self.receipt

    def add(self, content, scope, *, security, continuity, system_metadata=None):
        self.adds.append((content, continuity))
        self.write_metadata.append(system_metadata)
        if self.fail is not None:
            raise self.fail
        unit = MemoryUnit(
            id=f"u{len(self.adds)}", scope=scope, segments=[Segment(content=content)]
        )
        return [unit]


def _service(
    tmp_path, api, *, capture="task", scene_backend=None, bind_collective=None,
    host="", classify_task_document=None, experience_enabled=False,
):
    store = TurnStore(tmp_path / "turns.db")
    policy = InstallPolicy(
        install_id="codex-1",
        connector_id="codex-1",
        capture=capture,
        fixed_project="p1",
        projects=("p1",),
        org="local",
        actor=Scope(org="local", agent="codex-1"),
        host=host,
    )
    return HookService(
        api, store, policy, scene_backend=scene_backend, bind_collective=bind_collective,
        classify_task_document=classify_task_document, experience_enabled=experience_enabled,
        write_captured_task_document=api.add if host == "jiuwenswarm" else None,
    ), store


def _pending(store, *, injected=("INJECTED",)):
    store.put_pending(KEY, "task-a", "b1", "user question", injected=injected)


def _capture(service, *, answer="the answer", prompt="user question"):
    return service.capture(
        None,
        CaptureRequest("s1", "t1", prompt, answer),
    )


def test_capture_writes_once_and_replays(tmp_path):
    api = FakeApi()
    service, store = _service(tmp_path, api)
    _pending(store)
    first = _capture(service)
    assert first.status == "committed", first.reason
    assert len(api.adds) == 1
    assert "INJECTED" not in api.adds[0][0]
    assert api.write_metadata == [None]
    second = _capture(service)
    assert second.status == "committed"
    assert len(api.adds) == 1, "replaying a committed turn must not write again"


class TaskApi(FakeApi):
    def __init__(self):
        super().__init__()
        self.tasks = {
            "task-a": {"state": "open", "revision": 1, "bindings": [{
                "binding_id": "b1", "active": True, "connector_id": KEY.connector,
                "context_id": KEY.host_session_id,
            }]},
            "task-b": {"state": "open", "revision": 0, "bindings": []},
        }
        self.mutations = []
        self.deny_unbind = ""
        self.deny_close = ""

    def continuity_task(self, scope, request, *, security):
        if request.operation == "find":
            matching_tasks = []
            for task_id, task in self.tasks.items():
                for binding in task["bindings"]:
                    if not binding["active"]:
                        continue
                    if binding["connector_id"] != request.connector_id:
                        continue
                    if binding["context_id"] != request.context_id:
                        continue
                    matching_tasks.append({"task_id": task_id})
                    break
            return {"tasks": matching_tasks}
        target = self.tasks[request.task_id]
        if request.operation != "get":
            assert request.expected_revision == target["revision"]
            if request.operation == "unbind" and request.task_id == self.deny_unbind:
                raise PermissionDeniedError("unbind")
            if request.operation == "close" and request.task_id == self.deny_close:
                raise PermissionDeniedError("close")
            self.mutations.append((request.operation, request.task_id))
            target["revision"] += 1
            if request.operation == "bind":
                target["bindings"].append({
                    "binding_id": f"binding-{len(self.mutations)}", "active": True,
                    "connector_id": request.connector_id, "context_id": request.context_id,
                })
            elif request.operation == "close":
                target["state"] = "closed"
            else:
                binding = next(
                    b for b in target["bindings"] if b["binding_id"] == request.binding_id
                )
                binding["active"] = False
        view = deepcopy(target)
        return view if request.operation == "get" else {"task": view}


def test_swarm_completion_writes_final_memory_before_close_and_replays(tmp_path):
    api = TaskApi()
    service, store = _service(tmp_path, api, host="jiuwenswarm")
    _pending(store)
    result = service.complete_swarm_task(None, "p1", "s1", "task-a", "t1", "用户确认任务已完成")
    assert result["status"] == "completion_pending"
    assert result["success"] is True
    assert result["message"] == "已提交完成，系统将在本轮对话结束后自动更新任务状态。"
    assert "state" not in result, "acceptance is a receipt, not an obsolete task-state snapshot"
    assert api.tasks["task-a"]["state"] == "open"
    assert store.get_pending(KEY).completion_reason == "用户确认任务已完成"
    original = api.continuity_task

    def task_request(scope, request, **kwargs):
        if request.operation == "close":
            assert len(api.adds) == 1
            assert "该任务已完成" in api.adds[0][0]
            assert request.binding_id == "b1"
        return original(scope, request, **kwargs)

    api.continuity_task = task_request
    assert _capture(service, answer="该任务已完成").status == "committed"
    assert api.tasks["task-a"]["state"] == "closed"
    assert _capture(service, answer="该任务已完成").status == "committed"
    assert len(api.adds) == 1
    assert api.mutations == [("close", "task-a")]
    store.close()


@pytest.mark.parametrize("target,session,turn", [
    ("task-b", "s1", "t1"), ("task-a", "other", "t1"), ("task-a", "s1", "other"),
])
def test_swarm_completion_requires_the_selected_turn(tmp_path, target, session, turn):
    api = TaskApi()
    service, store = _service(tmp_path, api)
    _pending(store)
    with pytest.raises(ConflictError):
        service.complete_swarm_task(None, "p1", session, target, turn, "done")
    assert not api.mutations
    store.close()


def test_swarm_completion_recovers_close_without_rewriting_final_memory(tmp_path):
    api = TaskApi()
    service, store = _service(tmp_path, api)
    _pending(store)
    service.complete_swarm_task(None, "p1", "s1", "task-a", "t1", "all deliverables done")
    original = api.continuity_task

    def unavailable(scope, request, **kwargs):
        if request.operation == "close":
            raise ConflictError("task", message="concurrent revision changed")
        return original(scope, request, **kwargs)

    api.continuity_task = unavailable
    result = _capture(service)
    assert result.status == "unconfirmed"
    assert api.tasks["task-a"]["state"] == "open"
    operation = store.get_operation(KEY)
    assert operation.status == "partial" and operation.request["task_completion"]
    api.receipt = SimpleNamespace(**operation.receipt)
    store.close()
    api.continuity_task = original
    resumed, store = _service(tmp_path, api)
    assert resumed.retry(None, operation.local_op_id).status == "committed"
    assert api.tasks["task-a"]["state"] == "closed"
    assert len(api.adds) == 1
    store.close()


@pytest.mark.parametrize("deny_read", [False, True])
def test_swarm_close_permission_denial_preserves_committed_memory_and_stops(
    tmp_path, deny_read,
):
    api = TaskApi()
    api.deny_close = "task-a"
    api.deny_get = deny_read
    api.receipt = SimpleNamespace(operation_id="kernel-op")
    service, store = _service(tmp_path, api, host="jiuwenswarm")
    _pending(store)
    service.complete_swarm_task(None, "p1", "s1", "task-a", "t1", "all deliverables done")

    result = _capture(service)
    operation = store.get_operation(KEY)

    assert result.status == "stopped"
    assert "final memory was saved" in result.reason
    assert bool(result.refs) is not deny_read
    assert result.operation_id == ("" if deny_read else "kernel-op")
    assert operation.status == "stopped"
    assert operation.request is None
    assert operation.receipt["status"] == "committed"
    assert operation.receipt["completion_status"] == "permission_denied"
    assert api.tasks["task-a"]["state"] == "open"
    assert len(api.adds) == 1
    assert api.mutations == []
    assert operation.receipt["operation_id"] == "kernel-op"

    replayed = _capture(service)
    assert replayed.status == "stopped"
    assert replayed.reason == result.reason
    assert bool(replayed.refs) is not deny_read
    assert replayed.operation_id == ("" if deny_read else "kernel-op")
    retried = service.retry(None, operation.local_op_id)
    assert retried.status == "stopped"
    assert retried.reason == result.reason
    assert bool(retried.refs) is not deny_read
    assert retried.operation_id == ("" if deny_read else "kernel-op")
    assert len(api.adds) == 1
    assert api.mutations == []

    if deny_read:
        api.deny_get = False
        readable_replay = _capture(service)
        assert readable_replay.status == "stopped"
        assert readable_replay.refs
        assert readable_replay.operation_id == "kernel-op"
    assert _capture(service, answer="different answer").status == "conflict"
    assert len(api.adds) == 1
    assert api.mutations == []
    store.close()


def test_swarm_cannot_switch_task_after_requesting_completion(tmp_path):
    api = TaskApi()
    service, store = _service(tmp_path, api)
    _pending(store)
    service.complete_swarm_task(None, "p1", "s1", "task-a", "t1", "done")
    with pytest.raises(ConflictError, match="completion is pending"):
        service.bind_swarm_task(None, "p1", "s1", "task-b", "t1")
    assert not api.mutations
    store.close()


def test_swarm_failed_final_memory_write_keeps_task_open(tmp_path):
    api = TaskApi()
    service, store = _service(tmp_path, api)
    _pending(store)
    service.complete_swarm_task(None, "p1", "s1", "task-a", "t1", "done")
    api.fail = RuntimeError("storage unavailable")
    assert _capture(service).status == "unconfirmed"
    assert api.tasks["task-a"]["state"] == "open"
    assert not api.mutations
    assert store.get_operation(KEY).request["task_completion"]
    store.close()


def test_swarm_switch_routes_current_turn_to_new_task_and_rebind_is_idempotent(tmp_path):
    api = TaskApi()
    service, store = _service(tmp_path, api)
    _pending(store)

    switched = service.bind_swarm_task(None, "p1", "s1", "task-b", "t1")
    repeated = service.bind_swarm_task(None, "p1", "s1", "task-b", "t1")

    assert switched["status"] == "switched"
    assert repeated["status"] == "already_bound"
    assert switched["binding_id"] == repeated["binding_id"]
    assert api.mutations == [("bind", "task-b"), ("unbind", "task-a")]
    assert not api.tasks["task-a"]["bindings"][0]["active"]
    receipt = _capture(service, answer="INJECTED updated progress")
    assert receipt.status == "committed", receipt.reason
    content, continuity = api.adds[0]
    assert continuity.task_id == "task-b"
    assert "INJECTED" not in content


def test_swarm_failed_switch_keeps_previous_task_and_pending_turn(tmp_path):
    api = TaskApi()
    api.deny_unbind = "task-a"
    service, store = _service(tmp_path, api)
    _pending(store)

    with pytest.raises(PermissionDeniedError):
        service.bind_swarm_task(None, KEY.project, KEY.host_session_id, "task-b", KEY.turn_id)

    assert api.tasks["task-a"]["bindings"][0]["active"]
    assert not api.tasks["task-b"]["bindings"][0]["active"]
    assert store.get_pending(KEY).task_id == "task-a"


def test_swarm_first_binding_can_capture_turn_without_prior_recall(tmp_path):
    api = TaskApi()
    api.tasks["task-a"]["bindings"].clear()
    service, _ = _service(tmp_path, api, host="jiuwenswarm")

    bound = service.bind_swarm_task(None, KEY.project, KEY.host_session_id, "task-b", KEY.turn_id)
    receipt = _capture(service)

    assert bound["status"] == "bound" and bound["turn_capture_assigned"]
    assert receipt.status == "committed", receipt.reason
    assert api.adds[0][1].binding_id == bound["binding_id"]


@pytest.mark.parametrize(
    ("model_result", "category"),
    [("long_term_memory\n", "long_term_memory"), ("user_profile", "daily_memory"),
     (None, "daily_memory")],
)
def test_swarm_task_document_metadata_survives_retry(tmp_path, model_result, category):
    api = FakeApi()
    calls = []

    def classify(content, scope, *, security):
        assert scope == SCOPE
        calls.append(content)
        if model_result is None:
            raise TimeoutError("model unavailable")
        return model_result

    service, store = _service(
        tmp_path, api, host="jiuwenswarm", classify_task_document=classify,
    )
    _pending(store)
    api.fail = RuntimeError("interrupted write")
    first = _capture(service, answer="INJECTED\nthe answer")
    assert first.status == "unconfirmed"
    assert store.get_operation_by_id(first.local_op_id).status == "unknown"
    expected = {"source_app": "jiuwenswarm", "project": "p1", "memory_class": category}
    assert store.get_operation_by_id(first.local_op_id).request["system_metadata"] == expected

    api.fail = None
    restarted, _ = _service(
        tmp_path, api, host="jiuwenswarm", classify_task_document=classify,
    )
    assert restarted.retry(None, first.local_op_id).status == "committed"
    assert api.write_metadata == [expected, expected]
    assert calls == ["user: user question\nassistant: the answer"]
    assert api.adds[0] == api.adds[1]


def test_same_turn_with_different_content_conflicts(tmp_path):
    api = FakeApi()
    service, store = _service(tmp_path, api)
    _pending(store)
    assert _capture(service).status == "committed"
    conflict = _capture(service, answer="a different answer")
    assert conflict.status == "conflict"
    assert len(api.adds) == 1


def test_unbound_turn_is_not_written(tmp_path):
    api = FakeApi()
    service, _ = _service(tmp_path, api)
    result = _capture(service)
    assert result.status == "not_written"
    assert api.adds == []


class OrdinaryApi(FakeApi):
    def __init__(self):
        super().__init__()
        self.bound = False
        self.batches = []

    def continuity_task(self, scope, request, *, security):
        if request.operation == "find":
            return {"tasks": [{"task_id": "task-a"}] if self.bound else []}
        return super().continuity_task(scope, request, security=security)

    def batch_add(self, items, scope, **kwargs):
        self.batches.append((items, scope, kwargs))
        if self.fail is not None:
            raise self.fail
        return BatchWriteResult([BatchWriteOutcome(i, item) for i, item in enumerate(items)])

    def supports_operation_receipt(self):
        return False


def test_capture_all_writes_unbound_turn_as_role_tagged_ordinary_memory(tmp_path):
    api = OrdinaryApi()
    service, store = _service(tmp_path, api, capture="all")
    service._bind_collective = _identity_bind_collective
    store.put_pending(KEY, "", "", "frozen question", injected=("INJECTED",))

    first = _capture(service, answer="INJECTED\nthe answer")
    assert first.status == "committed", first.reason
    assert _capture(service, answer="INJECTED\nthe answer").status == "committed"
    assert _capture(service, answer="changed").status == "conflict"
    assert api.adds == []
    [(items, scope, options)] = api.batches
    assert scope == Scope(org="local", space="p1", agent="codex-1")
    assert [item.content for item in items] == ["frozen question", "the answer"]
    assert [item.system_metadata["message_role"] for item in items] == ["user", "assistant"]
    assert options["system_metadata"] == {"infer": True}
    assert options["operation_id"] == first.event_id


def test_capture_all_writes_the_installation_source(tmp_path):
    api = OrdinaryApi()
    service, store = _service(tmp_path, api, capture="all", host="codex")
    service._bind_collective = _identity_bind_collective
    store.put_pending(KEY, "", "", "frozen question")

    result = _capture(service)

    assert result.status == "committed", result.reason
    [(_, _, options)] = api.batches
    assert options["system_metadata"] == {"infer": True, "source_app": "codex"}


def test_capture_all_rejects_after_unbound_session_joins_a_task(tmp_path):
    api = OrdinaryApi()
    service, store = _service(tmp_path, api, capture="all")
    store.put_pending(KEY, "", "", "frozen question")
    api.bound = True
    assert _capture(service).status == "rejected"
    assert api.batches == api.adds == []


def test_capture_all_does_not_replay_ordinary_write_without_receipt(tmp_path):
    api = OrdinaryApi()
    service, store = _service(tmp_path, api, capture="all")
    store.put_pending(KEY, "", "", "frozen question")
    api.fail = TimeoutError()
    first = _capture(service)
    assert first.status == "unconfirmed"
    restarted, _ = _service(tmp_path, api, capture="all")
    assert restarted.retry(None, first.local_op_id).status == "unconfirmed"
    assert len(api.batches) == 1


def test_capture_all_still_writes_bound_turn_as_task_event(tmp_path):
    api = OrdinaryApi()
    service, store = _service(tmp_path, api, capture="all")
    _pending(store)
    assert _capture(service).status == "committed"
    assert api.adds[0][1].task_id == "task-a"
    assert api.batches == []


def test_revoked_binding_is_rejected_before_writing(tmp_path):
    api = FakeApi()
    api.state = "closed"
    service, store = _service(tmp_path, api)
    _pending(store)
    result = _capture(service)
    assert result.status == "rejected"
    assert api.adds == []


def test_partial_write_is_retried_with_the_original_request(tmp_path):
    api = FakeApi()
    service, store = _service(tmp_path, api)
    _pending(store)
    api.fail = WriteIncompleteError(
        operation_id="op-key", status="partial", retry_action="retry_original_write"
    )
    first = _capture(service)
    assert first.status == "partial"
    api.fail = None
    second = _capture(service)
    assert second.status == "committed", second.reason
    assert len(api.adds) == 2
    assert api.adds[0][1].event_id == api.adds[1][1].event_id


def test_operation_store_failure_is_unconfirmed_not_not_written(tmp_path):
    api = FakeApi()
    service, store = _service(tmp_path, api)
    _pending(store)

    def locked(self, operation):
        raise sqlite3.OperationalError("database is locked")

    store.create_operation = locked.__get__(store, TurnStore)
    result = _capture(service)
    assert result.status == "unconfirmed"
    assert api.adds == []


def test_concurrent_captures_write_once(tmp_path):
    api = FakeApi()
    service, store = _service(tmp_path, api)
    _pending(store)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: _capture(service), range(2)))
    assert [item.status for item in results] == ["committed", "committed"]
    assert len(api.adds) == 1


def test_capture_survives_hook_restart(tmp_path):
    api = FakeApi()
    service, store = _service(tmp_path, api)
    _pending(store)
    service.capture(None, CaptureRequest("s1", "t1", "user question", "the answer"))
    restarted, _ = _service(tmp_path, api)
    replay = restarted.capture(None, CaptureRequest("s1", "t1", "user question", "the answer"))
    assert replay.status == "committed"
    assert len(api.adds) == 1


def test_committed_replay_hides_refs_without_read_permission(tmp_path):
    api = FakeApi()
    service, store = _service(tmp_path, api)
    _pending(store)
    first = _capture(service)
    assert first.refs
    api.deny_get = True
    replay = _capture(service)
    assert replay.status == "committed"
    assert replay.refs == [] and replay.operation_id == ""


def test_retry_advances_the_frozen_operation(tmp_path):
    api = FakeApi()
    service, store = _service(tmp_path, api)
    _pending(store)
    api.fail = WriteIncompleteError(
        operation_id="op-key", status="unknown", retry_action="recover_then_retry"
    )
    first = _capture(service)
    assert first.status == "unknown"
    api.fail = None
    retried = service.retry(None, first.local_op_id)
    assert retried.status == "committed", retried.reason


def test_retry_refuses_another_installs_operation(tmp_path):
    api = FakeApi()
    service, store = _service(tmp_path, api)
    _pending(store)
    first = _capture(service)
    other, _ = _service(tmp_path, FakeApi())
    other._policy = InstallPolicy(
        install_id="codex-2",
        connector_id="codex-2",
        capture="task",
        fixed_project="p1",
        projects=("p1",),
        org="local",
    )
    from jiuwen_memory.common.errors import ValidationError

    with pytest.raises(ValidationError):
        other.retry(None, first.local_op_id)


def _frozen_partial(tmp_path, api):
    service, store = _service(tmp_path, api)
    _pending(store)
    api.fail = WriteIncompleteError(
        operation_id="kernel-key", status="partial", retry_action="retry_original_write"
    )
    result = _capture(service)
    assert result.status == "partial"
    return service, result.local_op_id


def test_retry_uses_committed_receipt_without_writing(tmp_path):
    api = FakeApi()
    service, op_id = _frozen_partial(tmp_path, api)
    before = len(api.adds)
    api.receipt = SimpleNamespace(
        status="committed", operation_id="kernel-key",
        refs=[{"unit_id": "u1", "scope": {"org": "local", "space": "p1"}}], retry_action="",
    )
    result = service.retry(None, op_id)
    assert result.status == "committed"
    assert len(api.adds) == before, "a committed receipt must not be written again"
    assert result.refs and result.operation_id == "kernel-key"


def test_retry_reports_a_non_terminal_receipt_without_writing(tmp_path):
    api = FakeApi()
    service, op_id = _frozen_partial(tmp_path, api)
    before = len(api.adds)
    api.receipt = SimpleNamespace(status="unknown", operation_id="kernel-key", refs=[],
                                  retry_action="")
    result = service.retry(None, op_id)
    assert result.status == "unknown"
    assert len(api.adds) == before
    assert "no retry action" in result.reason


def test_retry_fails_closed_when_the_receipt_probe_errors(tmp_path):
    from jiuwen_memory.common.errors import ValidationError

    api = FakeApi()
    service, op_id = _frozen_partial(tmp_path, api)
    before = len(api.adds)
    api.receipt = RuntimeError("boom")
    with pytest.raises(ValidationError):
        service.retry(None, op_id)
    assert len(api.adds) == before, "a failed probe must not fall through to a write"


def test_operation_lock_is_shared_across_hook_services(tmp_path):
    api = FakeApi()
    first, store = _service(tmp_path, api)
    second, _ = _service(tmp_path, api)
    _pending(store)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda service: _capture(service), (first, second))
        )
    assert [item.status for item in results] == ["committed", "committed"]
    assert len(api.adds) == 1, "two HookService instances wrote the same turn twice"


def test_capture_replay_consults_the_receipt_before_writing(tmp_path):
    api = FakeApi()
    service, op_id = _frozen_partial(tmp_path, api)
    before = len(api.adds)
    api.receipt = SimpleNamespace(
        status="committed", operation_id="kernel-key",
        refs=[{"unit_id": "u1", "scope": {"org": "local", "space": "p1"}}], retry_action="",
    )
    result = _capture(service)
    assert result.status == "committed"
    assert len(api.adds) == before, "replay must not write after a committed receipt"


def test_capture_replay_fails_closed_when_the_receipt_probe_errors(tmp_path):
    api = FakeApi()
    service, _op_id = _frozen_partial(tmp_path, api)
    before = len(api.adds)
    api.receipt = RuntimeError("boom")
    result = _capture(service)
    assert result.status == "unconfirmed"
    assert len(api.adds) == before


def test_terminal_operation_releases_its_lock(tmp_path):
    from jiuwen_memory_entry.local import hooks

    api = FakeApi()
    service, store = _service(tmp_path, api)
    _pending(store)
    result = _capture(service)
    assert result.status == "committed"
    assert result.local_op_id not in hooks._OPERATION_LOCKS, (
        "terminal operations must not accumulate locks"
    )


def test_non_terminal_operation_keeps_its_lock(tmp_path):
    from jiuwen_memory_entry.local import hooks

    api = FakeApi()
    service, op_id = _frozen_partial(tmp_path, api)
    assert op_id in hooks._OPERATION_LOCKS, "a retryable operation must stay serialized"


def test_terminal_receipt_releases_the_lock(tmp_path):
    from jiuwen_memory_entry.local import hooks

    api = FakeApi()
    service, op_id = _frozen_partial(tmp_path, api)
    api.receipt = SimpleNamespace(status="expired", operation_id="k", refs=[],
                                  retry_action="")
    result = service.retry(None, op_id)
    assert result.status == "expired"
    assert op_id not in hooks._OPERATION_LOCKS


def test_non_terminal_receipt_hides_refs_without_read_permission(tmp_path):
    api = FakeApi()
    service, op_id = _frozen_partial(tmp_path, api)
    api.deny_get = True
    api.receipt = SimpleNamespace(
        status="partial", operation_id="kernel-key",
        refs=[{"unit_id": "u1", "scope": {"org": "local", "space": "p1"}}],
        retry_action="",
    )
    result = service.retry(None, op_id)
    assert result.status == "partial"
    assert result.refs == [], "refs must not be echoed after read permission is lost"
    assert result.operation_id == "", "operation_id must not be echoed either"


def test_non_terminal_receipt_echoes_refs_with_read_permission(tmp_path):
    api = FakeApi()
    service, op_id = _frozen_partial(tmp_path, api)
    refs = [{"unit_id": "u1", "scope": {"org": "local", "space": "p1"}}]
    api.receipt = SimpleNamespace(status="partial", operation_id="kernel-key", refs=refs,
                                  retry_action="")
    result = service.retry(None, op_id)
    assert result.refs == refs and result.operation_id == "kernel-key"


def test_stopped_record_releases_the_lock(tmp_path):
    from jiuwen_memory_entry.local import hooks

    api = FakeApi()
    service, op_id = _frozen_partial(tmp_path, api)
    # A stopped record whose request was already cleaned up stays stopped on retry.
    service._turns.update_operation(op_id, status="stopped", request=None)
    before = len(api.adds)
    hooks._operation_lock(op_id)
    result = service.retry(None, op_id)
    assert result.status == "stopped"
    assert result.reason == "operation was stopped"
    assert "final memory was saved" not in result.reason
    assert len(api.adds) == before
    assert op_id not in hooks._OPERATION_LOCKS, (
        "a stopped record is terminal for locking even though no CaptureResult says so"
    )


def test_partial_write_stopped_after_permission_loss_does_not_claim_commit(tmp_path):
    api = FakeApi()
    service, op_id = _frozen_partial(tmp_path, api)
    refs = [{"unit_id": "u1", "scope": {"org": "local", "space": "p1"}}]
    api.receipt = SimpleNamespace(
        status="partial", operation_id="kernel-key", refs=refs,
        retry_action="retry_original_write",
    )
    api.fail = PermissionDeniedError("write permission revoked")
    api.deny_get = True

    result = service.retry(None, op_id)
    operation = service._turns.get_operation_by_id(op_id)
    write_attempts = len(api.adds)

    assert result.status == "stopped"
    assert "final memory was saved" not in result.reason
    assert result.refs == [] and result.operation_id == ""
    assert operation.status == "stopped"
    assert operation.receipt["refs"] == refs

    replay = service.retry(None, op_id)
    assert replay.status == "stopped"
    assert replay.reason == result.reason
    assert len(api.adds) == write_attempts


def test_stop_without_prompt_uses_the_recall_user_text(tmp_path):
    api = FakeApi()
    service, store = _service(tmp_path, api)
    store.put_pending(KEY, "task-a", "b1", "the original question", injected=())
    result = service.capture(None, CaptureRequest("s1", "t1", "", "the answer"))
    assert result.status == "committed", result.reason
    assert "user: the original question" in api.adds[0][0]


def test_expired_pending_does_not_break_replay(tmp_path):
    api = FakeApi()
    service, store = _service(tmp_path, api)
    store.put_pending(KEY, "task-a", "b1", "user question", injected=())
    api.fail = WriteIncompleteError(
        operation_id="k", status="partial", retry_action="retry_original_write"
    )
    first = service.capture(None, CaptureRequest("s1", "t1", "user question", "answer"))
    assert first.status == "partial"
    store.delete_pending(KEY)
    api.fail = None
    replay = service.capture(None, CaptureRequest("s1", "t1", "user question", "answer"))
    assert replay.status == "committed", replay.reason


def test_purge_expired_removes_the_rows(tmp_path):
    now = [100.0]
    store = TurnStore(tmp_path / "turns.db", clock=lambda: now[0])
    store.put_pending(KEY, "t", "b", "secret text", ttl=10)
    now[0] = 200.0
    assert store.purge_expired() == 1
    rows = store._conn.execute("SELECT COUNT(*) FROM pending_turn").fetchone()[0]
    assert rows == 0


def test_committed_operation_id_is_stable(tmp_path):
    api = FakeApi()
    api.receipt = SimpleNamespace(
        status="committed", operation_id="kernel-key", refs=[], retry_action=""
    )
    service, store = _service(tmp_path, api)
    _pending(store)
    first = _capture(service)
    second = _capture(service)
    assert first.operation_id == second.operation_id == "kernel-key"
    stored = store.get_operation_by_id(first.local_op_id)
    assert stored.event_id == first.event_id and stored.event_id != "kernel-key"
    assert stored.receipt["operation_id"] == "kernel-key"
    assert stored.receipt["event_id"] == stored.event_id


def test_partial_retry_action_replays_the_original_write(tmp_path):
    api = FakeApi()
    service, op_id = _frozen_partial(tmp_path, api)
    api.fail = None
    api.receipt = SimpleNamespace(
        status="partial", operation_id="kernel-key", refs=[],
        retry_action="retry_original_write",
    )
    before = len(api.adds)
    result = service.retry(None, op_id)
    assert result.status == "committed", result.reason
    assert len(api.adds) == before + 1


def test_recover_then_retry_runs_recover_before_writing(tmp_path):
    api = FakeApi()
    service, op_id = _frozen_partial(tmp_path, api)
    api.fail = None
    api.receipt = SimpleNamespace(
        status="unknown", operation_id="kernel-key", refs=[],
        retry_action="recover_then_retry",
    )
    result = service.retry(None, op_id)
    assert result.status == "committed", result.reason


def test_permission_loss_stops_the_operation(tmp_path):
    api = FakeApi()
    service, op_id = _frozen_partial(tmp_path, api)
    api.receipt = SimpleNamespace(
        status="partial", operation_id="kernel-key", refs=[],
        retry_action="retry_original_write",
    )
    api.fail = PermissionDeniedError("write")
    result = service.retry(None, op_id)
    assert result.status == "stopped"
    assert service._turns.get_operation_by_id(op_id).status == "stopped"


def test_committed_retry_without_pending_still_matches_the_same_answer(tmp_path):
    api = FakeApi()
    service, store = _service(tmp_path, api)
    store.put_pending(KEY, "task-a", "b1", "the original question", injected=())
    first = service.capture(None, CaptureRequest("s1", "t1", "the original question", "answer"))
    assert first.status == "committed"
    store.delete_pending(KEY)
    retry = service.capture(None, CaptureRequest("s1", "t1", "", "answer"))
    assert retry.status == "committed", retry.reason
    different = service.capture(None, CaptureRequest("s1", "t1", "", "another answer"))
    assert different.status == "conflict"


class _SceneApi(OrdinaryApi):
    """OrdinaryApi plus the ``add`` form a Swarm team scene is written with."""

    def __init__(self):
        super().__init__()
        self.scene_adds = []

    def add(self, content, scope, *, security, operation_id, system_metadata):
        self.scene_adds.append((content, system_metadata))
        return [
            MemoryUnit(
                id=f"scene-u{len(self.scene_adds)}", scope=scope,
                segments=[Segment(content=content)],
            )
        ]


class _UnknownCollectiveSceneApi(_SceneApi):
    def __init__(self):
        super().__init__()
        self.receipt_calls = 0

    def supports_operation_receipt(self):
        return True

    def operation_receipt(self, *_args, **_kwargs):
        self.receipt_calls += 1
        return None

    def add(self, content, scope, *, security, operation_id, system_metadata):
        self.scene_adds.append((content, system_metadata))
        raise TimeoutError("response lost after dispatch")


TEAM_SCENE = {
    "name": "team", "project": "p1", "agent": "codex-1", "coordinates": {"team": "team-1"},
}


def test_scene_capture_after_store_reopen_and_retry_without_sources(tmp_path):
    from jiuwen_memory_entry.local.hosts import swarm_hook_scene as hook_scene

    api = _SceneApi()
    store = TurnStore(tmp_path / "turns.db")
    store.put_pending(KEY, "", "", "user question", injected=(), scene=TEAM_SCENE)
    store.close()
    service, reopened = _service(
        tmp_path, api, capture="all", scene_backend=hook_scene,
        bind_collective=_identity_bind_collective,
    )
    sources = [
        {"id": "user", "role": "user", "text": "user question"},
        {"id": "assistant", "role": "assistant", "text": "the answer"},
    ]

    first = service.capture(
        None, CaptureRequest("s1", "t1", "user question", "the answer", sources=sources)
    )
    assert first.status == "committed", first.reason
    assert api.scene_adds[0][1]["sources"] == sources

    reopened.delete_pending(KEY)
    other = {**TEAM_SCENE, "coordinates": {"team": "team-2"}}
    with pytest.raises(ConflictError):
        reopened.put_pending(KEY, "", "", "question", scene=other)
    with pytest.raises(ConflictError):
        service.capture(None, CaptureRequest(
            "s1", "t1", "user question", "the answer", scene_route=scene_route(other),
        ))
    replay = service.capture(None, CaptureRequest("s1", "t1", "user question", "the answer"))
    assert replay.status == "committed", "a retry that no longer carries sources is the same turn"
    assert len(api.scene_adds) == 1

    changed = service.capture(None, CaptureRequest("s1", "t1", "user question", "another answer"))
    assert changed.status == "conflict"
    assert len(api.scene_adds) == 1


def test_unknown_team_scene_write_skips_unavailable_kernel_receipt(tmp_path):
    from jiuwen_memory_entry.local.hosts import swarm_hook_scene as hook_scene

    api = _UnknownCollectiveSceneApi()
    service, store = _service(
        tmp_path, api, capture="all", scene_backend=hook_scene,
        bind_collective=_identity_bind_collective,
    )
    store.put_pending(KEY, "", "", "user question", injected=(), scene=TEAM_SCENE)
    sources = [
        {"id": "user", "role": "user", "text": "user question"},
        {"id": "assistant", "role": "assistant", "text": "the answer"},
    ]

    first = service.capture(
        None, CaptureRequest("s1", "t1", "user question", "the answer", sources=sources)
    )
    retried = service.retry(None, first.local_op_id)

    assert first.status == retried.status == "unconfirmed"
    assert "collective team writes do not produce" in retried.reason
    assert len(api.scene_adds) == 1, "an unknown team write must never be resent"
    assert api.receipt_calls == 0, "collective add has no readable operation receipt"


def _experience_turn():
    return CaptureRequest("s1", "t1", "", "answer", steps=[{"tool": "test", "result": "ok"}])


def test_disabled_experience_keeps_ordinary_capture_without_tool_submission(tmp_path):
    api = OrdinaryApi()
    api.add = Mock(side_effect=TimeoutError("result unknown"))
    service, store = _service(tmp_path, api, capture="all", host="codex")
    try:
        store.put_pending(KEY, "", "", "question")
        assert service.capture(None, _experience_turn()).status == "committed"
        assert len(api.batches) == 1
        api.add.assert_not_called()
        assert "experience_status" not in store.get_operation(KEY).receipt
    finally:
        store.close()


def test_recovery_after_disabling_experience_keeps_existing_dialogue(tmp_path):
    api = OrdinaryApi()
    api.add = Mock(side_effect=TimeoutError("result unknown"))
    service, store = _service(
        tmp_path, api, capture="all", host="codex", experience_enabled=True,
    )
    try:
        store.put_pending(KEY, "", "", "question")
        first = service.capture(None, _experience_turn())
        assert store.get_operation(KEY).status == "experience_pending"
    finally:
        store.close()

    service, store = _service(tmp_path, api, capture="all", host="codex")
    try:
        result = service.retry(None, first.local_op_id)
        assert result.status == "committed" and len(api.batches) == 1
        assert api.add.call_count == 1
        operation = store.get_operation(KEY)
        assert operation.receipt["experience_status"] == "stopped"
        assert operation.request is None
    finally:
        store.close()


def test_hook_preserves_installation_actor_and_source(tmp_path, request):
    api = OrdinaryApi()
    service, store = _service(
        tmp_path, api, capture="all", host="codex", experience_enabled=True,
    )
    request.addfinalizer(store.close)
    agent = private(service, "_policy").actor
    agent_security = SimpleNamespace(auth=SimpleNamespace(actor=agent, delegation_id=""))
    agent_scope = Scope(org="local", space="p1", agent=agent.agent)
    store.put_pending(KEY, "", "", "frozen question")
    api.add = Mock(return_value=[])
    for _ in range(2):
        assert service.capture(agent_security, _experience_turn()).status == "committed"
    (_, written_scope, options), = api.batches
    assert written_scope == agent_scope and options["security"] is agent_security
    api.add.assert_called_once()
    experience = api.add.call_args.kwargs
    assert experience["scope"] == agent_scope and experience["security"] is agent_security
    assert experience["system_metadata"]["source_app"] == "codex"
    assert experience["system_metadata"]["memory_type"] == "experience"


@pytest.mark.parametrize("committed_before_timeout", [False, True])
def test_experience_recovery_after_reopen_only_advances_unfinished_write(
    tmp_path, committed_before_timeout,
):
    from jiuwen_memory_entry.local.recovery import NON_TERMINAL
    from jiuwen_memory_entry.local.turns import captured_experiences

    api = OrdinaryApi()
    service, store = _service(
        tmp_path, api, capture="all", host="codex", experience_enabled=True,
    )
    store.put_pending(KEY, "", "", "question")
    api.add = Mock(side_effect=[TimeoutError("result unknown"), []])
    api.supports_operation_receipt = Mock(return_value=True)
    api.operation_receipt = Mock(return_value=Mock(units=[]) if committed_before_timeout else None)
    first = service.capture(None, _experience_turn())
    assert first.status == "committed" and "pending" in first.reason
    assert service.capture(None, _experience_turn()).status == "committed"
    assert len(api.batches) == api.add.call_count == 1
    write = api.add.call_args.kwargs
    assert write["scope"] == api.batches[0][1]
    assert not captured_experiences(tmp_path / "turns.db", "local", "p1")
    store.close()

    service, store = _service(
        tmp_path, api, capture="all", host="codex", experience_enabled=True,
    )
    try:
        pending, = store.list_operations(NON_TERMINAL)
        assert pending.receipt["status"] == "committed" and "payload" not in pending.request
        for _ in range(2):
            assert service.retry(None, pending.local_op_id).status == "committed"
        api.operation_receipt.assert_called_once_with(
            write["operation_id"], write["scope"], security=None,
        )
        assert len(api.batches) == 1
        assert api.add.call_count == (1 if committed_before_timeout else 2)
        assert api.add.call_args.kwargs == write and write["operation_id"] != pending.event_id
        assert store.get_operation(KEY).request is None
        assert not store.list_operations(NON_TERMINAL)
        assert captured_experiences(tmp_path / "turns.db", "local", "p1") == {
            ("s1", write["system_metadata"]["trajectory_id"]): False,
        }
        assert not captured_experiences(tmp_path / "turns.db", "other", "p1")
        assert not captured_experiences(tmp_path / "turns.db", "local", "other")
    finally:
        store.close()


@pytest.mark.parametrize(("error", "attempts", "status"), [
    (PermissionDeniedError("revoked"), 1, "stopped"), (TimeoutError("unavailable"), 3, "failed"),
])
def test_experience_recovery_stops_and_discards_request(tmp_path, error, attempts, status):
    api = OrdinaryApi()
    api.add = Mock(side_effect=error)
    service, store = _service(
        tmp_path, api, capture="all", host="codex", experience_enabled=True,
    )
    store.put_pending(KEY, "", "", "question")
    try:
        first = service.capture(None, _experience_turn())
        for _ in range(4):
            assert service.retry(None, first.local_op_id).status == "committed"
        assert len(api.batches) == 1 and api.add.call_count == attempts
        final = store.get_operation(KEY)
        assert final.status == "committed" and final.request is None
        assert final.receipt["experience_status"] == status
    finally:
        store.close()
