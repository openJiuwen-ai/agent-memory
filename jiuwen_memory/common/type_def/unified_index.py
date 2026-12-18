# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""统一记忆索引与关联检索的公共类型。

本模块只定义跨 construction/storage/retrieval/control 共享的引用、记录、种子、
候选、快照与执行端口，不依赖任何具体存储或模型实现。所有身份均以完整 Scope、
对象类型与 ID 共同确定，裸 ID 不得作为全局键。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from math import isfinite
from typing import Any, Protocol, runtime_checkable

from .scope import SCOPE_DIMS, Scope


class ValidationError(ValueError):
    """统一索引类型层校验错误（与内核 ValidationError 区分，避免反向依赖）。"""


class NodeKind(str, Enum):
    SOURCE = "source"
    MEMORY = "memory"
    ENTITY = "entity"
    EVENT = "event"
    SUMMARY = "summary"
    SESSION_SUMMARY = "session_summary"
    SESSION_TURN = "session_turn"


class EdgeKind(str, Enum):
    MENTIONS = "mentions"
    SHARED_ENTITY = "shared_entity"
    SCENE = "scene"
    HIERARCHY = "hierarchy"
    PARENT_OF = "parent_of"
    CHILD_OF = "child_of"
    EVIDENCE = "evidence"
    TEMPORAL = "temporal"
    SEMANTIC = "semantic"
    ASSOCIATE = "associate"
    INFERRED = "inferred"
    ROLE = "role"
    SOURCE = "source"
    EVENT = "event"
    SESSION_TURN = "session_turn"
    SESSION_PAIR = "session_pair"


class EdgeDirection(str, Enum):
    FORWARD = "forward"
    BACKWARD = "backward"
    BIDIRECTIONAL = "bidirectional"


class EdgeOrigin(str, Enum):
    AUTHORITATIVE = "authoritative"
    INFERRED = "inferred"
    ASSOCIATE = "associate"
    REGISTRY = "registry"
    FIXTURE = "fixture"


class RecordStatus(str, Enum):
    ACTIVE = "active"
    DELETED = "deleted"
    TOMBSTONE = "tombstone"
    SUPERSEDED = "superseded"


class ChangeOperation(str, Enum):
    UPSERT = "upsert"
    DELETE = "delete"


class ApplyStatus(str, Enum):
    APPLIED = "applied"
    DUPLICATE = "duplicate"
    STALE = "stale"
    CONFLICT = "conflict"


def scope_key(scope: Scope) -> tuple[str, str, str, str, str]:
    return (scope.org, scope.space, scope.user, scope.agent, scope.session)


def _require_scope(scope: Scope) -> None:
    if not isinstance(scope, Scope):
        raise ValidationError("scope must be a Scope instance")
    for dimension in SCOPE_DIMS:
        if not isinstance(getattr(scope, dimension), str):
            raise ValidationError(f"scope.{dimension} must be a string")


def _enum_value(value: Any, enum_type: type[Enum], field_name: str) -> Any:
    if isinstance(value, enum_type):
        return value
    try:
        return enum_type(value)
    except Exception as exc:  # noqa: BLE001 - normalize with domain validation error
        raise ValidationError(f"invalid {field_name}: {value!r}") from exc


@dataclass(frozen=True, eq=False)
class NodeRef:
    """节点引用：完整 Scope + 节点类型 + 对象 ID。"""

    scope: Scope
    kind: NodeKind
    id: str

    def __post_init__(self) -> None:
        _require_scope(self.scope)
        if not isinstance(self.kind, NodeKind):
            raise ValidationError("node kind must be NodeKind")
        if not isinstance(self.id, str) or not self.id:
            raise ValidationError("node id must be a non-empty string")

    def key(self) -> tuple[tuple[str, str, str, str, str], str, str]:
        return (scope_key(self.scope), self.kind.value, self.id)

    def stable_id(self) -> str:
        import json

        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def __hash__(self) -> int:
        return hash(self.key())

    def __eq__(self, other: object) -> bool:
        return isinstance(other, NodeRef) and self.key() == other.key()

    def __lt__(self, other: NodeRef) -> bool:
        return self.key() < other.key()

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": {dim: getattr(self.scope, dim) for dim in SCOPE_DIMS},
            "kind": self.kind.value,
            "id": self.id,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> NodeRef:
        scope_payload = payload.get("scope", {})
        if not isinstance(scope_payload, Mapping):
            raise ValidationError("node ref scope must be a mapping")
        if set(scope_payload) != set(SCOPE_DIMS):
            raise ValidationError("node ref scope must contain five dimensions")
        scope = Scope(**{dim: scope_payload[dim] for dim in SCOPE_DIMS})
        return cls(
            scope, _enum_value(payload.get("kind"), NodeKind, "node kind"), payload.get("id")
        )


@dataclass(frozen=True, eq=False)
class EdgeRef:
    """边引用：归属 Scope、关系生产者与稳定关系 ID。"""

    scope: Scope
    producer: str
    id: str

    def __post_init__(self) -> None:
        _require_scope(self.scope)
        if not isinstance(self.producer, str) or not self.producer:
            raise ValidationError("edge producer must be a non-empty string")
        if not isinstance(self.id, str) or not self.id:
            raise ValidationError("edge id must be a non-empty string")

    def key(self) -> tuple[tuple[str, str, str, str, str], str, str]:
        return (scope_key(self.scope), self.producer, self.id)

    def stable_id(self) -> str:
        import json

        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def __hash__(self) -> int:
        return hash(self.key())

    def __eq__(self, other: object) -> bool:
        return isinstance(other, EdgeRef) and self.key() == other.key()

    def __lt__(self, other: EdgeRef) -> bool:
        return self.key() < other.key()

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": {dim: getattr(self.scope, dim) for dim in SCOPE_DIMS},
            "producer": self.producer,
            "id": self.id,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> EdgeRef:
        scope_payload = payload.get("scope", {})
        if not isinstance(scope_payload, Mapping) or set(scope_payload) != set(SCOPE_DIMS):
            raise ValidationError("edge ref scope must contain five dimensions")
        scope = Scope(**{dim: scope_payload[dim] for dim in SCOPE_DIMS})
        return cls(scope, payload.get("producer"), payload.get("id"))


def _coerce_datetime(value: Any, field_name: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise ValidationError(f"{field_name} must be a timezone-aware datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError(f"{field_name} must be timezone-aware")
    return value


@dataclass
class NodeRecord:
    """节点记录：身份、版本、来源、有效期、状态与可选正文。"""

    ref: NodeRef
    revision: int = 1
    sources: tuple[NodeRef, ...] = ()
    source_versions: tuple[tuple[NodeRef, int], ...] = ()
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    status: RecordStatus = RecordStatus.ACTIVE
    canonical_id: str = ""
    tags: tuple[str, ...] = ()
    text: str = ""
    properties: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.ref, NodeRef):
            raise ValidationError("NodeRecord.ref must be a NodeRef")
        if (
            not isinstance(self.revision, int)
            or isinstance(self.revision, bool)
            or self.revision < 1
        ):
            raise ValidationError("node revision must be a positive integer")
        self.status = _enum_value(self.status, RecordStatus, "node status")
        self.sources = tuple(self.sources)
        self.source_versions = tuple(self.source_versions)
        self.tags = tuple(self.tags)
        _coerce_datetime(self.valid_from, "valid_from")
        _coerce_datetime(self.valid_to, "valid_to")
        if self.valid_from and self.valid_to and self.valid_to < self.valid_from:
            raise ValidationError("valid_to must not precede valid_from")

    def is_valid_at(self, at: datetime) -> bool:
        if self.valid_from is not None and at < self.valid_from:
            return False
        if self.valid_to is not None and at >= self.valid_to:
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref.to_dict(),
            "revision": self.revision,
            "sources": [ref.to_dict() for ref in self.sources],
            "source_versions": [
                {"ref": ref.to_dict(), "revision": revision}
                for ref, revision in self.source_versions
            ],
            "valid_from": self.valid_from.isoformat() if self.valid_from else None,
            "valid_to": self.valid_to.isoformat() if self.valid_to else None,
            "status": self.status.value,
            "canonical_id": self.canonical_id,
            "tags": list(self.tags),
            "text": self.text,
            "properties": dict(self.properties),
        }


@dataclass
class EdgeRecord:
    """边记录：方向、来源类别、证据、修订、状态、有效区间、权重与置信度。"""

    ref: EdgeRef
    src: NodeRef
    dst: NodeRef
    kind: EdgeKind
    direction: EdgeDirection = EdgeDirection.FORWARD
    origin: EdgeOrigin = EdgeOrigin.AUTHORITATIVE
    evidence: tuple[NodeRef, ...] = ()
    revision: int = 1
    status: RecordStatus = RecordStatus.ACTIVE
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    weight: float = 1.0
    confidence: float = 1.0
    properties: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.ref, EdgeRef):
            raise ValidationError("EdgeRecord.ref must be an EdgeRef")
        if not isinstance(self.src, NodeRef) or not isinstance(self.dst, NodeRef):
            raise ValidationError("edge endpoints must be NodeRef")
        self.kind = _enum_value(self.kind, EdgeKind, "edge kind")
        self.direction = _enum_value(self.direction, EdgeDirection, "edge direction")
        self.origin = _enum_value(self.origin, EdgeOrigin, "edge origin")
        self.status = _enum_value(self.status, RecordStatus, "edge status")
        if (
            not isinstance(self.revision, int)
            or isinstance(self.revision, bool)
            or self.revision < 1
        ):
            raise ValidationError("edge revision must be a positive integer")
        if not isinstance(self.weight, (int, float)) or isinstance(self.weight, bool):
            raise ValidationError("edge weight must be a finite positive number")
        if not isfinite(float(self.weight)) or float(self.weight) <= 0:
            raise ValidationError("edge weight must be a finite positive number")
        if not isinstance(self.confidence, (int, float)) or isinstance(self.confidence, bool):
            raise ValidationError("edge confidence must be in [0, 1]")
        if not isfinite(float(self.confidence)) or not 0.0 <= float(self.confidence) <= 1.0:
            raise ValidationError("edge confidence must be in [0, 1]")
        self.evidence = tuple(self.evidence)
        _coerce_datetime(self.valid_from, "valid_from")
        _coerce_datetime(self.valid_to, "valid_to")
        if self.valid_from and self.valid_to and self.valid_to < self.valid_from:
            raise ValidationError("valid_to must not precede valid_from")

    @property
    def memory_evidence(self) -> tuple[NodeRef, ...]:
        return tuple(ref for ref in self.evidence if ref.kind is NodeKind.MEMORY)

    def is_active_at(self, at: datetime) -> bool:
        if self.status is not RecordStatus.ACTIVE:
            return False
        if self.valid_from is not None and at < self.valid_from:
            return False
        if self.valid_to is not None and at >= self.valid_to:
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref.to_dict(),
            "src": self.src.to_dict(),
            "dst": self.dst.to_dict(),
            "kind": self.kind.value,
            "direction": self.direction.value,
            "origin": self.origin.value,
            "evidence": [ref.to_dict() for ref in self.evidence],
            "revision": self.revision,
            "status": self.status.value,
            "valid_from": self.valid_from.isoformat() if self.valid_from else None,
            "valid_to": self.valid_to.isoformat() if self.valid_to else None,
            "weight": float(self.weight),
            "confidence": float(self.confidence),
            "properties": dict(self.properties),
        }


@dataclass(frozen=True)
class VectorEntry:
    """节点或关系向量入口：保留模型、切片与文本身份用于复用与失效。

    关系向量指向 EdgeRef；节点向量指向 NodeRef。``node`` 是节点入口的
    兼容投影，非节点目标时返回 ``target`` 本身。
    """

    target: NodeRef | EdgeRef
    text: str
    vector: tuple[float, ...]
    model: str = ""
    slice_version: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.target, (NodeRef, EdgeRef)):
            raise ValidationError("vector target must be NodeRef or EdgeRef")

    @property
    def node(self) -> NodeRef | EdgeRef:
        return self.target

    @property
    def edge(self) -> EdgeRef | None:
        return self.target if isinstance(self.target, EdgeRef) else None

    @property
    def identity(self) -> tuple[Any, ...]:
        return (self.text, self.model, self.slice_version)


@dataclass
class IndexDelta:
    """一次索引变更：节点、边、来源映射与向量变更或撤回。"""

    nodes: tuple[NodeRecord, ...] = ()
    edges: tuple[EdgeRecord, ...] = ()
    removed_nodes: tuple[NodeRef, ...] = ()
    removed_edges: tuple[EdgeRef, ...] = ()
    vectors: tuple[VectorEntry, ...] = ()
    removed_vectors: tuple[NodeRef, ...] = ()
    source_map: tuple[tuple[NodeRef, NodeRef], ...] = ()
    removed_source_map: tuple[NodeRef, ...] = ()
    high_watermark: int = 0

    def is_empty(self) -> bool:
        return not any(
            (
                self.nodes,
                self.edges,
                self.removed_nodes,
                self.removed_edges,
                self.vectors,
                self.removed_vectors,
                self.source_map,
                self.removed_source_map,
            )
        )


@dataclass(frozen=True)
class ApplyResult:
    """apply 结果：applied/duplicate/stale/conflict 的逐项结论。"""

    status: ApplyStatus
    revision: int = 0
    applied_nodes: int = 0
    applied_edges: int = 0
    duplicate: tuple[str, ...] = ()
    stale: tuple[str, ...] = ()
    conflict: tuple[str, ...] = ()
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status in {ApplyStatus.APPLIED, ApplyStatus.DUPLICATE, ApplyStatus.STALE}


@dataclass(frozen=True)
class SourceChange:
    """源变更：源引用、操作、单调修订、前后状态与幂等键。"""

    source: NodeRef
    operation: ChangeOperation
    revision: int
    before: NodeRecord | None = None
    after: NodeRecord | None = None
    idempotency_key: str = ""
    payload: Any = None

    def __post_init__(self) -> None:
        if not isinstance(self.source, NodeRef):
            raise ValidationError("source must be a NodeRef")
        if not isinstance(self.operation, ChangeOperation):
            object.__setattr__(
                self, "operation", _enum_value(self.operation, ChangeOperation, "operation")
            )
        if (
            not isinstance(self.revision, int)
            or isinstance(self.revision, bool)
            or self.revision < 1
        ):
            raise ValidationError("revision must be a positive integer")
        if not isinstance(self.idempotency_key, str):
            raise ValidationError("idempotency_key must be a string")


@dataclass(frozen=True, eq=False)
class SessionTurnKey:
    """Session turn source key: full Scope, logical session, turn id, revision, operation."""

    scope: Scope
    logical_session: str
    turn_id: str
    revision: int = 1
    operation_id: str = ""
    unit_id: str = ""

    def __post_init__(self) -> None:
        _require_scope(self.scope)
        if not isinstance(self.logical_session, str) or not self.logical_session:
            raise ValidationError("logical_session must be a non-empty string")
        if not isinstance(self.turn_id, str) or not self.turn_id:
            raise ValidationError("turn_id must be a non-empty string")
        if (
            not isinstance(self.revision, int)
            or isinstance(self.revision, bool)
            or self.revision < 1
        ):
            raise ValidationError("session turn revision must be a positive integer")

    def key(self) -> tuple[Any, ...]:
        return (
            scope_key(self.scope), self.logical_session, self.turn_id, self.revision,
        )

    def __hash__(self) -> int:
        return hash(self.key())

    def __eq__(self, other: object) -> bool:
        return isinstance(other, SessionTurnKey) and self.key() == other.key()

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": {dim: getattr(self.scope, dim) for dim in SCOPE_DIMS},
            "logical_session": self.logical_session,
            "turn_id": self.turn_id,
            "revision": self.revision,
            "operation_id": self.operation_id,
            "unit_id": self.unit_id,
        }


@dataclass(frozen=True)
class EvidencePackItem:
    """One ordered evidence item in the compact evidence pack."""

    rank: int
    memory_id: str
    content: str
    speaker: str = ""
    source_refs: tuple[str, ...] = ()
    strategy: str = ""
    tokens: int = 0


@dataclass(frozen=True)
class EvidencePack:
    """Ordered evidence pack with explicit budget and completeness diagnostics."""

    items: tuple[EvidencePackItem, ...] = ()
    token_budget: int = 0
    used_tokens: int = 0
    native_reserve_tokens: int = 0
    complete: bool = True
    reason: str = ""
    snapshot_version: str = ""

    @property
    def memory_ids(self) -> tuple[str, ...]:
        return tuple(item.memory_id for item in self.items)


@dataclass(frozen=True)
class Seed:
    target: NodeRef | EdgeRef
    channel: str
    rank: int = 0
    raw_score: float = 0.0
    normalized_score: float = 0.0
    source: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.target, (NodeRef, EdgeRef)):
            raise ValidationError("seed target must be a NodeRef or EdgeRef")
        if not isinstance(self.channel, str) or not self.channel:
            raise ValidationError("seed channel must be a non-empty string")
        if not isinstance(self.rank, int) or isinstance(self.rank, bool) or self.rank < 0:
            raise ValidationError("seed rank must be a non-negative integer")
        for name in ("raw_score", "normalized_score"):
            value = getattr(self, name)
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not isfinite(float(value))
            ):
                raise ValidationError(f"seed {name} must be finite")

    def key(self) -> tuple[Any, str]:
        return (self.target.key(), self.channel)


@dataclass
class Candidate:
    memory: NodeRef
    evidence: tuple[NodeRef | EdgeRef, ...] = ()
    contributions: dict[str, float] = field(default_factory=dict)
    path: tuple[NodeRef | EdgeRef, ...] = ()
    snapshot_version: str = ""
    score: float = 0.0
    strategy: str = ""
    sources: tuple[NodeRef, ...] = ()
    truncated: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.memory, NodeRef):
            raise ValidationError("candidate memory must be a NodeRef")
        self.evidence = tuple(self.evidence)
        self.path = tuple(self.path)
        self.sources = tuple(self.sources)
        if (
            not isinstance(self.score, (int, float))
            or isinstance(self.score, bool)
            or not isfinite(float(self.score))
        ):
            raise ValidationError("candidate score must be finite")


@dataclass(frozen=True)
class EdgeQuery:
    """图邻接查询条件：允许类别、方向、有效时点、分页与剩余预算。"""

    kinds: frozenset[str] = frozenset()
    direction: EdgeDirection = EdgeDirection.FORWARD
    at_time: datetime | None = None
    limit: int = 100
    cursor: str = ""
    remaining_nodes: int = 0
    remaining_edges: int = 0
    include_inferred: bool = True
    role_policy: Any = None

    def allows_kind(self, kind: EdgeKind | str) -> bool:
        if not self.kinds:
            return True
        value = kind.value if isinstance(kind, EdgeKind) else str(kind)
        return value in self.kinds


@dataclass(frozen=True)
class EdgeBatch:
    groups: dict[NodeRef, tuple[EdgeRecord, ...]] = field(default_factory=dict)
    cursor: str = ""
    truncated: str = ""
    isolated_refs: tuple[NodeRef, ...] = ()
    remaining_edges: int = 0


@dataclass(frozen=True)
class EvidenceBatch:
    groups: dict[NodeRef | EdgeRef, tuple[NodeRef, ...]] = field(default_factory=dict)
    missing: tuple[NodeRef | EdgeRef, ...] = ()


@dataclass
class WeightedGraph:
    nodes: dict[NodeRef, float] = field(default_factory=dict)
    adjacency: dict[NodeRef, tuple[tuple[NodeRef, float], ...]] = field(default_factory=dict)
    isolated: tuple[NodeRef, ...] = ()
    truncated: str = ""
    snapshot_version: str = ""
    relations: dict[EdgeRef, tuple[NodeRef, NodeRef]] = field(default_factory=dict)


@dataclass(frozen=True)
class ExpansionResult:
    strategy: str
    candidates: tuple[Candidate, ...] = ()
    status: str = "ran"  # ran / not_applicable / no_data / truncated / failed / empty
    counts: dict[str, int] = field(default_factory=dict)
    explanations: tuple[str, ...] = ()
    truncated_reason: str = ""
    elapsed_ms: float = 0.0


@dataclass
class ResolvedCandidate:
    memory: Any  # MemoryUnit
    contributions: dict[str, float] = field(default_factory=dict)
    evidence: tuple[NodeRef | EdgeRef, ...] = ()
    path: tuple[NodeRef | EdgeRef, ...] = ()
    sources: tuple[NodeRef, ...] = ()
    strategies: tuple[str, ...] = ()
    score: float = 0.0


@dataclass
class ResolvedBatch:
    candidates: tuple[ResolvedCandidate, ...] = ()
    dropped_unauthorized: int = 0
    dropped_missing: int = 0
    dropped_filtered: int = 0
    status: str = "ok"
    diagnostics: dict[str, Any] = field(default_factory=dict)


@dataclass
class QueryContext:
    """一次查询的固定上下文；包含授权回读器与固定快照/预算。"""

    scope: Scope
    query: str = ""
    parsed: Any = None
    filters: Any = None
    role_policy: Any = None
    as_of: datetime | None = None
    readback: Callable[[Scope, Sequence[str]], Sequence[Any]] | None = None
    snapshot: Any = None
    budget: Any = None
    config: Any = None
    fixed_seeds: tuple[Seed, ...] = ()
    identity: Any = None
    request_id: str = ""
    snapshot_version: str = ""
    diagnostics: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class GraphView(Protocol):
    snapshot_version: str

    def neighbors(self, refs: Sequence[NodeRef], spec: EdgeQuery) -> EdgeBatch: ...

    def evidence(self, refs: Sequence[NodeRef | EdgeRef]) -> EvidenceBatch: ...

    def adjacency(self, seeds: Sequence[Seed], spec: EdgeQuery) -> WeightedGraph: ...


@runtime_checkable
class RelationIndex(Protocol):
    def apply(self, scope: Scope, delta: IndexDelta) -> ApplyResult: ...

    def snapshot(self, ctx: QueryContext) -> GraphView: ...


@runtime_checkable
class IndexPlanner(Protocol):
    def plan(self, change: SourceChange, profile: Any) -> IndexDelta: ...


@runtime_checkable
class SeedProvider(Protocol):
    def recall(self, ctx: QueryContext) -> Sequence[Seed]: ...


@runtime_checkable
class ExpansionStrategy(Protocol):
    def expand(
        self, ctx: QueryContext, graph: GraphView, seeds: Sequence[Seed]
    ) -> ExpansionResult: ...


@runtime_checkable
class CandidateResolver(Protocol):
    def resolve(self, ctx: QueryContext, results: Sequence[ExpansionResult]) -> ResolvedBatch: ...


def edge_batch_groups(batch: EdgeBatch) -> Iterable[tuple[NodeRef, tuple[EdgeRecord, ...]]]:
    for ref in sorted(batch.groups, key=lambda item: item.key()):
        yield ref, batch.groups[ref]


def normalize_scores(values: Mapping[Any, float]) -> dict[Any, float]:
    """通道内归一化。同路最大最小相等时均取 1，否则取 0.05 + 0.95*(s-min)/(max-min)。"""

    finite: dict[Any, float] = {}
    for key, value in values.items():
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        number = float(value)
        if isfinite(number):
            finite[key] = number
    if not finite:
        return {}
    high = max(finite.values())
    low = min(finite.values())
    if high == low:
        return {key: 1.0 for key in finite}
    span = high - low
    return {key: 0.05 + 0.95 * (value - low) / span for key, value in finite.items()}


__all__ = [
    "ApplyResult",
    "ApplyStatus",
    "Candidate",
    "ChangeOperation",
    "EdgeBatch",
    "EdgeDirection",
    "EdgeKind",
    "EdgeOrigin",
    "EdgeQuery",
    "EdgeRecord",
    "EdgeRef",
    "EvidenceBatch",
    "ExpansionResult",
    "GraphView",
    "IndexDelta",
    "IndexPlanner",
    "NodeKind",
    "NodeRecord",
    "NodeRef",
    "QueryContext",
    "RecordStatus",
    "RelationIndex",
    "ResolvedBatch",
    "ResolvedCandidate",
    "Seed",
    "SeedProvider",
    "SourceChange",
    "ValidationError",
    "VectorEntry",
    "WeightedGraph",
    "normalize_scores",
    "scope_key",
]
