"""Import item and report models shared by readers and the sync engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

ImportKind = Literal["profile", "fact", "daily_log", "session_turn", "trajectory"]


@dataclass(frozen=True)
class ItemId:
    kind: str
    collection: str
    inner: str

    def __str__(self) -> str:
        return f"{self.kind}|{self.collection}|{self.inner}"


@dataclass(frozen=True)
class RangeKey:
    root: str
    kind: str


@dataclass(frozen=True)
class SourceFile:
    path: Path
    kind_hint: str
    size: int
    mtime: float


@dataclass(frozen=True)
class ImportItem:
    item_id: ItemId | None = None
    text: str = ""
    occurred_at: datetime | None = None
    claimed_author: str | None = None
    locator: str = ""
    kind: ImportKind | None = None
    source_key: str = ""
    root: str = ""
    tool_call_count: int = 0
    host_session_id: str = ""

    def __post_init__(self) -> None:
        if self.item_id is not None:
            object.__setattr__(self, "kind", self.item_id.kind)  # type: ignore[arg-type]
            object.__setattr__(self, "source_key", str(self.item_id))
        elif self.kind is not None and not self.source_key:
            object.__setattr__(self, "source_key", f"{self.kind}||")

    @property
    def frozen_item_id(self) -> ItemId:
        if self.item_id is not None:
            return self.item_id
        kind, _, collection = self.source_key.partition("|")
        return ItemId(self.kind or kind or "fact", collection, self.source_key)


@dataclass
class ScanResult:
    items: list[ImportItem] = field(default_factory=list)
    complete: dict[RangeKey, bool] = field(default_factory=dict)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    # Source entries that still exist but only qualify for retaining legacy outputs.
    retained_items: set[tuple[str, ItemId]] = field(default_factory=set)
    # Whole-file digests before splitting a personal USER.md, keyed by root and collection.
    legacy_profile_digests: dict[tuple[str, str], str] = field(default_factory=dict)


@dataclass
class SyncReport:
    added: int = 0
    updated: int = 0
    skipped: int = 0
    deleted_in_source: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    truncated: list[str] = field(default_factory=list)
    truncated_sources: set[str] = field(default_factory=set)
    unrecognized: bool = False
    writes: dict[str, str] = field(default_factory=dict)
    deletes: set[str] = field(default_factory=set)
    plan_id: str = ""
    already_imported: int = 0
    previously_without_output: int = 0
    processed_sessions_with_output: int = 0
    pending: dict[str, str] = field(default_factory=dict)
    replacements: set[str] = field(default_factory=set)
    read_issues: tuple[str, ...] = ()
    unconfirmed: int = 0
    unconfirmed_writes: list[tuple[str, str]] = field(default_factory=list)
    blocked: int = 0
    deletion_deferred: bool = False
    # For frozen-plan comparison only. Neither collection authorizes an operation.
    blocked_digests: dict[str, str] = field(default_factory=dict)
    deferred_candidates: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        self._pending_kinds: set[str] = set()

    def record_pending(self, key: str, digest: str, kind: str) -> None:
        self.pending[key] = digest
        self._pending_kinds.add(kind)

    @property
    def pending_kinds(self) -> frozenset[str]:
        return frozenset(self._pending_kinds)

    @property
    def total_unconfirmed(self) -> int:
        """Count both newly uncertain writes and sources skipped before writing."""
        return self.unconfirmed + self.blocked

    def record_source_truncations(self, sources) -> None:
        items = tuple(sources)
        self.truncated.extend(items)
        self.truncated_sources.update(items)

    def as_dict(self) -> dict:
        return {
            "added": self.added,
            "updated": self.updated,
            "skipped": self.skipped,
            "deleted_in_source": list(self.deleted_in_source),
            # The local sync protocol historically includes uncertain writes in this list.
            "failed": [list(item) for item in (*self.failed, *self.unconfirmed_writes)],
            "unconfirmed": self.total_unconfirmed,
            "blocked": self.blocked,
            "deletion_deferred": self.deletion_deferred,
            "truncated": list(self.truncated),
            "unrecognized": self.unrecognized,
            "deletes": sorted(self.deletes),
            "plan_id": getattr(self, "plan_id", ""),
        }
