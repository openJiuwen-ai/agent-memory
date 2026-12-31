# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Per-scope progress and per-run file counts for experience consolidation."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime

from jiuwen_memory.common.errors import ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.experience import ATTR_HARMFUL, UtilityStore, attribution_event_key
from jiuwen_memory.common.type_def import MemoryUnit, Scope
from jiuwen_memory.common.type_def.memory import LifecycleState, MemoryTier
from jiuwen_memory.storage.kv import KVStore

PROGRESS_KEY = "/experience/consolidation/progress"
MERGE_PROGRESS_KEY = "/experience/consolidation/reviewed"
_SKILL_COUNTS: ContextVar[dict[str, int] | None] = ContextVar("skill_counts", default=None)


@contextmanager
def collect_skill_writes(counts: dict[str, int]) -> Iterator[None]:
    """Keep synchronous file receipts local to the current consolidation group."""
    token = _SKILL_COUNTS.set(counts)
    try:
        yield
    finally:
        _SKILL_COUNTS.reset(token)


def record_skill_created() -> None:
    counts = _SKILL_COUNTS.get()
    if counts is not None:
        counts["skills_created"] = counts.get("skills_created", 0) + 1


def record_skill_failure() -> None:
    """Only an exhausted generation attempt blocks progress, not a valid empty result."""
    counts = _SKILL_COUNTS.get()
    if counts is not None:
        counts["incomplete"] = 1


def is_consolidation_entry(unit: MemoryUnit) -> bool:
    """Exclude skills and run summaries from the new-experience trigger."""
    return (
        unit.system_metadata.get("memory_type") == "experience"
        and unit.lifecycle == LifecycleState.ACTIVE
        and unit.tier in (MemoryTier.SEMANTIC, MemoryTier.PROCEDURAL)
    )


@dataclass
class ConsolidationSnapshot:
    entry_ids: set[str] = field(default_factory=set)
    harmful_events: set[str] = field(default_factory=set)
    skill_ids: set[str] = field(default_factory=set)

    def has_new_inputs(self, known: ConsolidationSnapshot) -> bool:
        return bool(self.entry_ids - known.entry_ids or self.harmful_events - known.harmful_events)


@dataclass
class MergeProgress:
    """Only the model review is incremental. A failed round never advances the full snapshot."""

    scope: Scope
    known: set[str]
    reviewed: set[str] = field(default_factory=set)
    pending: list[list[str]] = field(default_factory=list)
    skill_ids: set[str] = field(default_factory=set)
    staged_skills: set[str] = field(default_factory=set)
    more_skills: bool = False
    resuming: bool = False
    committed: bool = False


_MERGE_PROGRESS: ContextVar[MergeProgress | None] = ContextVar("merge_progress", default=None)


def current_merge_progress(scope: Scope) -> MergeProgress | None:
    progress = _MERGE_PROGRESS.get()
    return progress if progress is not None and progress.scope == scope else None


def harmful_event_ids(utility: UtilityStore, scope: Scope) -> set[str]:
    """Snapshot the latest harmful attribution revisions before any work begins."""
    latest = {}
    for key, payload in utility.scan_events(scope):
        if key.kind != "attr":
            continue
        identity = (key.entry_id, key.author, key.trajectory_id)
        previous = latest.get(identity)
        if previous is None or key.revision > previous[0]:
            latest[identity] = (key.revision, payload.get("verdict"))
    return {
        attribution_event_key(entry_id, author, trajectory_id, revision)
        for (entry_id, author, trajectory_id), (revision, verdict) in latest.items()
        if verdict == ATTR_HARMFUL
    }


class ExperienceConsolidationProgress:
    """Store processed entry and harmful-event IDs under the full experience scope.

    Input IDs are captured before work begins. Saving never scans live storage,
    so an entry arriving during consolidation cannot be acknowledged by accident.
    A stale concurrent writer can cause a retry, but cannot acknowledge unseen IDs.
    """

    def __init__(self, kv: KVStore) -> None:
        self._kv = kv

    def load(self, scope: Scope) -> ConsolidationSnapshot:
        try:
            raw = self._kv.get(scope, PROGRESS_KEY)
        except NotFoundError:
            return ConsolidationSnapshot()
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise ValidationError("Invalid experience consolidation progress") from exc
        if not isinstance(payload, dict) or payload.get("version") not in (1, 2):
            raise ValidationError("Invalid experience consolidation progress")
        entries = payload.get("entry_ids")
        harmful = [] if payload["version"] == 1 else payload.get("harmful_events")
        skills = payload.get("skill_ids", [])
        for ids in (entries, harmful, skills):
            if not isinstance(ids, list) or any(not isinstance(i, str) or not i for i in ids):
                raise ValidationError("Invalid experience consolidation progress")
        return ConsolidationSnapshot(set(entries), set(harmful), set(skills))

    def load_merges(self, scope: Scope, known: ConsolidationSnapshot) -> MergeProgress:
        progress = MergeProgress(scope, known.entry_ids, skill_ids=known.skill_ids.copy())
        try:
            raw = self._kv.get(scope, MERGE_PROGRESS_KEY)
        except NotFoundError:
            return progress
        try:
            data = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise ValidationError("Invalid experience merge progress") from exc
        if not isinstance(data, dict) or data.get("version") != 1:
            raise ValidationError("Invalid experience merge progress")
        reviewed = data.get("reviewed")
        pending = data.get("pending")
        if not isinstance(pending, list):
            raise ValidationError("Invalid experience merge progress")
        skills = data.get("skill_ids", [])
        for ids in [reviewed, skills, *pending]:
            if not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids):
                raise ValidationError("Invalid experience merge progress")
        progress.reviewed.update(reviewed)
        progress.skill_ids.update(skills)
        progress.pending = pending
        progress.resuming = True
        return progress

    @contextmanager
    def track_merges(self, progress: MergeProgress) -> Iterator[None]:
        """Keep partial reviews separate from the last fully successful snapshot."""
        token = _MERGE_PROGRESS.set(progress)
        try:
            yield
        finally:
            _MERGE_PROGRESS.reset(token)
            if not progress.committed:
                # Pending work may outlive its trigger, e.g. a new entry was retired
                # before a later step failed. Never store memory text or model replies.
                payload = json.dumps({
                    "version": 1,
                    "reviewed": sorted(progress.reviewed - progress.known),
                    "pending": progress.pending,
                    "skill_ids": sorted(progress.skill_ids),
                }).encode()
                self._put(progress.scope, MERGE_PROGRESS_KEY, payload)
            elif progress.resuming:
                try:
                    self._kv.delete(progress.scope, MERGE_PROGRESS_KEY)
                except NotFoundError:
                    pass

    def save(self, scope: Scope, snapshot: ConsolidationSnapshot) -> None:
        payload = json.dumps({
            "version": 2,
            "entry_ids": sorted(snapshot.entry_ids),
            "harmful_events": sorted(snapshot.harmful_events),
            "skill_ids": sorted(snapshot.skill_ids),
            "completed_at": datetime.now(UTC).isoformat(),
        }).encode("utf-8")
        self._put(scope, PROGRESS_KEY, payload)

    def _put(self, scope: Scope, key: str, payload: bytes) -> None:
        try:
            self._kv.insert(scope, key, payload)
        except ConflictError:
            self._kv.update(scope, key, payload)
