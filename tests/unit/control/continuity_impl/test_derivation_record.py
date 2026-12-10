"""Exercise frozen derivation through record/recover, including crashes and retries."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from typing import Any, NamedTuple
from unittest.mock import Mock

import pytest

from jiuwen_memory.common.type_def import MemoryUnit, Segment
from jiuwen_memory.common.type_def.continuity import (
    ContinuityEvent,
    ContinuityRecovery,
    MemoryRef,
    TaskRequest,
)

pytestmark = pytest.mark.unit


class DerivationFixture(NamedTuple):
    service: Any
    scope: Any
    event: Any
    write: Any
    read: Any
    units: Any
    lookup: Any


def configure(setup, contents):
    service, scope, write, read, _, units = setup
    task = service.task(scope, TaskRequest("create", "create"), "owner", read)
    binding = service.task(scope, TaskRequest("bind", "bind", task["task_id"], 1,
                           connector_id="wb", context_id="session"), "owner", read)
    event = ContinuityEvent(task["task_id"], binding["task"]["bindings"][0]["binding_id"],
                            "event", "source")
    service.derivation_extractor = Mock()
    service.derivation_version = "extractor/model/1"
    service.derivation_extractor.extract.return_value = [
        MemoryUnit(id=str(i), scope=scope, segments=[Segment(content=text)])
        for i, text in enumerate(contents)
    ]

    def lookup(key):
        return [
            u for u in units.values()
            if u.system_metadata.get("continuity_output") == key
        ]

    return DerivationFixture(service, scope, event, write, read, units, lookup)


@pytest.mark.parametrize("contents", [[], ["one"], ["one", "two"], ["one", "one"]])
def test_record_freezes_and_replays_derivation(setup, contents):
    service, scope, event, write, read, units, lookup = configure(setup, contents)
    first = service.record(scope, event, "wb", read, write, query_output=lookup)
    assert first["status"] == first["derivation_status"] == "committed"
    assert len(first["derived"]) == len(set(contents))
    assert "build_plan" not in first, "private frozen content must not leak via receipt"
    service.derivation_extractor.extract.side_effect = AssertionError("must reuse plan")
    replay = service.record(scope, event, "wb", read, write, query_output=lookup)
    assert replay["derived"] == first["derived"]
    assert len(units) == 1 + len(set(contents))


def test_output_write_ack_loss_does_not_repeat_model_or_create(setup):
    service, scope, event, write, read, units, lookup = configure(setup, ["derived"])

    def interrupted(content, metadata):
        result = write(content, metadata)
        if metadata.get("continuity_output"):
            raise OSError("commit ack lost")
        return result

    first = service.record(scope, event, "wb", read, interrupted, query_output=lookup)
    assert first["status"] == "committed"
    assert first["derivation_status"] == "partial"
    outputs = [MemoryRef.of(u) for u in units.values()
               if u.system_metadata.get("continuity_output")]
    recovery = service.recover(scope, ContinuityRecovery(
        "derivation", first["operation_id"], outputs
    ), read)
    assert recovery["next_action"] == "retry_original_event"
    assert len(units) == 2
    replay = service.record(scope, event, "wb", read, write, query_output=lookup)
    assert replay["derivation_status"] == "committed"
    assert replay["derived"][0]["ref"] == asdict(outputs[0])
    service.derivation_extractor.extract.assert_called_once()
    assert len(units) == 2


@pytest.mark.parametrize("reuse", [False, True])
def test_task_memory_hides_only_sources_with_a_visible_derivation(setup, reuse):
    service, scope, event, write, read, units, lookup = configure(setup, ["derived"])
    if reuse:
        candidate, = write("derived")
        service.derivation_dedup = Mock()
        service.derivation_dedup.recall.return_value = [(candidate, 1)]

    receipt = service.record(scope, event, "wb", read, write, query_output=lookup)
    source = MemoryRef.parse(receipt["refs"][0])
    derived = MemoryRef.parse(receipt["derived"][0]["ref"])
    assert receipt["derived"][0]["action"] == ("reused" if reuse else "created")
    if reuse:
        assert not units[derived.unit_id].system_metadata

    service.derivation_extractor = None
    second = ContinuityEvent(event.task_id, event.binding_id, "second", "saved separately")
    service.record(scope, second, "wb", read, write)
    snapshot = service.repository.get(scope, "tasks", event.task_id)
    snapshot["background"].append({"ref": asdict(derived), "required": True})
    service.repository.save(scope, "tasks", event.task_id, snapshot)
    other = service.task(
        scope, TaskRequest("create", "other", background=[source]), "owner", read,
    )

    result = service.read_task_records(scope, event.task_id, read)
    assert [record.content for record in result.records] == ["derived", "saved separately"]
    assert [r.key for r in service.read_task_records(scope, other["task_id"], read).records] == [
        source.key,
    ]

    setup[4].add(derived.unit_id)
    result = service.read_task_records(scope, event.task_id, read)
    assert [record.content for record in result.records] == ["source", "saved separately"]


@pytest.mark.parametrize("reuse", [False, True])
def test_task_memory_switches_only_after_rebuild_commits(setup, reuse):
    service, scope, event, write, read, units, lookup = configure(setup, ["old output"])
    if reuse:
        candidate, = write("old output")
        service.derivation_dedup = Mock()
        service.derivation_dedup.recall.return_value = [(candidate, 1)]
    initial = service.record(scope, event, "wb", read, write, query_output=lookup)
    old = MemoryRef.parse(initial["derived"][0]["ref"])
    source = MemoryRef.parse(initial["refs"][0])
    service.derivation_version = "extractor/model/2"
    service.derivation_extractor.extract.return_value = [
        MemoryUnit(id="new", scope=scope, segments=[Segment(content="new output")]),
    ]

    def projection(key=None):
        return service.read_task_records(scope, event.task_id, read, record_key=key).records

    assert [record.key for record in projection()] == [old.key]

    def interrupted(*args):
        raise OSError("write unavailable")

    result = service.record(scope, event, "wb", read, interrupted, query_output=lookup)
    assert result["derivation_status"] == "partial"
    assert [record.key for record in projection()] == [old.key]
    assert [record.key for record in projection(old.key)] == [old.key]
    assert not projection(source.key)

    result = service.record(scope, event, "wb", read, write, query_output=lookup)
    new = MemoryRef.parse(result["derived"][0]["ref"])
    assert result["derivation_status"] == "committed"
    assert [record.key for record in projection()] == [new.key]
    assert [record.key for record in projection(new.key)] == [new.key]
    assert not projection(old.key)
    assert not projection(source.key)
    assert units[old.unit_id].content == "old output"
    stored = service.repository.get(scope, "tasks", event.task_id)
    assert [item["ref"] for item in stored["background"]] == [asdict(source), asdict(new)]
    task = service.task(scope, TaskRequest("get", task_id=event.task_id), "owner", read)
    assert [item["ref"] for item in task["background"]] == [asdict(source), asdict(new)]
    background = service.task_background(scope, event.task_id, read)
    assert [MemoryRef.of(unit) for unit in background["units"]] == [source, new]
    setup[4].add(new.unit_id)
    assert [record.key for record in projection()] == [source.key]
    assert [record.key for record in projection(source.key)] == [source.key]


def test_task_memory_skips_obsolete_links_and_bad_references(setup, monkeypatch):
    from jiuwen_memory.control.continuity_impl import task_memory

    service, scope, event, write, read, _, lookup = configure(setup, ["derived"])
    receipt = service.record(scope, event, "wb", read, write, query_output=lookup)
    output = MemoryRef.parse(receipt["derived"][0]["ref"])
    source = MemoryRef.parse(receipt["refs"][0])
    operation = receipt["operation_id"]
    repo = service.repository
    task = repo.get(scope, "tasks", event.task_id)
    task["background"].extend([
        {"derivation_event": operation, "derivation_build": "obsolete", "ref": asdict(output)},
        {"required": False},
        {"ref": {**asdict(output), "content_digest": "invalid"}},
        {"ref": {**asdict(output), "content_digest": list(output.content_digest)}},
    ])
    repo.save(scope, "tasks", event.task_id, task)
    saved = repo.get(scope, "events", operation)
    saved["refs"] = [None, {"unit_id": "incomplete"}, *saved["refs"]]
    repo.save(scope, "events", operation, saved)
    monkeypatch.setattr(task_memory, "_MAX_REFERENCES", 2)

    records = service.read_task_records(scope, event.task_id, read).records
    assert [item.key for item in records] == [output.key]
    result = service.read_task_records(scope, event.task_id, read, record_key=output.key)
    assert [item.key for item in result.records] == [output.key]
    assert not service.read_task_records(
        scope, event.task_id, read, record_key=source.key,
    ).records


@pytest.mark.parametrize("association", ["reused", "attached"])
def test_rebuild_preserves_another_current_association(setup, association):
    service, scope, event, write, read, _, lookup = configure(setup, ["retained"])
    candidate, = write("retained")
    service.derivation_dedup = Mock()
    service.derivation_dedup.recall.return_value = [(candidate, 1)]
    first = service.record(scope, event, "wb", read, write, query_output=lookup)
    retained = MemoryRef.parse(first["derived"][0]["ref"])

    if association == "attached":
        task = service.repository.get(scope, "tasks", event.task_id)
        service.task(
            scope, TaskRequest(
                "attach", "keep", event.task_id, task["revision"], background=[retained],
            ), "owner", read,
        )
    else:
        service.derivation_extractor.extract.return_value.append(candidate)
    service.derivation_version = "extractor/model/2"
    service.derivation_extractor.extract.return_value[0] = MemoryUnit(
        id="new", scope=scope, segments=[Segment(content="replacement")],
    )
    result = service.record(scope, event, "wb", read, write, query_output=lookup)
    assert result["derivation_status"] == "committed"
    records = service.read_task_records(scope, event.task_id, read).records
    assert sorted(record.content for record in records) == ["replacement", "retained"]
    assert service.read_task_records(scope, event.task_id, read, record_key=retained.key).records
    task = service.task(scope, TaskRequest("get", task_id=event.task_id), "owner", read)
    assert sum(item["ref"] == asdict(retained) for item in task["background"]) == 1
    background = service.task_background(scope, event.task_id, read)
    assert sum(MemoryRef.of(unit) == retained for unit in background["units"]) == 1


def test_two_events_share_one_required_background_record(setup):
    service, scope, event, write, read, _, lookup = configure(setup, ["shared"])
    candidate, = write("shared")
    ref = MemoryRef.of(candidate)
    service.derivation_dedup = Mock()
    service.derivation_dedup.recall.return_value = [(candidate, 1)]
    second = replace(event, event_id="second", content="another source")
    for incoming in (event, second):
        result = service.record(scope, incoming, "wb", read, write, query_output=lookup)
        assert result["derived"][0]["ref"] == asdict(ref)

    stored = service.repository.get(scope, "tasks", event.task_id)
    links = [item for item in stored["background"] if item["ref"] == asdict(ref)]
    assert len({item["derivation_event"] for item in links}) == 2
    service.task(
        scope, TaskRequest(
            "attach", "required", event.task_id, stored["revision"],
            background=[ref], required=True,
        ), "owner", read,
    )

    checked = Mock(wraps=read)
    task = service.task(scope, TaskRequest("get", task_id=event.task_id), "owner", checked)
    assert [item for item in task["background"] if item["ref"] == asdict(ref)] == [
        {"ref": asdict(ref), "required": True},
    ]
    assert sum(call.args == (ref,) for call in checked.call_args_list) == 1
    background = service.task_background(scope, event.task_id, read)
    assert [unit.id for unit in background["units"]].count(ref.unit_id) == 1
    assert background["required_ids"] == [ref.unit_id]

    setup[4].add(ref.unit_id)
    task = service.task(scope, TaskRequest("get", task_id=event.task_id), "owner", read)
    assert task["background_partial"] and len(task["background"]) == 2
    background = service.task_background(scope, event.task_id, read)
    assert not background["required_ids"]
    assert len(background["gaps"]) == 1 and background["gaps"][0]["blocking"]
    assert background["gaps"][0]["affected_item_ids"] == []


def test_stale_required_reference_does_not_promote_readable_version(setup):
    service, scope, _, read, _, units = setup
    original = MemoryUnit(id="shared", scope=scope, segments=[Segment(content="old")])
    current = replace(original, segments=[Segment(content="new")])
    units[current.id] = original
    task = service.task(
        scope, TaskRequest("create", "versions", background=[MemoryRef.of(original)]),
        "owner", read,
    )
    units[current.id] = current
    ref = MemoryRef.of(current)
    service.task(
        scope, TaskRequest(
            "attach", "new", task["task_id"], task["revision"], background=[ref], required=False,
        ), "owner", read,
    )

    visible = service.task(scope, TaskRequest("get", task_id=task["task_id"]), "owner", read)
    assert visible["background"] == [{"ref": asdict(ref), "required": False}]
    assert visible["background_partial"]
    background = service.task_background(scope, task["task_id"], read)
    assert background["units"] == [current] and not background["required_ids"]
    assert len(background["gaps"]) == 1 and background["gaps"][0]["blocking"]


def test_concurrent_record_retries_create_one_output(setup):
    service, scope, event, write, read, units, lookup = configure(setup, ["derived"])
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(
            lambda _: service.record(scope, event, "wb", read, write, query_output=lookup),
            range(4),
        ))
    assert all(r["derivation_status"] == "committed" for r in results)
    assert len(units) == 2
    service.derivation_extractor.extract.assert_called_once()
