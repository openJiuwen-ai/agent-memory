"""Sensitivity and evidence must follow the same full-Scope boundary."""

from dataclasses import replace

import pytest

from jiuwen_memory.common.type_def import MemoryUnit, Scope

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("dimension", ["org", "user", "agent", "space", "session"])
def test_inherit_only_same_scope_sources(privacy, dimension):
    scope = Scope(org="org", user="alice", agent="assistant", space="group", session="s")
    derived = MemoryUnit(
        id="derived",
        scope=scope,
        system_metadata={"privacy_level": "S1", "privacy_rule_ids": ["original"]},
    )
    source = MemoryUnit(
        id="source",
        scope=scope,
        system_metadata={
            "privacy_level": "S2",
            "privacy_rule_ids": ["source", "original"],
            "privacy_categories": ["pii.email"],
        },
    )
    foreign = MemoryUnit(
        id="other",
        scope=replace(scope, **{dimension: "different"}),
        system_metadata={
            "privacy_level": "S3",
            "privacy_rule_ids": ["foreign"],
            "privacy_categories": ["credential.labeled"],
        },
    )
    privacy.inherit_classification(derived, [source, foreign])
    assert derived.system_metadata["privacy_level"] == "S2"
    assert derived.system_metadata["privacy_rule_ids"] == ["original", "source"]
    assert derived.system_metadata["privacy_categories"] == ["pii.email"]


def test_inheritance_preserves_higher_target_and_evidence_limit(privacy):
    scope = Scope(org="org", user="alice")
    derived = MemoryUnit(id="derived", scope=scope, system_metadata={"privacy_level": "S3"})
    source = MemoryUnit(
        id="source",
        scope=scope,
        system_metadata={
            "privacy_level": "S2",
            "privacy_rule_ids": [f"rule_{i:02}" for i in reversed(range(70))],
        },
    )
    privacy.inherit_classification(derived, [source])
    assert derived.system_metadata["privacy_level"] == "S3"
    assert derived.system_metadata["privacy_rule_ids"] == [f"rule_{i:02}" for i in range(64)]
