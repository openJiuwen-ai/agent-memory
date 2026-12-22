"""Inherit the highest known level and evidence from sources in the same Scope."""

from __future__ import annotations

from typing import TYPE_CHECKING

from jiuwen_memory.common.security.basic_sec.privacy.metadata import (
    LEVEL_KEY,
    _evidence,
    _record_evidence,
)

if TYPE_CHECKING:
    from jiuwen_memory.common.security.write_sec.detection.policy import DictPrivacyManager, Level


def inherit_classification(
    policy: DictPrivacyManager, levels: dict[str, Level], unit, sources
) -> None:
    names = {
        source.system_metadata.get(LEVEL_KEY) for source in sources if source.scope == unit.scope
    }
    names.add(unit.system_metadata.get(LEVEL_KEY))
    unit.system_metadata[LEVEL_KEY] = policy.inherit_sensitivity(names & levels.keys())
    evidence = _evidence(unit.system_metadata)
    for source in sources:
        if source.scope == unit.scope:
            for key, values in _evidence(source.system_metadata).items():
                evidence[key].update(values)
    _record_evidence(unit.system_metadata, evidence)
