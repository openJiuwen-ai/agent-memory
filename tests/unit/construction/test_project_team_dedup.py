# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the filter used by both exact and similarity deduplication."""

import pytest

from jiuwen_memory.common.type_def import MemoryUnit, Segment
from jiuwen_memory.common.type_def.memory_filter import matches_memory_unit
from jiuwen_memory.construction.dedup_impl.project_team_dedup import ProjectTeamDedup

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
