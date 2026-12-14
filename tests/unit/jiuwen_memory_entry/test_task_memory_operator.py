"""Operator task-memory aggregation tolerates per-space authorization failures."""

from types import SimpleNamespace

import pytest

from jiuwen_memory.api import (
    PERSONAL_OPERATOR_VIEW,
    PermissionDeniedError,
    Role,
    Scope,
    TaskMemorySnapshot,
    TaskSummary,
    ValidationError,
)
from jiuwen_memory_entry.portal.task_memory import _catalog, read_task_memory

pytestmark = pytest.mark.unit


def test_operator_task_memory_skips_unreadable_spaces():
    allowed = Scope(org="local", space="allowed")
    denied = Scope(org="local", space="denied")
    security = SimpleNamespace(
        auth=SimpleNamespace(actor=Scope(org="local", user="operator")),
    )
    task = TaskSummary("a" * 64, "Visible task", "", "open")

    class CatalogAPI:
        @staticmethod
        def continuity_list_tasks(scope, *, security):
            if scope == denied:
                raise PermissionDeniedError("space is not readable")
            return (task,)

    result = _catalog(CatalogAPI(), [allowed, denied], {}, security)

    assert result["reason"] is None
    assert result["tasks"]["count"] == 1
    assert result["tasks"]["items"][0]["task_id"] == task.task_id


def test_operator_task_detail_reads_only_the_catalog_space():
    task = TaskSummary("a" * 64, "Visible task", "", "open")
    security = SimpleNamespace(
        auth=SimpleNamespace(
            actor=Scope(org="local", user="operator"),
            role=Role.ROOT,
        ),
        attributes={PERSONAL_OPERATOR_VIEW: "true"},
    )
    reads = []
    listings = []

    class API:
        @staticmethod
        def list_spaces(org, *, security, limit):
            listings.append((org, limit))
            return [
                SimpleNamespace(space="allowed"),
                SimpleNamespace(space="other"),
            ][:limit]

        @staticmethod
        def continuity_read_task_records(scope, task_id, *, security):
            reads.append((scope, task_id))
            return TaskMemorySnapshot(task, ())

    result = read_task_memory(
        API(), "task_memory_records", {"task_id": task.task_id, "space": "allowed"},
        security, None,
    )

    assert result["task"]["task_id"] == task.task_id
    assert reads == [(Scope(org="local", space="allowed"), task.task_id)]
    assert listings == []
    with pytest.raises(ValidationError, match="task space is required"):
        read_task_memory(
            API(), "task_memory_records", {"task_id": task.task_id}, security, None,
        )
    assert len(reads) == 1
