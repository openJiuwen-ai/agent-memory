# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SQLite 关系索引：文档模式影子库旁路，按代次与修订原子更新。"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from jiuwen_memory.common.type_def import (
    ApplyResult,
    ApplyStatus,
    IndexDelta,
    QueryContext,
    Scope,
)
from jiuwen_memory.common.type_def.unified_index import (
    NodeRef,
)
from jiuwen_memory.storage.relation_index import RelationIndex

from ._codec import (
    edge_record_from_dict,
    node_record_from_dict,
    vector_from_dict,
    vector_to_dict,
)
from ._merge import merge_record
from .view import RecordGraphView


class SQLiteRelationIndex(RelationIndex):
    """Durable per-domain relation index with generation switching."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._path = str(db_path)
        self._lock = threading.RLock()
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._init_schema()

    @property
    def path(self) -> str:
        return self._path

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            cur = self._conn.cursor()
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS generations (
                    name TEXT PRIMARY KEY, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS nodes (
                    generation TEXT NOT NULL, ref_key TEXT NOT NULL, payload TEXT NOT NULL,
                    revision INTEGER NOT NULL, PRIMARY KEY (generation, ref_key)
                );
                CREATE TABLE IF NOT EXISTS edges (
                    generation TEXT NOT NULL, ref_key TEXT NOT NULL, payload TEXT NOT NULL,
                    revision INTEGER NOT NULL, PRIMARY KEY (generation, ref_key)
                );
                CREATE TABLE IF NOT EXISTS edge_endpoints (
                    generation TEXT NOT NULL, node_key TEXT NOT NULL, edge_key TEXT NOT NULL,
                    role TEXT NOT NULL, PRIMARY KEY (generation, node_key, edge_key, role)
                );
                CREATE TABLE IF NOT EXISTS evidence_map (
                    generation TEXT NOT NULL, source_key TEXT NOT NULL, memory_key TEXT NOT NULL,
                    PRIMARY KEY (generation, source_key, memory_key)
                );
                CREATE TABLE IF NOT EXISTS vectors (
                    generation TEXT NOT NULL, node_key TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY (generation, node_key)
                );
                CREATE TABLE IF NOT EXISTS source_map (
                    generation TEXT NOT NULL, memory_key TEXT NOT NULL, source_key TEXT NOT NULL,
                    PRIMARY KEY (generation, memory_key, source_key)
                );
                CREATE TABLE IF NOT EXISTS high_watermarks (
                    org TEXT NOT NULL, space TEXT NOT NULL, watermark TEXT NOT NULL,
                    PRIMARY KEY (org, space)
                );
                """
            )
            row = cur.execute("SELECT value FROM meta WHERE key='active_generation'").fetchone()
            if row is None:
                cur.execute(
                    "INSERT INTO generations(name, created_at) VALUES('g1', datetime('now'))"
                )
                cur.execute("INSERT INTO meta(key, value) VALUES('active_generation', 'g1')")
            else:
                cur.execute(
                    "INSERT OR IGNORE INTO generations(name, created_at) "
                    "VALUES(?, datetime('now'))",
                    (row["value"],),
                )

    @property
    def generation(self) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key='active_generation'"
            ).fetchone()
            return str(row["value"]) if row else "g1"

    def generations(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute("SELECT name FROM generations ORDER BY name").fetchall()
            return [str(row["name"]) for row in rows]

    def begin_generation(self) -> str:
        with self._lock, self._conn:
            rows = self._conn.execute("SELECT name FROM generations").fetchall()
            numbers = [int(row["name"][1:]) for row in rows if str(row["name"]).startswith("g")]
            name = f"g{max(numbers, default=1) + 1}"
            self._conn.execute(
                "INSERT INTO generations(name, created_at) VALUES(?, datetime('now'))", (name,)
            )
            return name

    def activate_generation(self, generation: str) -> None:
        with self._lock, self._conn:
            exists = self._conn.execute(
                "SELECT 1 FROM generations WHERE name=?", (generation,)
            ).fetchone()
            if exists is None:
                raise KeyError(generation)
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('active_generation', ?)",
                (generation,),
            )

    def apply(self, scope: Scope, delta: IndexDelta) -> ApplyResult:
        return self.apply_to(scope, delta, generation=self.generation)

    def apply_to(self, scope: Scope, delta: IndexDelta, *, generation: str) -> ApplyResult:
        with self._lock, self._conn:
            exists = self._conn.execute(
                "SELECT 1 FROM generations WHERE name=?", (generation,)
            ).fetchone()
            if exists is None:
                raise KeyError(generation)
            return self._apply(scope, delta, generation)

    def _apply(self, scope: Scope, delta: IndexDelta, generation: str) -> ApplyResult:
        applied_nodes = applied_edges = 0
        duplicates: list[str] = []
        stale: list[str] = []
        conflicts: list[str] = []
        max_revision = 0
        cursor = self._conn.cursor()
        for node in delta.nodes:
            max_revision = max(max_revision, node.revision)
            row = cursor.execute(
                "SELECT payload FROM nodes WHERE generation=? AND ref_key=?",
                (generation, node.ref.stable_id()),
            ).fetchone()
            existing = node_record_from_dict(json.loads(row["payload"])) if row else None
            status, record, identity = merge_record(existing, node)
            if status is ApplyStatus.APPLIED:
                cursor.execute(
                    "INSERT OR REPLACE INTO nodes(generation, ref_key, payload, revision) "
                    "VALUES(?,?,?,?)",
                    (
                        generation,
                        node.ref.stable_id(),
                        json.dumps(record.to_dict(), ensure_ascii=False),
                        record.revision,
                    ),
                )
                applied_nodes += 1
            elif status is ApplyStatus.DUPLICATE:
                duplicates.append(identity)
            elif status is ApplyStatus.STALE:
                stale.append(identity)
            else:
                conflicts.append(identity)

        for edge in delta.edges:
            max_revision = max(max_revision, edge.revision)
            row = cursor.execute(
                "SELECT payload FROM edges WHERE generation=? AND ref_key=?",
                (generation, edge.ref.stable_id()),
            ).fetchone()
            existing = edge_record_from_dict(json.loads(row["payload"])) if row else None
            status, record, identity = merge_record(existing, edge)
            if status is ApplyStatus.APPLIED:
                cursor.execute(
                    "INSERT OR REPLACE INTO edges(generation, ref_key, payload, revision) "
                    "VALUES(?,?,?,?)",
                    (
                        generation,
                        edge.ref.stable_id(),
                        json.dumps(record.to_dict(), ensure_ascii=False),
                        record.revision,
                    ),
                )
                cursor.execute(
                    "DELETE FROM edge_endpoints WHERE generation=? AND edge_key=?",
                    (generation, edge.ref.stable_id()),
                )
                cursor.execute(
                    "INSERT OR IGNORE INTO edge_endpoints(generation, node_key, edge_key, role) "
                    "VALUES(?,?,?,'src'),(?,?,?,'dst')",
                    (
                        generation,
                        edge.src.stable_id(),
                        edge.ref.stable_id(),
                        generation,
                        edge.dst.stable_id(),
                        edge.ref.stable_id(),
                    ),
                )
                applied_edges += 1
            elif status is ApplyStatus.DUPLICATE:
                duplicates.append(identity)
            elif status is ApplyStatus.STALE:
                stale.append(identity)
            else:
                conflicts.append(identity)

        for ref in delta.removed_edges:
            row = cursor.execute(
                "SELECT payload FROM edges WHERE generation=? AND ref_key=?",
                (generation, ref.stable_id()),
            ).fetchone()
            if row:
                record = edge_record_from_dict(json.loads(row["payload"]))
                record.status = type(record.status).TOMBSTONE
                record.revision += 1
                cursor.execute(
                    "UPDATE edges SET payload=?, revision=? WHERE generation=? AND ref_key=?",
                    (
                        json.dumps(record.to_dict(), ensure_ascii=False),
                        record.revision,
                        generation,
                        ref.stable_id(),
                    ),
                )
                stale.append(ref.stable_id())

        for ref in delta.removed_nodes:
            row = cursor.execute(
                "SELECT payload FROM nodes WHERE generation=? AND ref_key=?",
                (generation, ref.stable_id()),
            ).fetchone()
            if row:
                record = node_record_from_dict(json.loads(row["payload"]))
                record.status = type(record.status).TOMBSTONE
                record.revision += 1
                cursor.execute(
                    "UPDATE nodes SET payload=?, revision=? WHERE generation=? AND ref_key=?",
                    (
                        json.dumps(record.to_dict(), ensure_ascii=False),
                        record.revision,
                        generation,
                        ref.stable_id(),
                    ),
                )
            cursor.execute(
                "DELETE FROM source_map WHERE generation=? AND memory_key=?",
                (generation, ref.stable_id()),
            )

        for entry in delta.vectors:
            row = cursor.execute(
                "SELECT payload FROM vectors WHERE generation=? AND node_key=?",
                (generation, entry.target.stable_id()),
            ).fetchone()
            if row and vector_from_dict(json.loads(row["payload"])) == entry:
                duplicates.append(entry.target.stable_id())
            else:
                cursor.execute(
                    "INSERT OR REPLACE INTO vectors(generation, node_key, payload) VALUES(?,?,?)",
                    (
                        generation,
                        entry.target.stable_id(),
                        json.dumps(vector_to_dict(entry), ensure_ascii=False),
                    ),
                )
        for ref in delta.removed_vectors:
            cursor.execute(
                "DELETE FROM vectors WHERE generation=? AND node_key=?",
                (generation, ref.stable_id()),
            )
        for memory_ref, source_ref in delta.source_map:
            cursor.execute(
                "INSERT OR IGNORE INTO source_map(generation, memory_key, source_key) "
                "VALUES(?,?,?)",
                (generation, memory_ref.stable_id(), source_ref.stable_id()),
            )
        for ref in delta.removed_source_map:
            cursor.execute(
                "DELETE FROM source_map WHERE generation=? AND memory_key=?",
                (generation, ref.stable_id()),
            )
        if delta.high_watermark:
            cursor.execute(
                "INSERT OR REPLACE INTO high_watermarks(org, space, watermark) VALUES(?,?,?)",
                (scope.org, scope.space, str(delta.high_watermark)),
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

    def snapshot(self, ctx: QueryContext) -> RecordGraphView:
        with self._lock:
            requested = ctx.snapshot_version
            active = self.generation
            expired = bool(requested and requested not in self.generations())
            generation = requested if requested in self.generations() else active
            nodes = {}
            for row in self._conn.execute(
                "SELECT payload FROM nodes WHERE generation=?", (generation,)
            ):
                record = node_record_from_dict(json.loads(row["payload"]))
                nodes[record.ref] = record
            edges = {}
            for row in self._conn.execute(
                "SELECT payload FROM edges WHERE generation=?", (generation,)
            ):
                record = edge_record_from_dict(json.loads(row["payload"]))
                edges[record.ref] = record
            vectors = {}
            for row in self._conn.execute(
                "SELECT payload FROM vectors WHERE generation=?", (generation,)
            ):
                entry = vector_from_dict(json.loads(row["payload"]))
                vectors[entry.target] = entry
            source_map: dict[NodeRef, tuple[NodeRef, ...]] = {}
            for row in self._conn.execute(
                "SELECT memory_key, source_key FROM source_map WHERE generation=?",
                (generation,),
            ):
                memory_ref = NodeRef.from_dict(json.loads(self._source_ref(row["memory_key"])))
                source_ref = NodeRef.from_dict(json.loads(self._source_ref(row["source_key"])))
                source_map[memory_ref] = source_map.get(memory_ref, ()) + (source_ref,)
            return RecordGraphView(
                nodes=nodes,
                edges=edges,
                vectors=vectors,
                source_map=source_map,
                scope=ctx.scope,
                config=ctx.config,
                snapshot_version=generation,
                at_time=ctx.as_of,
                expired=expired,
                role_policy=ctx.role_policy,
            )

    def _source_ref(self, stable_id: str) -> str:
        """NodeRef.stable_id is the canonical JSON reference payload."""

        return stable_id

    def high_watermark(self, scope: Scope) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT watermark FROM high_watermarks WHERE org=? AND space=?",
                (scope.org, scope.space),
            ).fetchone()
            return str(row["watermark"]) if row else ""

    def set_high_watermark(self, scope: Scope, watermark: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO high_watermarks(org, space, watermark) VALUES(?,?,?)",
                (scope.org, scope.space, watermark),
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # Convenience for tests: count records in the active generation.
    def record_counts(self, generation: str | None = None) -> dict[str, int]:
        target = generation or self.generation
        with self._lock:
            nodes = self._conn.execute(
                "SELECT COUNT(*) AS n FROM nodes WHERE generation=?", (target,)
            ).fetchone()["n"]
            edges = self._conn.execute(
                "SELECT COUNT(*) AS n FROM edges WHERE generation=?", (target,)
            ).fetchone()["n"]
            vectors = self._conn.execute(
                "SELECT COUNT(*) AS n FROM vectors WHERE generation=?", (target,)
            ).fetchone()["n"]
            return {"nodes": int(nodes), "edges": int(edges), "vectors": int(vectors)}


__all__ = ["SQLiteRelationIndex"]
