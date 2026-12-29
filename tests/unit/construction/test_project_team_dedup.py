# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the filter used by both exact and similarity deduplication."""

from dataclasses import replace
from datetime import datetime

import pytest

from jiuwen_memory.common.type_def import LifecycleState, MemoryUnit, Segment, Temporal, memory_key
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.common.type_def.memory_filter import matches_memory_unit
from jiuwen_memory.construction.dedup_impl.project_team_dedup import (
    IndexedCollectiveDedup,
    ProjectTeamDedup,
)
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore

pytestmark = pytest.mark.unit
_DIARY = {"memory_class": "daily_memory", "project": "repo"}
_PRIVATE = {**_DIARY, "personal_daily": "true"}
_SHARED = {**_DIARY, "collective_destination": "project", "team": "team"}
_FACT = {"memory_class": "long_term_memory", "project": "repo"}
_PROFILE = {"memory_class": "user_profile"}


@pytest.mark.parametrize(("stored", "incoming", "matches"), [
    (_DIARY, _PRIVATE, False),
    (_PRIVATE, _DIARY, False),
    (_PRIVATE, _PRIVATE, True),
    ({**_PRIVATE, "project": "elsewhere"}, _PRIVATE, False),
    ({**_PRIVATE, "project": ""}, _PRIVATE, False),
    (_DIARY, _DIARY, True),  # Legacy diaries have no personal_daily key.
    (_SHARED, _DIARY, False),
    (_SHARED, _SHARED, True),
    (_PRIVATE, _SHARED, False),
    (_FACT, _FACT, True),
    (_PRIVATE, _FACT, False),
    (_PROFILE, _PROFILE, True),
    (_PRIVATE, _PROFILE, False),
])
def test_same_text_respects_diary_visibility(stored, incoming, matches):
    def unit(metadata):
        return MemoryUnit(segments=[Segment(content="same text")], system_metadata=dict(metadata))

    filters = ProjectTeamDedup.recall_filter(unit(incoming))
    assert matches_memory_unit(unit(stored), filters) is matches


def test_indexed_diary_identity_preserves_day_event_author_and_visibility():
    observed = datetime.fromisoformat("2026-12-29T23:59:00+08:00")
    candidate = MemoryUnit(
        segments=[Segment(content="approved")], temporal=Temporal(t_message=observed),
        system_metadata={**_SHARED, "author_principal": "user:alice", "author_agent": "a"},
    )
    key = IndexedCollectiveDedup.key
    same_day = Temporal(t_message=observed.replace(hour=10))
    assert key(candidate) == key(replace(candidate, temporal=same_day))
    assert key(candidate) != key(replace(candidate, temporal=Temporal(
        t_message=observed.replace(day=30),
    )))
    assert key(candidate) != key(replace(candidate, temporal=Temporal(
        t_message=observed, t_event=observed,
    )))
    for field in ("author_principal", "author_agent", "project", "team", "group"):
        metadata = {**candidate.system_metadata, field: "other"}
        assert key(candidate) != key(replace(candidate, system_metadata=metadata))


def test_indexed_dedup_rechecks_every_stored_part():
    kv = InMemoryKVStore()
    index = IndexedCollectiveDedup(kv)
    candidate = MemoryUnit(segments=[Segment(content="one two")], system_metadata=_SHARED)
    parts = [
        replace(candidate, id=text, segments=[Segment(content=text)]) for text in ("one", "two")
    ]
    for part in parts:
        kv.insert(part.scope, memory_key(part.id), dumps(part))
    key = index.key(candidate)
    assert index.lookup(candidate, key) == (False, None)
    assert index.remember(candidate, key, None, parts)
    assert IndexedCollectiveDedup(kv).lookup(candidate, key)[0]
    last = parts[-1]
    for changed in (
        replace(last, lifecycle=LifecycleState.ARCHIVED),
        replace(last, segments=[Segment(content="edited")]),
        replace(last, temporal=Temporal(t_invalid=datetime.fromisoformat("2000-01-01T00:00Z"))),
    ):
        kv.update(last.scope, memory_key(last.id), dumps(changed))
        assert not index.lookup(candidate, key)[0]
    kv.delete(last.scope, memory_key(last.id))
    assert not index.lookup(candidate, key)[0]
