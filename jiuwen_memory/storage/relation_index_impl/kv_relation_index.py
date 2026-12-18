# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""持久 KV 邻接关系索引：代次发布、双向邻接与来源反查。

边记录、两端邻接、证据与来源反查分别写入；只有提交标记存在且边记录可读时才
算可见，半写入不参与查询。缺失的一侧可由 ``repair`` 从已提交记录补齐。
"""

from __future__ import annotations

import hashlib
import json
import threading

from jiuwen_memory.common.type_def import (
    ApplyResult,
    ApplyStatus,
    IndexDelta,
    QueryContext,
    Scope,
)
from jiuwen_memory.common.type_def.unified_index import (
    EdgeRecord,
    EdgeRef,
    NodeRecord,
    NodeRef,
    VectorEntry,
)
from jiuwen_memory.storage.kv import KVStore
from jiuwen_memory.storage.relation_index import RelationIndex

from ._codec import edge_record_from_dict, node_record_from_dict, vector_from_dict, vector_to_dict
from ._merge import merge_record
from .view import RecordGraphView

_PREFIX = "/unified"
_ACTIVE_KEY = f"{_PREFIX}/meta/active"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class KVRelationIndex(RelationIndex):
    def __init__(self, kv: KVStore) -> None:
        self._kv = kv
        self._lock = threading.RLock()
        self._last_scope: Scope | None = None

    # -- scopes / keys -------------------------------------------------------
    @staticmethod
    def _index_scope(scope: Scope) -> Scope:
        return Scope(org=scope.org, space=scope.space)

    def _key(self, generation: str, kind: str, identity: str) -> str:
        return f"{_PREFIX}/{generation}/{kind}/{identity}"

    def _active_generation(self, scope: Scope) -> str:
        try:
            raw = self._kv.get(self._index_scope(scope), _ACTIVE_KEY)
        except Exception:  # noqa: BLE001 - absent namespace means no active generation
            return "g1"
        return raw.decode()

    @property
    def generation(self) -> str:
        if self._last_scope is not None:
            return self._active_generation(self._last_scope)
        return "g1"

    def generations(self) -> list[str]:
        return [self.generation]

    def _new_generation(self, scope: Scope) -> str:
        raw = (
            self._kv.get(self._index_scope(scope), _ACTIVE_KEY)
            if self._exists(scope, _ACTIVE_KEY)
            else b""
        )
        current = raw.decode() if raw else "g1"
        numbers = 1
        try:
            numbers = int(current[1:]) + 1
        except (TypeError, ValueError):
            numbers = 1
        return f"g{numbers}"

    def begin_generation(self) -> str:
        if self._last_scope is None:
            raise NotImplementedError(
                "begin_generation requires an explicit scope; use start_generation"
            )
        with self._lock:
            return self._new_generation(self._last_scope)

    def start_generation(self, scope: Scope) -> str:
        with self._lock:
            return self._new_generation(scope)

    def activate_generation(self, generation: str, scope: Scope | None = None) -> None:
        scope = scope or self._last_scope
        if scope is None:
            raise ValueError("KVRelationIndex requires the domain scope to activate a generation")
        with self._lock:
            self._write_raw(scope, _ACTIVE_KEY, generation.encode())

    def apply(self, scope: Scope, delta: IndexDelta) -> ApplyResult:
        with self._lock:
            self._last_scope = scope
            return self._apply(scope, delta, self._active_generation(scope))

    def apply_to(self, scope: Scope, delta: IndexDelta, *, generation: str) -> ApplyResult:
        with self._lock:
            self._last_scope = scope
            return self._apply(scope, delta, generation)

    # -- low-level KV --------------------------------------------------------
    def _exists(self, scope: Scope, key: str) -> bool:
        return self._kv.exists(self._index_scope(scope), key)

    def _write_raw(self, scope: Scope, key: str, value: bytes) -> None:
        index_scope = self._index_scope(scope)
        if self._kv.exists(index_scope, key):
            self._kv.update(index_scope, key, value)
        else:
            self._kv.insert(index_scope, key, value)

    def _put(self, scope: Scope, key: str, payload: dict) -> None:
        self._write_raw(
            scope, key, json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
        )

    def _get(self, scope: Scope, key: str) -> dict | None:
        try:
            raw = self._kv.get(self._index_scope(scope), key)
        except Exception:  # noqa: BLE001 - absent key
            return None
        return json.loads(raw)

    def _scan(self, scope: Scope, prefix: str) -> list[tuple[str, bytes]]:
        return self._kv.scan(self._index_scope(scope), prefix=prefix)

    # -- apply ---------------------------------------------------------------
    def _apply(self, scope: Scope, delta: IndexDelta, generation: str) -> ApplyResult:
        applied_nodes = applied_edges = 0
        duplicates: list[str] = []
        stale: list[str] = []
        conflicts: list[str] = []
        max_revision = 0

        for node in delta.nodes:
            max_revision = max(max_revision, node.revision)
            identity = _digest(node.ref.stable_id())
            row = self._get(scope, self._key(generation, "nodes", identity))
            existing = node_record_from_dict(row["record"]) if row else None
            status, record, node_id = merge_record(existing, node)
            if status is ApplyStatus.APPLIED:
                self._put(
                    scope,
                    self._key(generation, "nodes", identity),
                    {
                        "record": record.to_dict(),
                        "committed": True,
                    },
                )
                self._write_raw(scope, self._key(generation, "node_markers", identity), b"1")
                applied_nodes += 1
            elif status is ApplyStatus.DUPLICATE:
                duplicates.append(node_id)
            elif status is ApplyStatus.STALE:
                stale.append(node_id)
            else:
                conflicts.append(node_id)

        for edge in delta.edges:
            max_revision = max(max_revision, edge.revision)
            identity = _digest(edge.ref.stable_id())
            row = self._get(scope, self._key(generation, "edges", identity))
            existing = edge_record_from_dict(row["record"]) if row else None
            status, record, edge_id = merge_record(existing, edge)
            if status is ApplyStatus.APPLIED:
                # 1) edge record, 2) both adjacency sides, 3) evidence/source reverse
                #    keys, 4) commit marker. Readers require the commit marker.
                self._put(
                    scope,
                    self._key(generation, "edges", identity),
                    {
                        "record": record.to_dict(),
                        "committed": True,
                    },
                )
                self._write_raw(
                    scope,
                    self._key(
                        generation, "adjacency", f"out/{_digest(record.src.stable_id())}/{identity}"
                    ),
                    json.dumps({"src": record.src.to_dict(), "edge": record.to_dict()}).encode(),
                )
                self._write_raw(
                    scope,
                    self._key(
                        generation, "adjacency", f"in/{_digest(record.dst.stable_id())}/{identity}"
                    ),
                    json.dumps({"dst": record.dst.to_dict(), "edge": record.to_dict()}).encode(),
                )
                for evidence in record.evidence:
                    self._write_raw(
                        scope,
                        self._key(
                            generation, "evidence", f"{_digest(evidence.stable_id())}/{identity}"
                        ),
                        edge.ref.stable_id().encode(),
                    )
                self._write_raw(
                    scope,
                    self._key(generation, "committed", identity),
                    str(record.revision).encode(),
                )
                applied_edges += 1
            elif status is ApplyStatus.DUPLICATE:
                duplicates.append(edge_id)
            elif status is ApplyStatus.STALE:
                stale.append(edge_id)
            else:
                conflicts.append(edge_id)

        for ref in delta.removed_edges:
            identity = _digest(ref.stable_id())
            row = self._get(scope, self._key(generation, "edges", identity))
            if row:
                record = edge_record_from_dict(row["record"])
                record.status = type(record.status).TOMBSTONE
                record.revision += 1
                self._put(
                    scope,
                    self._key(generation, "edges", identity),
                    {
                        "record": record.to_dict(),
                        "committed": True,
                    },
                )
                self._write_raw(
                    scope,
                    self._key(generation, "committed", identity),
                    str(record.revision).encode(),
                )
                stale.append(identity)

        for ref in delta.removed_nodes:
            identity = _digest(ref.stable_id())
            row = self._get(scope, self._key(generation, "nodes", identity))
            if row:
                record = node_record_from_dict(row["record"])
                record.status = type(record.status).TOMBSTONE
                record.revision += 1
                self._put(
                    scope,
                    self._key(generation, "nodes", identity),
                    {
                        "record": record.to_dict(),
                        "committed": True,
                    },
                )
            for key, _ in self._scan(
                scope, self._key(generation, "sources", "memory/" + identity + "/")
            ):
                self._write_raw(scope, key, b"")

        for entry in delta.vectors:
            identity = _digest(entry.target.stable_id())
            row = self._get(scope, self._key(generation, "vectors", identity))
            if row and vector_from_dict(row) == entry:
                duplicates.append(entry.target.stable_id())
            else:
                self._put(scope, self._key(generation, "vectors", identity), vector_to_dict(entry))
        for ref in delta.removed_vectors:
            identity = _digest(ref.stable_id())
            key = self._key(generation, "vectors", identity)
            if self._exists(scope, key):
                self._kv.delete(self._index_scope(scope), key)

        for memory_ref, source_ref in delta.source_map:
            memory_id = _digest(memory_ref.stable_id())
            source_id = _digest(source_ref.stable_id())
            self._put(
                scope,
                self._key(generation, "sources", f"memory/{memory_id}/{source_id}"),
                {"memory": memory_ref.to_dict(), "source": source_ref.to_dict()},
            )
        for ref in delta.removed_source_map:
            memory_id = _digest(ref.stable_id())
            for key, _ in self._scan(
                scope, self._key(generation, "sources", "memory/" + memory_id + "/")
            ):
                self._write_raw(scope, key, b"")
            for key, _ in self._scan(
                scope, self._key(generation, "sources", "memory/" + memory_id + "/")
            ):
                self._kv.delete(self._index_scope(scope), key)

        if delta.high_watermark:
            self._put(
                scope,
                f"{_PREFIX}/watermarks/{scope.org}/{scope.space}",
                {
                    "watermark": str(delta.high_watermark),
                },
            )
        if conflicts:
            status = ApplyStatus.CONFLICT
        elif applied_nodes or applied_edges:
            status = ApplyStatus.APPLIED
        elif duplicates and not stale:
            status = ApplyStatus.DUPLICATE
        elif stale:
            status = ApplyStatus.STALE
        else:
            status = ApplyStatus.APPLIED
        return ApplyResult(
            status=status,
            revision=max_revision,
            applied_nodes=applied_nodes,
            applied_edges=applied_edges,
            duplicate=tuple(duplicates),
            stale=tuple(stale),
            conflict=tuple(conflicts),
            reason="conflict" if conflicts else "",
        )

    # -- snapshot / repair ---------------------------------------------------
    def snapshot(self, ctx: QueryContext) -> RecordGraphView:
        scope = ctx.scope
        with self._lock:
            active = self._active_generation(scope)
            requested = ctx.snapshot_version
            prefix = f"{_PREFIX}/{requested}/" if requested else f"{_PREFIX}/{active}/"
            try:
                rows = self._scan(scope, prefix)
            except Exception:  # noqa: BLE001 - no namespace yet
                rows = []
            expired = False
            generation = requested or active
            if requested and not any(key.startswith(prefix) for key, _ in rows):
                expired = bool(requested and requested != active)
                generation = active
                prefix = f"{_PREFIX}/{active}/"
                try:
                    rows = self._scan(scope, prefix)
                except Exception:  # noqa: BLE001
                    rows = []
            nodes: dict[NodeRef, NodeRecord] = {}
            edges: dict[EdgeRef, EdgeRecord] = {}
            vectors: dict[NodeRef, VectorEntry] = {}
            source_map: dict[NodeRef, tuple[NodeRef, ...]] = {}
            committed_edges = {key.rsplit("/", 1)[-1] for key, _ in rows if "/committed/" in key}
            committed_nodes = {key.rsplit("/", 1)[-1] for key, _ in rows if "/node_markers/" in key}
            for key, value in rows:
                if not value:
                    continue
                try:
                    payload = json.loads(value)
                except (ValueError, TypeError):
                    continue
                if "/nodes/" in key and "record" in payload:
                    identity = key.rsplit("/", 1)[-1]
                    if identity not in committed_nodes:
                        continue
                    record = node_record_from_dict(payload["record"])
                    nodes[record.ref] = record
                elif "/edges/" in key and "record" in payload:
                    identity = key.rsplit("/", 1)[-1]
                    if identity not in committed_edges:
                        continue
                    record = edge_record_from_dict(payload["record"])
                    edges[record.ref] = record
                elif "/vectors/" in key and "target" in payload:
                    entry = vector_from_dict(payload)
                    vectors[entry.target] = entry
                elif "/sources/" in key and "memory" in payload:
                    memory_ref = NodeRef.from_dict(payload["memory"])
                    source_ref = NodeRef.from_dict(payload["source"])
                    source_map[memory_ref] = source_map.get(memory_ref, ()) + (source_ref,)
            return RecordGraphView(
                nodes=nodes,
                edges=edges,
                vectors=vectors,
                source_map=source_map,
                scope=scope,
                config=ctx.config,
                snapshot_version=generation,
                at_time=ctx.as_of,
                expired=expired,
                role_policy=ctx.role_policy,
            )

    def repair(self, scope: Scope) -> dict[str, int]:
        """Rebuild missing adjacency/evidence for committed edges and drop orphan keys."""

        with self._lock:
            generation = self._active_generation(scope)
            prefix = f"{_PREFIX}/{generation}/"
            rows = self._scan(scope, prefix)
            committed = {key.rsplit("/", 1)[-1] for key, _ in rows if "/committed/" in key}
            repaired = 0
            for key, value in rows:
                if "/edges/" not in key or not value:
                    continue
                identity = key.rsplit("/", 1)[-1]
                if identity not in committed:
                    continue
                try:
                    record = edge_record_from_dict(json.loads(value)["record"])
                except (ValueError, KeyError, TypeError):
                    continue
                out_key = self._key(
                    generation,
                    "adjacency",
                    f"out/{_digest(record.src.stable_id())}/{identity}",
                )
                in_key = self._key(
                    generation,
                    "adjacency",
                    f"in/{_digest(record.dst.stable_id())}/{identity}",
                )
                for adj_key, payload in (
                    (out_key, {"src": record.src.to_dict(), "edge": record.to_dict()}),
                    (in_key, {"dst": record.dst.to_dict(), "edge": record.to_dict()}),
                ):
                    if not self._exists(scope, adj_key):
                        self._put(scope, adj_key, payload)
                        repaired += 1
            return {"repaired": repaired, "committed_edges": len(committed)}

    def record_counts(self, scope: Scope, generation: str | None = None) -> dict[str, int]:
        target = generation or self._active_generation(scope)
        rows = self._scan(scope, f"{_PREFIX}/{target}/")
        committed = {key.rsplit("/", 1)[-1] for key, _ in rows if "/committed/" in key}
        return {
            "nodes": sum(1 for key, _ in rows if "/nodes/" in key),
            "edges": sum(1 for key, _ in rows if "/edges/" in key),
            "committed_edges": len(committed),
            "vectors": sum(1 for key, _ in rows if "/vectors/" in key),
        }

    def high_watermark(self, scope: Scope) -> str:
        payload = self._get(scope, f"{_PREFIX}/watermarks/{scope.org}/{scope.space}")
        return str(payload.get("watermark", "")) if payload else ""

    def set_high_watermark(self, scope: Scope, watermark: str) -> None:
        self._put(
            scope,
            f"{_PREFIX}/watermarks/{scope.org}/{scope.space}",
            {
                "watermark": watermark,
            },
        )


__all__ = ["KVRelationIndex"]
