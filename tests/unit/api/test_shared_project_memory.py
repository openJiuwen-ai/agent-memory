"""Project-shared scope filters and rank-preserving merge."""

from __future__ import annotations

import pytest

from jiuwen_memory.api import (
    Scope,
    merge_ranked_results,
    shared_project_filters,
    shared_project_scope,
)
from jiuwen_memory.api.memory_api_impl.assembly import _supports_project_shared_memory
from jiuwen_memory.storage.capability import StoreCapability

pytestmark = pytest.mark.unit


def test_shared_project_scope_and_filters_keep_other_predicates():
    scope = Scope(org="local", space="project", user="member", agent="work", session="s1")
    filters = {
        "system_metadata.project": {"eq": "work"},
        "system_metadata.memory_class": {"ne": "team_memory"},
    }

    assert shared_project_scope(scope) == Scope(org="local", space="project")
    shared = shared_project_filters(filters, replace_project=True)
    assert shared["system_metadata.project"] == {"eq": ""}
    assert shared["system_metadata.memory_class"] == {"ne": "team_memory"}
    assert filters["system_metadata.project"] == {"eq": "work"}
    assert shared_project_filters(filters) is None
    assert shared_project_filters({"system_metadata.project": {"eq": ""}}) is not None
    assert shared_project_scope(Scope(org="local", space="project")) is None


def test_rank_merge_does_not_compare_cross_scope_scores():
    merged = merge_ranked_results(
        [
            [
                {"unit_id": "private-1", "score": 0.01},
                {"unit_id": "both", "score": 0.001},
            ],
            [
                {"unit_id": "shared-1", "score": 0.99},
                {"unit_id": "both", "score": 0.9},
            ],
        ],
        3,
        id_key="unit_id",
    )

    assert [item["unit_id"] for item in merged] == ["private-1", "shared-1", "both"]


class _CapabilityPort:
    def __init__(self, supported):
        self._supported = supported

    def capabilities(self):
        if self._supported:
            return frozenset({StoreCapability.PROJECT_SHARED_MEMORY})
        return frozenset()


class _CapabilityStorage:
    def __init__(self, *, markdown=True, shadow=True):
        self._markdown = _CapabilityPort(markdown)
        self._shadow = _CapabilityPort(shadow)

    @staticmethod
    def has_markdown():
        return True

    @staticmethod
    def has_shadow_index():
        return True

    def markdown(self):
        return self._markdown

    def shadow_index(self):
        return self._shadow


@pytest.mark.parametrize(
    ("document_mode", "markdown", "shadow", "expected"),
    [
        (True, True, True, True),
        (False, True, True, False),
        (True, False, True, False),
        (True, True, False, False),
    ],
)
def test_project_shared_memory_capability_requires_both_ports(
    document_mode, markdown, shadow, expected,
):
    storage = _CapabilityStorage(markdown=markdown, shadow=shadow)

    assert _supports_project_shared_memory(storage, document_mode) is expected
