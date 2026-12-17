"""真实 PostgreSQL/pgvector 后端的核心 CRUD、scope、过滤与排序回归。"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from dataclasses import replace

import pytest

from jiuwen_memory.common.errors import ConflictError, NotFoundError, PermissionDeniedError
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
