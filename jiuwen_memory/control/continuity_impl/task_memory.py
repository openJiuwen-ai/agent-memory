"""Authorized read projection of one registered task and its saved records."""

from collections import defaultdict
from datetime import UTC
from time import monotonic

from jiuwen_memory.common.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    TaskMemoryBudgetError,
    ValidationError,
)
from jiuwen_memory.common.type_def.continuity import (
    MemoryRef,
    TaskMemoryRecord,
    TaskMemorySnapshot,
    TaskSummary,
)

_MAX_REFERENCES = 1000
_MAX_CONTENT_BYTES = 4 * 1024 * 1024
_READ_SECONDS = 8


def summarize_task(task: dict) -> TaskSummary:
    return TaskSummary(
        task["task_id"], task.get("title", ""), task.get("description", ""), task["state"],
    )


def active_task_background(task: dict):
    """Iterate independent links and links belonging to committed builds."""
    current = task.get("committed_derivations", {})
    for item in task.get("background", ()):
        operation = item.get("derivation_event")
        if not operation or current.get(operation) == item.get("derivation_build"):
            yield item


def parse_task_reference(value: object) -> MemoryRef | None:
    if not isinstance(value, dict):
        return None
    try:
        ref = MemoryRef.parse(value)
    except (KeyError, TypeError, ValueError, ValidationError):
        return None
    if not isinstance(ref.unit_id, str) or not isinstance(ref.content_digest, str):
        return None
    if not all(isinstance(coordinate, str) for coordinate in vars(ref.scope).values()):
        return None
    return ref


def _covered_sources(repository, scope, task, records, outputs, readable):
    """Only a visible output of a committed build can cover its original source."""
    sources = defaultdict(set)
    for key, unit in records.items():
        operation = unit.system_metadata.get("continuity_operation_id")
        if operation:
            sources[operation].add(key)
    covered = set()
    for operation, keys in sources.items():
        try:
            receipt = repository.get(scope, "events", operation)
        except NotFoundError:
            continue
        if receipt.get("task_id") != task["task_id"] or receipt.get("status") != "committed":
            continue
        refs = outputs.get(operation, ())
        if not any(readable(key, ref) for key, ref in refs):
            continue
        output_keys = {key for key, _ in refs}
        source_refs = receipt.get("refs")
        if not isinstance(source_refs, list):
            continue
        for item in source_refs:
            ref = parse_task_reference(item)
            if ref is None:
                continue
            key = ref.key
            if key in keys and key not in output_keys and MemoryRef.of(records[key]) == ref:
                covered.add(key)
    return covered


def read_task_memory(repository, scope, task_id, read, *, record_key=None):
    task = repository.get(scope, "tasks", task_id)
    records = {}
    outputs = defaultdict(list)
    registered = set()
    checked = {}
    deadline = monotonic() + _READ_SECONDS
    count = size = 0

    def check_time():
        if monotonic() > deadline:
            raise TaskMemoryBudgetError("Task memory read timed out")

    def load(key, ref):
        nonlocal size
        signature = (key, ref.content_digest)
        if signature not in checked:
            check_time()
            try:
                unit = read(ref)
            except (NotFoundError, PermissionDeniedError, ConflictError):
                unit = None
            if unit is not None:
                size += len(unit.content.encode())
                if size > _MAX_CONTENT_BYTES:
                    raise TaskMemoryBudgetError("Task memory read budget exceeded")
            checked[signature] = unit
        return checked.get(signature)

    for item in active_task_background(task):
        check_time()
        operation = item.get("derivation_event")
        ref = parse_task_reference(item.get("ref"))
        if ref is None:
            continue
        count += 1
        if record_key is None and count > _MAX_REFERENCES:
            raise TaskMemoryBudgetError("Task contains too many records to read at once")
        key = ref.key
        registered.add((key, ref.content_digest))
        if operation:
            outputs[operation].append((key, ref))
        if (record_key is None or record_key == key) and key not in records:
            unit = load(key, ref)
            if unit is not None:
                records[key] = unit

    def readable(key, ref):
        if (key, ref.content_digest) not in registered:
            return False
        if record_key is not None:
            return load(key, ref) is not None
        unit = records.get(key)
        return unit is not None and MemoryRef.of(unit) == ref

    covered = _covered_sources(repository, scope, task, records, outputs, readable)
    check_time()
    return TaskMemorySnapshot(summarize_task(task), tuple(
        _record(key, unit) for key, unit in records.items() if key not in covered
    ))


def _record(key, unit):
    stamp = unit.temporal.t_ingest
    if stamp is not None:
        stamp = stamp.astimezone(UTC) if stamp.tzinfo else stamp.replace(tzinfo=UTC)
    connector = unit.system_metadata.get("continuity_connector")
    return TaskMemoryRecord(
        key, unit.content, connector if isinstance(connector, str) else "", stamp,
    )
