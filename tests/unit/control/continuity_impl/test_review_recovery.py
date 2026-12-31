"""Crash recovery, association diagnostics and conditional evidence semantics."""

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import Mock

import pytest

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def.continuity import (
    ContinuityEvent,
    MemoryRef,
    RelationRecord,
    RoleViewQuery,
    TaskRequest,
)
from jiuwen_memory.control.continuity_impl.repository import ContinuityRepository
from jiuwen_memory.control.continuity_impl.service import ContinuityService
from jiuwen_memory.retrieval.role_view_impl.bounded import RoleViewBuilder
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore

pytestmark = pytest.mark.unit


def bound_event(service, scope, read):
    task = service.task(scope, TaskRequest("create", "create"), "owner", read)
    bound = service.task(
        scope,
        TaskRequest("bind", "bind", task["task_id"], 1, connector_id="wb", context_id="local"),
        "owner", read,
    )
    return ContinuityEvent(
        task["task_id"], bound["task"]["bindings"][0]["binding_id"], "event", "observation"
    )


def test_partial_receipt_recovers_after_task_commit_and_restart(setup, monkeypatch):
    service, scope, write, read, _, units = setup
    event = bound_event(service, scope, read)
    save = service.repository.save

    def fail_final_receipt(scope, kind, key, record):
        if kind == "events" and record["status"] == "committed":
            raise OSError("simulated crash before receipt commit")
        save(scope, kind, key, record)

    monkeypatch.setattr(service.repository, "save", fail_final_receipt)
    with pytest.raises(OSError):
        service.record(scope, event, "wb", read, write)
    assert service.repository.list(scope, "events")[0]["status"] == "partial"
    assert len(service.repository.get(scope, "tasks", event.task_id)["background"]) == 1
    service.repository.kv.close()
    # White-box fixture/fault injection; do not expose a production test API.
    # pylint: disable-next=protected-access
    reopened = SQLiteKVStore(service.repository.kv._fallback_db_path)
    try:
        restarted = ContinuityService(
            ContinuityRepository(reopened, single_writer=True), service.graph, RoleViewBuilder(),
            projector=service.projector,
        )
        result = restarted.record(scope, event, "wb", read, write)
        assert result["status"] == "committed"
        assert restarted.repository.list(scope, "events")[0]["status"] == "committed"
        assert len(restarted.repository.get(scope, "tasks", event.task_id)["background"]) == 1
        assert len(units) == 1, "retry must not write the original content again"
    finally:
        reopened.close()


def _event_lookup(units):
    def lookup(operation_id):
        return [
            unit for unit in units.values()
            if unit.system_metadata.get("continuity_operation_id") == operation_id
        ]

    return lookup


def test_retry_reconciles_a_written_body_after_unknown_receipt(setup):
    service, scope, write, read, _, units = setup
    event = bound_event(service, scope, read)

    def interrupted(content, metadata):
        write(content, metadata)
        raise RuntimeError("response lost after body commit")

    unknown = service.record(
        scope, event, "wb", read, interrupted, query_event=_event_lookup(units),
    )
    assert unknown["status"] == "unknown"
    assert unknown["refs"] == []
    assert len(units) == 1

    def unexpected_write(*_args):
        pytest.fail("recovery must not rewrite an existing body")

    recovered = service.record(
        scope, event, "wb", read, unexpected_write, query_event=_event_lookup(units),
    )
    assert recovered["status"] == "committed"
    assert len(units) == 1
    task = service.repository.get(scope, "tasks", event.task_id)
    assert len(task["background"]) == 1
    revision = task["revision"]
    assert service.record(
        scope, event, "wb", read, unexpected_write, query_event=_event_lookup(units),
    )["status"] == "committed"
    assert service.repository.get(scope, "tasks", event.task_id)["revision"] == revision


def test_retry_writes_once_when_exact_lookup_confirms_no_body(setup):
    service, scope, write, read, _, units = setup
    event = bound_event(service, scope, read)
    attempts = 0

    def fail_before_write(*_args):
        nonlocal attempts
        attempts += 1
        raise RuntimeError("write did not start")

    unknown = service.record(
        scope, event, "wb", read, fail_before_write, query_event=_event_lookup(units),
    )
    assert unknown["status"] == "unknown"
    assert attempts == 1

    committed = service.record(
        scope, event, "wb", read, write, query_event=_event_lookup(units),
    )
    assert committed["status"] == "committed"
    assert attempts == 1
    assert len(units) == 1
    assert len(service.repository.get(scope, "tasks", event.task_id)["background"]) == 1


def test_retry_does_not_rewrite_without_exact_confirmation(setup):
    service, scope, write, read, _, units = setup
    event = bound_event(service, scope, read)

    def interrupted(content, metadata):
        write(content, metadata)
        raise RuntimeError("response lost after body commit")

    service.record(scope, event, "wb", read, interrupted)
    unavailable = service.record(
        scope,
        event,
        "wb",
        read,
        lambda *_args: pytest.fail("unsupported lookup must not rewrite"),
    )
    assert unavailable["status"] == "unknown"
    assert unavailable["retry_action"] == "recovery_unavailable"

    def lookup_error(_operation_id):
        raise OSError("metadata store unavailable")

    transient = service.record(
        scope,
        event,
        "wb",
        read,
        lambda *_args: pytest.fail("failed lookup must not rewrite"),
        query_event=lookup_error,
    )
    assert transient["status"] == "unknown"
    assert transient["retry_action"] == "recover_then_retry"
    assert len(units) == 1


def test_retry_rejects_ambiguous_or_mismatched_body_without_writing(setup):
    service, scope, write, read, _, units = setup
    event = bound_event(service, scope, read)

    def interrupted(content, metadata):
        write(content, metadata)
        raise RuntimeError("response lost after body commit")

    service.record(scope, event, "wb", read, interrupted)
    unit = next(iter(units.values()))
    root_segment = unit.segments[0]
    root_segment.content = "different body"
    mismatch = service.record(
        scope,
        event,
        "wb",
        read,
        lambda *_args: pytest.fail("mismatched body must not be rewritten"),
        query_event=_event_lookup(units),
    )
    assert mismatch["status"] == "unknown"
    assert mismatch["retry_action"] == "recovery_conflict"

    root_segment.content = event.content
    write(event.content, unit.system_metadata)
    ambiguous = service.record(
        scope,
        event,
        "wb",
        read,
        lambda *_args: pytest.fail("ambiguous recovery must not write"),
        query_event=_event_lookup(units),
    )
    assert ambiguous["status"] == "unknown"
    assert ambiguous["retry_action"] == "recovery_conflict"


def test_concurrent_unknown_retries_commit_once(setup):
    service, scope, write, read, _, units = setup
    event = bound_event(service, scope, read)

    def interrupted(content, metadata):
        write(content, metadata)
        raise RuntimeError("response lost after body commit")

    service.record(scope, event, "wb", read, interrupted)
    barrier = threading.Barrier(2)

    def retry():
        barrier.wait()
        return service.record(
            scope,
            event,
            "wb",
            read,
            lambda *_args: pytest.fail("existing body must not be rewritten"),
            query_event=_event_lookup(units),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: retry(), range(2)))
    assert [result["status"] for result in results] == ["committed", "committed"]
    assert len(units) == 1
    assert len(service.repository.get(scope, "tasks", event.task_id)["background"]) == 1


@pytest.mark.parametrize("error,level", [(ValidationError("secret"), "warning"),
                                         (TypeError("secret"), "error")])
def test_association_failure_is_observable_and_event_stays_committed(
    setup, monkeypatch, error, level
):
    from jiuwen_memory.control.continuity_impl import service as module

    service, scope, write, read, _, units = setup
    logger = Mock()
    monkeypatch.setattr(module, "logger", logger)
    service.associator = Mock()
    service.associator.associate.side_effect = error
    event = bound_event(service, scope, read)
    result = service.record(scope, event, "wb", read, write)
    assert result["status"] == "committed"
    assert result["association_status"] == "partial"
    getattr(logger, level).assert_called_once_with(
        "continuity association incomplete; error_type=%s", type(error).__name__
    )
    service.associator.associate.side_effect = None
    service.associator.associate.return_value = []
    assert service.record(scope, event, "wb", read, write)["association_status"] == "committed"
    assert len(units) == 1


def view(service, scope, read, anchor):
    return service.view_builder.build(
        scope, RoleViewQuery(anchor=anchor), graph=service.graph, read=read,
        discover=lambda q, n: [], resolve_edge=lambda rid: service.resolve_edge(scope, rid, read),
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_conditional_support_is_direction_independent_and_revocable(setup, reverse):
    service, scope, write, read, _, _ = setup
    judgment = MemoryRef.of(write("pool is exhausted", {"continuity_kind": "judgment"})[0])
    evidence = MemoryRef.of(write("pool metrics")[0])
    relation = RelationRecord(
        "support", evidence, judgment, "supports", status="confirmed",
        evidence_refs=[evidence], conditions=["version=2", "load=100"],
    )
    service.relation(scope, relation, 0, read, write)
    anchor = judgment if reverse else evidence
    result = view(service, scope, read, anchor)
    item = result["judgments"][0]
    assert item["status"] == "supported_in_conditions"
    assert item["conditions"] == relation.conditions
    assert item["path_ids"]
    assert len(item["evidence_refs"]) == 2
    assert result["meta"]["completeness"] == "partial"
    assert result["meta"]["unchecked_scope"]
    service.relation(scope, replace(relation, status="revoked", revision=2), 1, read, write)
    assert view(service, scope, read, judgment)["judgments"][0]["status"] == "reported"


@pytest.mark.parametrize("kind,status,conditions", [
    ("supports", "candidate", ["v2"]),
    ("supports", "confirmed", []),
    ("verification_method_for", "confirmed", ["v2"]),
    ("verifies", "confirmed", ["v2"]),
])
def test_confirming_a_relation_does_not_automatically_confirm_a_judgment(
    setup, kind, status, conditions
):
    service, scope, write, read, _, _ = setup
    judgment = MemoryRef.of(write("hypothesis", {"continuity_kind": "judgment"})[0])
    evidence = MemoryRef.of(write("source")[0])
    service.relation(scope, RelationRecord(
        "r", evidence, judgment, kind, status=status,
        evidence_refs=[evidence], conditions=conditions,
    ), 0, read, write)
    assert view(service, scope, read, judgment)["judgments"][0]["status"] == "reported"


@pytest.mark.parametrize("resolution,expected", [("", "needs_review"), ("prefer_a", "refuted")])
def test_contradiction_takes_precedence_over_support(setup, resolution, expected):
    service, scope, write, read, _, _ = setup
    judgment = MemoryRef.of(write("hypothesis", {"continuity_kind": "judgment"})[0])
    evidence = MemoryRef.of(write("evidence")[0])
    for relation in [
        RelationRecord("support", evidence, judgment, "supports", status="confirmed",
                       evidence_refs=[evidence], conditions=["v2"]),
        RelationRecord("conflict", evidence, judgment, "contradicts", status="confirmed",
                       evidence_refs=[evidence], conditions=["v2"], resolution=resolution,
                       conflict_kind="factual", resolution_reason="reviewed",
                       resolution_origin="human" if resolution else ""),
    ]:
        service.relation(scope, relation, 0, read, write)
    assert view(service, scope, read, judgment)["judgments"][0]["status"] == expected
