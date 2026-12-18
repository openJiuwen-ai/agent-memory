"""Rebuild, generation switch, rollback and failure preservation."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.type_def import MemoryUnit, Segment
from jiuwen_memory.config.unified_memory_index import FULL_TEMPLATE, parse_unified_index_config
from jiuwen_memory.construction.unified_index.coordinator import UnifiedIndexCoordinator
from jiuwen_memory.construction.unified_index.planner import UnifiedIndexPlanner
from jiuwen_memory.control.unified_index.maintenance import UnifiedIndexMaintenance
from jiuwen_memory.storage.relation_index_impl.memory_relation_index import MemoryRelationIndex
from tests.unit.retrieval.unified_index_fixtures import scope

pytestmark = pytest.mark.unit


@dataclass
class _FakeDomain:
    units: list
    fail: bool = False

    def scopes(self):
        return [scope("a")]

    def should_write_document(self):
        return False

    def list(self, scope_obj, *, offset=0, limit=100):
        if self.fail:
            raise RuntimeError("scan failed")
        return SimpleNamespace(items=self.units[offset: offset + limit], count=len(self.units))


def _unit(unit_id: str) -> MemoryUnit:
    return MemoryUnit(
        id=unit_id, scope=scope("a"), segments=[Segment(content=f"记忆 {unit_id}")],
        entities=["实体"], system_metadata={},
    )


def _setup():
    config = parse_unified_index_config(FULL_TEMPLATE)
    index = MemoryRelationIndex()
    coordinator = UnifiedIndexCoordinator(index, UnifiedIndexPlanner(config), config)
    return config, index, coordinator


def test_estimate_rebuild_switches_and_rolls_back():
    config, index, coordinator = _setup()
    first = _unit("M1")
    coordinator.apply_units([first])
    old_generation = index.generation
    maintenance = UnifiedIndexMaintenance(coordinator)
    domain = _FakeDomain([first, _unit("M2")])
    estimate = maintenance.estimate(domain, batch_size=1)
    assert estimate["units"] == 2 and estimate["batches"] == 2
    report = maintenance.rebuild(domain, batch_size=1)
    assert report.status == "activated"
    assert report.generation != old_generation
    assert report.units == 2
    result = maintenance.rollback(old_generation)
    assert result.status == "rolled_back"
    assert index.generation == old_generation
    # Rollback does not remove the new generation; it remains available for repair.
    assert set(index.generations()) >= {old_generation, report.generation}


def test_failed_rebuild_keeps_active_generation():
    config, index, coordinator = _setup()
    coordinator.apply_units([_unit("M1")])
    active = index.generation
    maintenance = UnifiedIndexMaintenance(coordinator, )
    report = maintenance.rebuild(_FakeDomain([_unit("M1")], fail=True))
    assert report.status == "failed"
    assert "scan failed" in report.errors[0]
    assert index.generation == active
    latest = maintenance.rebuild(_FakeDomain([_unit("M1")], fail=True))
    assert latest.status == "failed"


def test_pending_index_failure_replays_without_failing_main_write():
    config, index, coordinator = _setup()

    class Flaky:
        def __init__(self, inner):
            self._inner = inner
            self.fail = True

        def apply(self, *args, **kwargs):
            if self.fail:
                raise RuntimeError("index down")
            return self._inner.apply(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    flaky = Flaky(index)
    coordinator._index = flaky  # noqa: SLF001
    coordinator.apply_units([_unit("M1")])
    assert len(coordinator.pending) == 1
    flaky.fail = False
    assert coordinator.replay() == 1
    assert not coordinator.pending
    assert coordinator.stats.replay == 1
    assert coordinator.stats.failed == 1


def test_maintenance_status_reports_pending_and_stats():
    config, index, coordinator = _setup()
    maintenance = UnifiedIndexMaintenance(coordinator)
    status = maintenance.status()
    assert status["pending"] == 0
    assert status["generation"]
    assert "applied" in status["stats"]
