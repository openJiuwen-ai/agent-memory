"""MariaDB vector adapter: SQL shapes, metric mapping, gates and batch contracts."""

from __future__ import annotations

# pylint: disable=protected-access  # White-box assertions cover gates and write batching.
import struct

import pytest

from jiuwen_memory.common.errors import (
    ConflictError,
    NotFoundError,
    ValidationError,
)
from jiuwen_memory.common.type_def import (
    FilterClause,
    FilterOp,
    Scope,
)
from jiuwen_memory.config import AssemblyContext
from jiuwen_memory.storage.bootstrap import register_backends
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.types import VectorQuery, VectorRecord
from jiuwen_memory.storage.vector import VectorProducer
from jiuwen_memory.storage.vector_impl.mariadb_vector import MariaDBVectorStore
from tests.unit.storage.mariadb_fixtures import RecordingCursor, RoutedCursor, bind_cursor

pytestmark = pytest.mark.unit
SCOPE = Scope(org="org", space="space", user="user", agent="agent", session="session")
SCOPE_PARAMS = ("org", "space", "user", "agent", "session")
DSN = "mariadb://user:secret@example.invalid:3306/memory"


def make_store(**kwargs):
    kwargs.setdefault("dsn", DSN)
    kwargs.setdefault("dim", 3)
    return MariaDBVectorStore(**kwargs)


def calls(cursor, prefix: str):
    return [c for c in cursor.calls if c[0].startswith(prefix)]


def packed(values) -> bytes:
    return struct.pack(f"<{len(values)}f", *values)


# -- 注册与装配 ------------------------------------------------------------------- #


def test_registered_factory_is_lazy_and_validates_required_parameters():
    register_backends()
    assert "mariadb" in VectorProducer.known()
    with pytest.raises(ValidationError, match="dsn"):
        VectorProducer.build("mariadb", {"dim": 3}, AssemblyContext())
    store = VectorProducer.build(
        "mariadb",
        {"dsn": DSN, "dim": 3, "auto_create_schema": "false", "pool_timeout": 0.25},
        AssemblyContext(),
    )
    assert isinstance(store, MariaDBVectorStore)
    assert store.connection_budget() == 8
    assert store.resource_descriptor() == "example.invalid:3306/memory/memory/agent_memory_vectors"
    assert "secret" not in store.resource_descriptor()
    assert store._auto_create_schema is False
    assert store.score_higher_is_better() is True
    assert store.store_type().value == "vector"
    assert StoreCapability.RESOURCE_DESCRIPTOR in store.capabilities()
    assert StoreCapability.SHARD_PREFILTER in store.capabilities()
    assert StoreCapability.UNIT_RECORD_LOOKUP in store.capabilities()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"metric_type": "IP"},
        {"metric_type": "wrong"},
        {"dim": 0},
        {"dim": -1},
        {"dim": True},
        {"dim": 1.5},
        {"dim": 16001},
        {"pool_min_size": 10, "pool_max_size": 2},
        {"connect_timeout": float("inf")},
        {"pool_timeout": -1},
        {"pool_ping_idle_seconds": -1},
        {"ssl_verify": True},
        {"table": "a" * 65},
    ],
)
def test_invalid_configuration_fails_before_connection(kwargs):
    with pytest.raises(ValidationError):
        make_store(**kwargs)


# -- 服务器门禁（仅精确扫描：≥11.7 的 MariaDB；非 MariaDB 硬拒绝） -------------------- #


def test_server_gate_rejects_non_mariadb_and_old_versions():
    store = make_store()

    mysql = RecordingCursor(one=[("8.4.3",)])
    with pytest.raises(ValidationError, match="MariaDB"):
        store._require_vector_server(mysql)

    old = RecordingCursor(one=[("10.11.9-MariaDB",)])
    with pytest.raises(ValidationError, match="11.7"):
        store._require_vector_server(old)

    ok = RecordingCursor(one=[("11.7.2-MariaDB",)])
    assert store._require_vector_server(ok) == (11, 7, 2)


# -- schema DDL 与预存表校验 ---------------------------------------------------------- #


def test_schema_ddl_is_exact_scan_only():
    store = make_store()
    cursor = RecordingCursor(one=[("11.7.2-MariaDB",)])
    store._create_schema_objects(cursor)
    table_sql, _ = cursor.calls[1]
    assert table_sql.startswith(f"create table if not exists {store._table_ref} (")
    assert "embedding vector(3) not null" in table_sql
    assert "metadata json not null" in table_sql
    assert "collate=utf8mb4_bin" in table_sql
    assert (
        "primary key (scope_org, scope_space, scope_user, scope_agent, scope_session, id)"
        in table_sql
    )
    # 仅精确扫描：不存在 VECTOR INDEX 语句。
    assert not calls(cursor, "create vector index")


def test_preexisting_table_dimension_is_validated_with_show_create():
    """预存表维度校验：解析失败与维度不符都拒绝放行，维度一致则通过。"""
    store = make_store()

    def cursor_with(show_create: str) -> RoutedCursor:
        return RoutedCursor({
            "select version()": ("11.7.2-MariaDB",),
            "select table_name from information_schema.tables": [("agent_memory_vectors",)],
            "information_schema.columns": [
                ("id",), ("embedding",), ("metadata",), ("scope_org",), ("scope_space",),
                ("scope_user",), ("scope_agent",), ("scope_session",),
            ],
            "index_name = 'primary'": [
                (name,) for name in
                ("scope_org", "scope_space", "scope_user", "scope_agent", "scope_session", "id")
            ],
            "select table_collation": [("utf8mb4_bin",)],
            "show create table": [("agent_memory_vectors", show_create)],
        })

    with pytest.raises(ValidationError, match="维度"):
        vector7 = "CREATE TABLE `t` (embedding vector(7) NOT NULL)"
        store._require_existing_table(cursor_with(vector7))
    # 解析失败不放行（防静默错配），与维度不一致是两条不同报错。
    with pytest.raises(ValidationError, match="无法从表定义解析"):
        store._require_existing_table(cursor_with("CREATE TABLE `t` (v blob NOT NULL)"))
    store._require_existing_table(cursor_with("CREATE TABLE `t` (`embedding` vector(3) NOT NULL)"))

    with pytest.raises(ValidationError, match="不存在"):
        store._require_existing_table(RoutedCursor({
            "select version()": ("11.7.2-MariaDB",),
        }))


def test_insert_binds_float32_bytes_and_metadata_json():
    store = make_store()
    cursor = RecordingCursor(batches=[[("exists-id",)]], rowcounts=[])
    bind_cursor(store, cursor)
    cursor.failures.clear()  # 预检返回空集（batches 为空时 fetchall 走默认 []）
    cursor.batches.clear()
    cursor.calls.clear()
    store.insert(
        SCOPE,
        [VectorRecord(id="u1", vector=[1.0, -2.0, 3.0], metadata={"unit_id": "mem1"})],
    )
    insert_sql, params = calls(cursor, "insert into")[0]
    assert "vec_fromtext" not in insert_sql
    assert params[:8] == (*SCOPE_PARAMS, "u1", packed([1.0, -2.0, 3.0]), '{"unit_id":"mem1"}')


def test_insert_preflight_detects_existing_ids_as_conflict():
    store = make_store()
    cursor = RecordingCursor(batches=[[("u1",)]])
    bind_cursor(store, cursor)
    with pytest.raises(ConflictError):
        store.insert(SCOPE, [VectorRecord(id="u1", vector=[1.0, 2.0, 3.0])])
    statement, params = calls(cursor, "select id")[0]
    assert "`key`" not in statement and "id in (%s)" in statement
    assert params == (*SCOPE_PARAMS, "u1")


@pytest.mark.parametrize(
    "vector",
    [[1.0], [0.0, 0.0, 0.0], [1.0, float("nan"), 0.0], [1.0, 0.0, 1e40]],
)
def test_bad_vectors_fail_before_connection(vector):
    store = make_store()
    cursor = RecordingCursor()
    bind_cursor(store, cursor)
    with pytest.raises(ValidationError):
        store.insert(SCOPE, [VectorRecord(id="u1", vector=vector)])
    assert cursor.calls == []


def test_insert_validates_namespace_lengths_before_any_sql():
    store = make_store()
    cursor = RecordingCursor()
    bind_cursor(store, cursor)
    with pytest.raises(ValidationError, match="MariaDB"):
        store.insert(SCOPE, [VectorRecord(id="u" * 166, vector=[1.0, 2.0, 3.0])])
    assert cursor.calls == []


def test_ensure_validates_dimension_on_preexisting_table():
    """auto_create_schema=true 且表已存在时，同样要做维度校验（防静默错配）。"""
    store = make_store()
    cursor = RoutedCursor({
        "select version()": ("11.7.2-MariaDB",),
        "select table_name from information_schema.tables": [("agent_memory_vectors",)],
        "information_schema.columns": [
            ("id",), ("embedding",), ("metadata",), ("scope_org",), ("scope_space",),
            ("scope_user",), ("scope_agent",), ("scope_session",),
        ],
        "index_name = 'primary'": [
            (name,) for name in
            ("scope_org", "scope_space", "scope_user", "scope_agent", "scope_session", "id")
        ],
        "select table_collation": [("utf8mb4_bin",)],
        "show create table": [
            ("agent_memory_vectors", "CREATE TABLE `t` (embedding vector(7) NOT NULL)")
        ],
    })
    with pytest.raises(ValidationError, match="维度"):
        store._create_schema_idempotent(cursor)


def test_update_missing_id_leaves_batch_untouched():
    store = make_store()
    cursor = RecordingCursor(batches=[[("u1",)]])
    bind_cursor(store, cursor)
    with pytest.raises(NotFoundError):
        store.update(SCOPE, [VectorRecord(id="gone", vector=[1.0, 2.0, 3.0])])
    assert calls(cursor, "update") == []


def test_update_missing_after_preflight_is_not_found():
    """预检通过但行在写入前被并发删除：逐行 rowcount=0 必须报 NotFoundError，
    不得静默成功且未写任何行（vector.py 契约：id 不存在时报缺失）。"""
    store = make_store()
    cursor = RecordingCursor(batches=[[("u1",)]], rowcounts=[1, 0])
    bind_cursor(store, cursor)
    with pytest.raises(NotFoundError):
        store.update(SCOPE, [VectorRecord(id="u1", vector=[1.0, 2.0, 3.0])])


def test_duplicate_ids_in_batch_fail_before_connection():
    store = make_store()
    cursor = RecordingCursor()
    bind_cursor(store, cursor)
    records = [
        VectorRecord(id="u1", vector=[1.0, 2.0, 3.0]),
        VectorRecord(id="u1", vector=[4.0, 5.0, 6.0]),
    ]
    with pytest.raises(ConflictError):
        store.insert(SCOPE, records)
    with pytest.raises(ValidationError):
        store.update(SCOPE, records)
    assert cursor.calls == []


# -- 检索路径（精确扫描 + 分数映射 + 过滤下推） ------------------------------------------ #


def test_search_cosine_maps_distance_to_higher_is_better():
    store = make_store()
    cursor = RecordingCursor(batches=[[("u1", 0.2)]])
    bind_cursor(store, cursor)
    hits = store.search(SCOPE, VectorQuery(vector=[1.0, 0.0, 0.0], top_k=5))
    assert [(h.id, h.score) for h in hits] == [("u1", pytest.approx(0.8))]
    statement, params = calls(cursor, "select id")[0]
    assert "vec_distance_cosine(embedding, %s) as distance" in statement
    assert "order by distance asc" in statement and "limit %s" in statement
    assert params == (packed([1.0, 0.0, 0.0]), *SCOPE_PARAMS, 5)


def test_search_l2_maps_euclidean_distance():
    store = make_store(metric_type="L2")
    cursor = RecordingCursor(batches=[[("u1", 3.0)]])
    bind_cursor(store, cursor)
    hits = store.search(SCOPE, VectorQuery(vector=[1.0, 0.0, 0.0]))
    assert hits[0].score == pytest.approx(1.0 / (1.0 + 3.0))
    assert "vec_distance_euclidean" in calls(cursor, "select id")[0][0]


def test_search_pushes_metadata_filters_before_limit():
    store = make_store()
    cursor = RecordingCursor(batches=[[("u1", 0.1)]])
    bind_cursor(store, cursor)
    query = VectorQuery(
        vector=[1.0, 0.0, 0.0],
        filters=FilterClause("unit_type", FilterOp.EQ, "fact"),
    )
    store.search(SCOPE, query)
    statement = calls(cursor, "select id")[0][0]
    assert "json_extract(metadata" in statement
    assert statement.index("where") < statement.index("order by") < statement.index("limit")


def test_recall_returns_metadata_in_same_query():
    store = make_store()
    cursor = RecordingCursor(batches=[[("u1", 0.2, '{"unit_id":"mem1"}')]])
    bind_cursor(store, cursor)
    hits = store.recall(SCOPE, VectorQuery(vector=[1.0, 0.0, 0.0]), output_fields=["metadata"])
    assert hits[0].id == "u1"
    assert hits[0].metadata == {"unit_id": "mem1"}
    statement = calls(cursor, "select id")[0][0]
    assert "metadata" in statement and "vec_totext" not in statement

    plain = RecordingCursor(batches=[[("u1", 0.2)]])
    bind_cursor(store, plain)
    hits = store.recall(SCOPE, VectorQuery(vector=[1.0, 0.0, 0.0]), output_fields=[])
    assert hits[0].metadata == {}


# -- 点查 / 删除 / unit 反查 ---------------------------------------------------------- #


def test_get_reads_vectors_from_raw_bytes():
    store = make_store()
    raw = packed([1.0, 2.0, 3.0])
    cursor = RecordingCursor(batches=[[("u1", raw, '{"unit_id":"mem1"}')]])
    bind_cursor(store, cursor)
    records = store.get(SCOPE, ["u1"])
    assert records[0].id == "u1"
    assert records[0].vector == [1.0, 2.0, 3.0]
    assert records[0].metadata == {"unit_id": "mem1"}
    assert "vec_totext" not in calls(cursor, "select id")[0][0]


def test_get_reads_raw_float32_bytes_for_exact_roundtrip():
    """get 必须按原始 float32 字节读回：VEC_ToText 的文本格式化只有 ~6 位有效
    数字，会让 VectorRecord 与写入前不相等，破坏搬迁的幂等复制比较。"""
    store = make_store()
    original = [0.123456789, -0.987654321, 0.000123456789]
    raw = packed(original)
    cursor = RecordingCursor(batches=[[("u1", raw, '{"unit_id":"mem1"}')]])
    bind_cursor(store, cursor)
    records = store.get(SCOPE, ["u1"])
    assert records[0].vector == list(struct.unpack("<3f", raw))
    assert records[0].vector != original  # float32 量化后本就与 float64 输入不同
    assert packed(records[0].vector) == raw  # 但字节级完全往返
    assert "vec_totext" not in calls(cursor, "select id")[0][0]


def test_get_with_empty_ids_never_connects():
    store = make_store()
    cursor = RecordingCursor()
    bind_cursor(store, cursor)
    assert store.get(SCOPE, []) == []
    assert store.delete(SCOPE, []) is None
    assert store.record_ids_for_units(SCOPE, []) == {}
    assert cursor.calls == []


def test_delete_and_unit_lookup_use_exact_scope():
    store = make_store()
    cursor = RecordingCursor()
    bind_cursor(store, cursor)
    store.delete(SCOPE, ["u1", "u2"])
    statement, params = calls(cursor, "delete from")[0]
    assert "id in (%s, %s)" in statement
    assert params == (*SCOPE_PARAMS, "u1", "u2")

    lookup = RecordingCursor(batches=[[("rec1", "mem1"), ("rec2", "mem1")]])
    bind_cursor(store, lookup)
    grouped = store.record_ids_for_units(SCOPE, ["mem1"])
    assert grouped == {"mem1": ["rec1", "rec2"]}
    statement, params = calls(lookup, "select id")[0]
    # JSON 路径走绑定参数（与过滤编译器同一注入面护栏）。
    assert "json_unquote(json_extract(metadata, %s))" in statement
    assert params == ('$."unit_id"', *SCOPE_PARAMS, '$."unit_id"', "mem1")


# -- 数学校验辅助 ------------------------------------------------------------------- #


def test_vector_bytes_rejects_non_finite_and_zero_cosine():
    store = make_store()
    with pytest.raises(ValidationError, match="维度"):
        store._vector_bytes([1.0, 2.0])
    with pytest.raises(ValidationError, match="finite"):
        store._vector_bytes([1.0, float("inf"), 0.0])
    with pytest.raises(ValidationError, match="zero"):
        store._vector_bytes([0.0, 0.0, 0.0])
    assert store._vector_bytes([1.0, -2.0, 3.0]) == packed([1.0, -2.0, 3.0])

    l2_store = make_store(metric_type="L2")
    assert l2_store._vector_bytes([0.0, 0.0, 0.0]) == packed([0.0, 0.0, 0.0])  # L2 允许零向量


def test_math_isfinite_guard_for_huge_dimensions():
    store = make_store(dim=16000)
    values = [0.5] * 16000
    assert len(store._vector_bytes(values)) == 16000 * 4
