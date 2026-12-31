"""真实 PostgreSQL/pgvector 后端的核心 CRUD、scope、过滤与排序回归。"""

from __future__ import annotations

import asyncio
import math
import os
import time
import uuid
from dataclasses import replace

import pytest

from jiuwen_memory.common.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from jiuwen_memory.common.type_def import (
    FilterClause,
    FilterGroup,
    FilterLogic,
    FilterOp,
    MemoryUnit,
    Scope,
    Segment,
    memory_key,
)
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.storage.kv_impl.postgres_kv import PostgresKVStore
from jiuwen_memory.storage.security import StorageSecurity
from jiuwen_memory.storage.types import VectorQuery, VectorRecord
from jiuwen_memory.storage.vector_impl.pgvector_vector import PgVectorStore
from tests.conftest import make_storage

pytestmark = pytest.mark.integration

PG_DSN = os.getenv("AGENT_MEMORY_TEST_PG_DSN", "")
DIM = 8


def _require_postgres() -> None:
    asyncpg = pytest.importorskip("asyncpg")
    if not PG_DSN:
        pytest.skip("AGENT_MEMORY_TEST_PG_DSN is not configured")

    async def probe() -> None:
        conn = await asyncpg.connect(PG_DSN, timeout=3)
        try:
            await conn.fetchval("SELECT 1")
        finally:
            await conn.close()

    try:
        asyncio.run(probe())
    except Exception as exc:
        pytest.skip(f"PostgreSQL unavailable for integration test: {exc}")


def _vector(index: int, value: float = 1.0) -> list[float]:
    result = [0.0] * DIM
    result[index] = value
    return result


def test_postgres_bounded_maintenance_iteration_and_resume(pg_kv):
    store, scope = pg_kv
    for index in range(135):
        store.insert(scope, f"/memory/{index:04d}", b"value")
    store.insert(scope, "/memory/oversized", b"x" * 128)
    records = store.migration_records(scope, max_value_bytes=16)
    first = next(records)
    records.close()
    store.delete(scope, first.key)
    remaining = list(store.migration_records(scope, after=first.cursor, max_value_bytes=16))
    assert len(remaining) == 135
    assert remaining[-1].key == "/memory/oversized" and remaining[-1].value is None


def test_postgres_cross_session_recall_materializes_only_scoped_live_truth(pg_kv):
    store, query_scope = pg_kv
    owner = replace(query_scope, session="s-1")
    unit = MemoryUnit(id="one", scope=owner, segments=[Segment(content="session memory")])
    store.insert(owner, memory_key("one"), dumps(unit))
    store.insert(owner, memory_key("expired"), dumps(replace(unit, id="expired")), ttl=0.01)
    for axis in ("org", "space", "user"):
        foreign_scope = replace(owner, **{axis: "foreign"})
        store.insert(foreign_scope, memory_key("one"), dumps(replace(unit, scope=foreign_scope)))
    domain = make_storage(kv=store).domain_store()
    time.sleep(0.05)

    assert domain.get_for_recall(query_scope, ["missing", "expired", "one", "one"]) == [
        unit, unit,
    ], "PostgreSQL 物化须下推候选键、Scope 和 TTL，不能跨用户或空间取同 ID"
    assert domain.get(query_scope, ["one"]) == []
    assert domain.get(owner, ["one"]) == [unit]


@pytest.mark.parametrize("allowed", [True, False])
def test_postgres_recall_checks_actual_owner_permission(pg_kv, allowed):
    store, query_scope = pg_kv
    owner = replace(query_scope, session="private")
    unit = MemoryUnit(id="one", scope=owner, segments=[Segment(content="private memory")])
    store.insert(owner, memory_key("one"), dumps(unit))
    checked = []

    class SessionSecurity(StorageSecurity):
        def authorize(self, access, scope, action, resource):
            checked.append(scope)
            if scope == owner and not allowed:
                raise PermissionDeniedError("private session")

    domain = make_storage(kv=store, security=SessionSecurity()).domain_store()
    if allowed:
        assert domain.get_for_recall(query_scope, ["one"]) == [unit]
    else:
        with pytest.raises(PermissionDeniedError):
            domain.get_for_recall(query_scope, ["one"])
    assert query_scope in checked and owner in checked


def _drop_schema(store, schema: str) -> None:
    from jiuwen_memory.storage._pg import _quote_ident

    try:
        pool = store.pool
        getattr(store, "_run")(
            pool.execute(f"DROP SCHEMA IF EXISTS {_quote_ident(schema)} CASCADE")
        )
    finally:
        store.close()


@pytest.fixture
def pg_kv_schema():
    return f"itest_kv_{uuid.uuid4().hex[:12]}"


@pytest.fixture
def pg_kv(pg_kv_schema):
    _require_postgres()
    schema = pg_kv_schema
    store = PostgresKVStore(dsn=PG_DSN, schema=schema)
    store.health()
    scope = Scope(org="itest", space=uuid.uuid4().hex, user=uuid.uuid4().hex)
    yield store, scope
    _drop_schema(store, schema)


@pytest.fixture
def pg_vector():
    _require_postgres()
    schema = f"itest_vec_{uuid.uuid4().hex[:12]}"
    store = PgVectorStore(dsn=PG_DSN, schema=schema, dim=DIM)
    store.health()
    scope = Scope(org="itest", space=uuid.uuid4().hex, user=uuid.uuid4().hex)
    yield store, scope, schema
    _drop_schema(store, schema)


def test_postgres_kv_core_semantics(pg_kv) -> None:
    store, scope = pg_kv

    store.insert(scope, "k", b"v1")
    assert store.get(scope, "k") == b"v1"
    store.insert(scope, "other", b"v-other")
    assert store.mget(scope, ["other", "k", "other"]) == [b"v-other", b"v1", b"v-other"]
    assert store.mget(scope, []) == []
    with pytest.raises(NotFoundError):
        store.mget(scope, ["k", "missing"])
    assert store.exists(scope, "k")
    with pytest.raises(ConflictError):
        store.insert(scope, "k", b"other")

    store.update(scope, "k", b"v2")
    assert store.get(scope, "k") == b"v2"
    store.delete(scope, "k")
    store.delete(scope, "k")
    with pytest.raises(NotFoundError):
        store.get(scope, "k")
    with pytest.raises(NotFoundError):
        store.update(scope, "k", b"missing")


def test_postgres_conditional_private_state_and_recovery(pg_kv, privacy_crypto):
    from jiuwen_memory.storage.privacy_impl import EncryptedPrivacyStore, KVPrivacyStore
    from tests.unit.storage.test_kv_compare_and_swap import (
        test_cas_distinguishes_absent_empty_mismatch_update_and_delete as cas_contract,
    )
    from tests.unit.storage.test_privacy_store import write_snapshot

    store, scope = pg_kv
    cas_contract(store)
    private = EncryptedPrivacyStore(KVPrivacyStore(store), privacy_crypto)
    old = write_snapshot(private, scope=scope)
    private.checkpoint(scope, old.unit)
    private.update(scope, replace(old, revision="new", digest="new"), {})
    private.reconcile(scope, old.unit, old.revision, old.digest)
    assert private.get(scope, old.unit) == old
    private.delete(scope, None)


def test_postgres_kv_scope_ttl_and_literal_prefix(pg_kv) -> None:
    store, scope = pg_kv
    other = Scope(org=scope.org, space=f"{scope.space}-other", user=scope.user)

    store.insert(scope, "a_b", b"literal")
    store.insert(scope, "axb", b"wildcard")
    store.insert(other, "a_b", b"other")
    store.insert(scope, "expires", b"soon", ttl=0.05)

    assert store.scan(scope, "a_") == [("a_b", b"literal")]
    assert {item.space for item in store.scopes()} >= {scope.space, other.space}
    time.sleep(0.1)
    assert not store.exists(scope, "expires")
    assert store.get(other, "a_b") == b"other"


def test_pgvector_crud_scope_and_atomic_conflict(pg_vector) -> None:
    store, scope, _ = pg_vector
    other = Scope(org=scope.org, space=f"{scope.space}-other", user=scope.user)
    original = VectorRecord(id="a", vector=_vector(0), metadata={"color": "red"})
    store.insert(scope, [original])

    with pytest.raises(ConflictError):
        store.insert(
            scope,
            [
                VectorRecord(id="new", vector=_vector(1)),
                VectorRecord(id="a", vector=_vector(2)),
            ],
        )
    assert store.get(scope, ["new"]) == []
    assert store.get(other, ["a"]) == []

    with pytest.raises(NotFoundError):
        store.update(other, [VectorRecord(id="a", vector=_vector(1))])
    assert store.get(scope, ["a"])[0].metadata == {"color": "red"}

    store.insert(
        other,
        [VectorRecord(id="a", vector=_vector(2), metadata={"color": "other"})],
    )
    store.update(
        other,
        [VectorRecord(id="a", vector=_vector(3), metadata={"color": "other-updated"})],
    )
    assert store.get(other, ["a"])[0].metadata == {"color": "other-updated"}
    assert store.get(scope, ["a"])[0].metadata == {"color": "red"}

    store.update(
        scope,
        [VectorRecord(id="a", vector=_vector(1), metadata={"color": "blue"})],
    )
    assert store.get(scope, ["a"])[0].metadata == {"color": "blue"}
    store.delete(other, ["a"])
    assert store.get(scope, ["a"])
    store.delete(scope, ["a"])
    store.delete(scope, ["a"])
    assert store.get(scope, ["a"]) == []


def test_pgvector_search_order_scope_and_filters(pg_vector) -> None:
    store, scope, _ = pg_vector
    other = Scope(org=scope.org, space=f"{scope.space}-other", user=scope.user)
    store.insert(
        scope,
        [
            VectorRecord(
                id="x",
                vector=_vector(0),
                metadata={
                    "user_metadata.color": "red",
                    "user_metadata.priority": 9,
                    "tags": ["work"],
                },
            ),
            VectorRecord(
                id="y",
                vector=[0.8, 0.2, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                metadata={
                    "user_metadata.color": "blue",
                    "user_metadata.priority": 7,
                    "tags": ["work"],
                },
            ),
            VectorRecord(
                id="z",
                vector=_vector(1),
                metadata={
                    "user_metadata.color": "red",
                    "user_metadata.priority": 5,
                    "tags": ["home"],
                },
            ),
        ],
    )
    store.insert(other, [VectorRecord(id="x", vector=_vector(0))])
    filters = FilterGroup(
        FilterLogic.AND,
        [
            FilterClause("tags", FilterOp.CONTAINS, "work"),
            FilterGroup(
                FilterLogic.OR,
                [
                    FilterClause("color", FilterOp.EQ, "red"),
                    FilterClause("priority", FilterOp.GTE, 7),
                ],
            ),
            FilterGroup(
                FilterLogic.NOT,
                [FilterClause("color", FilterOp.EQ, "green")],
            ),
        ],
    )

    hits = store.search(
        scope,
        VectorQuery(vector=_vector(0), top_k=10, filters=filters),
    )

    assert [hit.id for hit in hits] == ["x", "y"]
    assert [hit.score for hit in hits] == sorted((hit.score for hit in hits), reverse=True)


def test_pgvector_distinguishes_scalar_equality_from_array_membership(pg_vector) -> None:
    store, scope, _ = pg_vector
    store.insert(
        scope,
        [
            VectorRecord(
                id="scalar",
                vector=_vector(0),
                metadata={"user_metadata.kind": "work"},
            ),
            VectorRecord(
                id="array",
                vector=_vector(0),
                metadata={"user_metadata.kind": ["work"]},
            ),
        ],
    )

    def query_ids(op):
        query = VectorQuery(
            vector=_vector(0),
            top_k=10,
            filters=FilterClause("kind", op, "work"),
        )
        return {hit.id for hit in store.search(scope, query)}

    assert query_ids(FilterOp.EQ) == {"scalar"}
    assert query_ids(FilterOp.CONTAINS) == {"array"}


def test_pgvector_none_mode_runs_against_preexisting_hnsw(pg_vector) -> None:
    store, scope, schema = pg_vector
    store.insert(
        scope,
        [
            VectorRecord(id="x", vector=_vector(0)),
            VectorRecord(id="y", vector=_vector(1)),
        ],
    )
    exact = PgVectorStore(
        dsn=PG_DSN,
        schema=schema,
        table="agent_memory_vectors",
        dim=DIM,
        index_type="none",
        auto_create_schema=False,
        create_extension=False,
    )
    try:
        hits = exact.search(scope, VectorQuery(vector=_vector(0), top_k=2))
    finally:
        exact.close()

    assert [hit.id for hit in hits] == ["x", "y"]


def test_pgvector_upsert_inserts_updates_and_preserves_scope_isolation(pg_vector) -> None:
    store, scope, _ = pg_vector
    other = Scope(org=scope.org, space=f"{scope.space}-other", user=scope.user)

    store.upsert(
        scope,
        [
            VectorRecord(id="u1", vector=_vector(0), metadata={"v": 1}),
            VectorRecord(id="u2", vector=_vector(1), metadata={"v": 1}),
        ],
    )
    store.upsert(other, [VectorRecord(id="u1", vector=_vector(2), metadata={"v": "other"})])
    store.upsert(
        scope,
        [
            VectorRecord(id="u1", vector=_vector(3), metadata={"v": 2}),
            VectorRecord(id="u1", vector=_vector(4), metadata={"v": 3}),
            VectorRecord(id="u3", vector=_vector(5), metadata={"v": 1}),
        ],
    )

    got_scope = {rec.id: rec for rec in store.get(scope, ["u1", "u2", "u3"])}
    assert set(got_scope) == {"u1", "u2", "u3"}
    assert got_scope["u1"].metadata == {"v": 3}
    assert got_scope["u1"].vector == pytest.approx(_vector(4))
    assert store.get(other, ["u1"])[0].metadata == {"v": "other"}


def _angle_vector(angle_deg: float) -> list[float]:
    rad = math.radians(angle_deg)
    vec = [0.0] * DIM
    vec[0] = math.cos(rad)
    vec[1] = math.sin(rad)
    vec[2] = 0.05 * math.sin(2.0 * rad)
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec]


def test_pgvector_ivfflat_post_load_index_search_and_recall() -> None:
    _require_postgres()
    import asyncpg

    schema = f"itest_ivf_{uuid.uuid4().hex[:12]}"
    store = PgVectorStore(
        dsn=PG_DSN,
        schema=schema,
        dim=DIM,
        index_type="ivfflat",
        ivfflat_lists=4,
        ivfflat_probes=1,
        ivfflat_max_probes=4,
    )
    scope = Scope(org="itest", space=uuid.uuid4().hex, user=uuid.uuid4().hex)
    other_scope = Scope(org="itest", space=f"{scope.space}-other", user=scope.user)
    idx_name = "agent_memory_vectors_embedding_ivfflat_idx"

    async def _fetch_ivfflat_indexdef() -> str | None:
        conn = await asyncpg.connect(PG_DSN, timeout=3)
        try:
            return await conn.fetchval(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = $1 AND indexname = $2",
                schema,
                idx_name,
            )
        finally:
            await conn.close()

    async def _explain_ivfflat_plan(qvec_text: str) -> str:
        conn = await asyncpg.connect(PG_DSN, timeout=3)
        try:
            async with conn.transaction():
                await conn.execute("SET LOCAL enable_seqscan = off")
                await conn.execute("SET LOCAL ivfflat.probes = 1")
                await conn.execute("SET LOCAL ivfflat.iterative_scan = relaxed_order")
                await conn.execute("SET LOCAL ivfflat.max_probes = 4")
                rows = await conn.fetch(
                    f"""
                    EXPLAIN (FORMAT TEXT)
                    WITH relaxed_results AS MATERIALIZED (
                        SELECT id, (embedding <=> $1::vector) AS _dist
                        FROM "{schema}"."agent_memory_vectors"
                        WHERE scope_org = $2 AND scope_space = $3 AND scope_user = $4
                        ORDER BY embedding <=> $5::vector
                        LIMIT 5
                    )
                    SELECT id, 1.0 - (_dist) AS score
                    FROM relaxed_results
                    ORDER BY _dist + 0
                    """,
                    qvec_text,
                    scope.org,
                    scope.space,
                    scope.user,
                    qvec_text,
                )
                return "\n".join(str(r[0]) for r in rows)
        finally:
            await conn.close()

    try:
        # 1. 空表初始化跳过自动建 IVFFlat 索引；空表显式 build_index() 必须拒绝
        store.health()
        assert asyncio.run(_fetch_ivfflat_indexdef()) is None
        with pytest.raises(ValidationError, match="empty table"):
            store.build_index()

        # 2. 先批量写入足够数据（远大于 lists=4），含目标 scope/filter 与隔离干扰项
        work_records: list[tuple[str, float]] = []
        batch_scope: list[VectorRecord] = []
        for idx in range(36):
            angle = float(idx * 2.5)
            kind = "work" if idx % 3 == 0 else "life"
            rec_id = f"doc-{idx:02d}"
            if kind == "work":
                work_records.append((rec_id, angle))
            batch_scope.append(
                VectorRecord(
                    id=rec_id,
                    vector=_angle_vector(angle),
                    metadata={"user_metadata.kind": kind, "user_metadata.seq": idx},
                )
            )
        batch_other = [
            VectorRecord(
                id=f"other-{idx:02d}",
                vector=_angle_vector(float(idx)),
                metadata={"user_metadata.kind": "work", "user_metadata.seq": idx},
            )
            for idx in range(12)
        ]
        store.upsert(scope, batch_scope)
        store.upsert(other_scope, batch_other)

        # 3. 数据写入后建 IVFFlat 索引并确认 pg_indexes 存在 USING ivfflat
        assert store.build_index() is True
        indexdef = asyncio.run(_fetch_ivfflat_indexdef())
        assert indexdef is not None and "USING ivfflat" in indexdef

        # 4. 关闭 seqscan 验证查询计划确实走 IVFFlat 索引且带外层 Sort 重排
        qvec = _angle_vector(0.0)
        qvec_text = "[" + ",".join(str(v) for v in qvec) + "]"
        plan = asyncio.run(_explain_ivfflat_plan(qvec_text))
        assert idx_name in plan, f"expected IVFFlat index scan in EXPLAIN plan:\n{plan}"
        assert "Sort" in plan, f"expected outer Sort re-ordering in EXPLAIN plan:\n{plan}"

        # 5. 真库执行 search() 与 recall(output_fields=["metadata"])（带高选择性过滤）
        query = VectorQuery(
            vector=qvec,
            top_k=5,
            filters=FilterClause("kind", FilterOp.EQ, "work"),
        )
        search_hits = store.search(scope, query)
        recall_hits = store.recall(scope, query, output_fields=["metadata"])
        expected_top5 = [rec_id for rec_id, _ in sorted(work_records, key=lambda item: item[1])[:5]]

        assert len(search_hits) == 5
        assert [hit.id for hit in search_hits] == [hit.id for hit in recall_hits]
        assert search_hits[0].id == expected_top5[0]
        assert [hit.score for hit in search_hits] == sorted(
            (hit.score for hit in search_hits), reverse=True
        )
        assert [hit.score for hit in recall_hits] == sorted(
            (hit.score for hit in recall_hits), reverse=True
        )
        assert all(hit.metadata.get("user_metadata.kind") == "work" for hit in recall_hits)
        assert all(not hit.id.startswith("other-") for hit in search_hits)

        # 6. 验证 rebuild=True 重建质心后检索仍正常
        assert store.build_index(rebuild=True) is True
        rebuilt_hits = store.search(scope, query)
        assert len(rebuilt_hits) == 5 and rebuilt_hits[0].id == expected_top5[0]
    finally:
        _drop_schema(store, schema)


def test_pgvector_recall_returns_metadata_in_one_query(pg_vector) -> None:
    """recall 在同一条 KNN SELECT 内回带 metadata，省掉再 get 的往返。

    与 search 对比：id/score 完全一致；recall 命中项额外携带写入时的 metadata。
    """
    store, scope, _ = pg_vector
    store.insert(
        scope,
        [
            VectorRecord(
                id="x",
                vector=_vector(0),
                metadata={"user_metadata.color": "red", "user_metadata.n": 1},
            ),
            VectorRecord(
                id="y",
                vector=[0.8, 0.2, 0, 0, 0, 0, 0, 0],
                metadata={"user_metadata.color": "blue"},
            ),
        ],
    )

    searched = store.search(scope, VectorQuery(vector=_vector(0), top_k=2))
    recalled = store.recall(
        scope,
        VectorQuery(vector=_vector(0), top_k=2),
        output_fields=["metadata"],
    )

    # recall 与 search 的 id/score 同源（同一条 KNN SELECT），分数方向一致
    assert [h.id for h in recalled] == [h.id for h in searched]
    assert [h.score for h in recalled] == pytest.approx([h.score for h in searched])
    assert [h.score for h in recalled] == sorted((h.score for h in recalled), reverse=True)
    # metadata 在命中项内回带，无需再发 get
    meta_by_id = {h.id: h.metadata for h in recalled}
    assert meta_by_id["x"] == {"user_metadata.color": "red", "user_metadata.n": 1}
    assert meta_by_id["y"] == {"user_metadata.color": "blue"}


def test_pgvector_recall_without_output_fields_returns_empty_metadata(pg_vector) -> None:
    """output_fields 不含 metadata 时返回 ScoredHit，metadata 为空 dict。"""
    store, scope, _ = pg_vector
    store.insert(
        scope,
        [VectorRecord(id="x", vector=_vector(0), metadata={"color": "red"})],
    )

    hits = store.recall(scope, VectorQuery(vector=_vector(0), top_k=1))
    assert len(hits) == 1
    assert hits[0].id == "x"
    assert hits[0].metadata == {}

    # None 与空列表同样视为不回带
    assert store.recall(scope, VectorQuery(vector=_vector(0), top_k=1), None)[0].metadata == {}
    assert store.recall(scope, VectorQuery(vector=_vector(0), top_k=1), [])[0].metadata == {}


def test_pgvector_recall_scope_isolation_and_filters(pg_vector) -> None:
    """recall 同样受 scope 隔离与 filters 下推约束，与 search 语义一致。"""
    store, scope, _ = pg_vector
    other = Scope(org=scope.org, space=f"{scope.space}-other", user=scope.user)
    store.insert(
        scope,
        [
            VectorRecord(
                id="red",
                vector=_vector(0),
                metadata={"user_metadata.color": "red"},
            ),
            VectorRecord(
                id="blue",
                vector=_vector(0),
                metadata={"user_metadata.color": "blue"},
            ),
        ],
    )
    store.insert(
        other,
        [
            VectorRecord(
                id="red",
                vector=_vector(0),
                metadata={"user_metadata.color": "green"},
            )
        ],
    )

    # scope 隔离：不跨 scope 命中
    recalled = store.recall(
        scope,
        VectorQuery(vector=_vector(0), top_k=10),
        output_fields=["metadata"],
    )
    assert {h.id for h in recalled} == {"red", "blue"}

    # filters 下推：recall 同 search 一样在 top-k 前编译 FilterExpr
    filtered = store.recall(
        scope,
        VectorQuery(
            vector=_vector(0),
            top_k=10,
            filters=FilterClause("color", FilterOp.EQ, "red"),
        ),
        output_fields=["metadata"],
    )
    assert {h.id for h in filtered} == {"red"}
    assert filtered[0].metadata == {"user_metadata.color": "red"}


def test_pgvector_recall_ignores_unknown_output_fields(pg_vector) -> None:
    """output_fields 仅认 metadata，未知值忽略并记日志，命中结果不受影响。"""
    store, scope, _ = pg_vector
    store.insert(
        scope,
        [VectorRecord(id="x", vector=_vector(0), metadata={"color": "red"})],
    )

    # 未知字段与 metadata 并列传入：不抛错，metadata 仍正常回带
    hits = store.recall(
        scope,
        VectorQuery(vector=_vector(0), top_k=1),
        output_fields=["metadata", "vector", "embedding"],
    )

    assert len(hits) == 1
    assert hits[0].id == "x"
    assert hits[0].metadata == {"color": "red"}


def test_postgres_maintenance_compare_exchange_preserves_expiry_and_conflicts(pg_kv, pg_kv_schema):
    import asyncpg

    store, scope = pg_kv

    async def expiry():
        connection = await asyncpg.connect(PG_DSN, timeout=3)
        try:
            # The schema is generated by this test fixture, independent of store internals.
            statement = (
                f'SELECT expires_at FROM "{pg_kv_schema}"."agent_memory_kv" '
                'WHERE scope_org=$1 AND scope_space=$2 AND scope_user=$3 '
                'AND scope_agent=$4 AND scope_session=$5 AND key=$6'
            )
            return await connection.fetchval(
                statement,
                scope.org,
                scope.space,
                scope.user,
                scope.agent,
                scope.session,
                "maintenance",
            )
        finally:
            await connection.close()

    store.insert(scope, "maintenance", b"plaintext", ttl=30)
    before = asyncio.run(expiry())
    assert before is not None
    assert store.compare_exchange(scope, "maintenance", b"plaintext", b"ciphertext")
    after = asyncio.run(expiry())
    assert before == after
    assert not store.compare_exchange(scope, "maintenance", b"plaintext", None)
    assert store.get(scope, "maintenance") == b"ciphertext"
    assert store.compare_exchange(scope, "maintenance", b"ciphertext", None)
    assert not store.exists(scope, "maintenance")
