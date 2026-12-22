"""MariaDB vector adapter: SQL shapes, metric mapping, gates and batch contracts."""

from __future__ import annotations

# pylint: disable=protected-access  # White-box assertions cover gates and write batching.
import struct
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.errors import (
    ConflictError,
    HealthCheckError,
    NotFoundError,
    ValidationError,
)
from jiuwen_memory.common.type_def import (
    FilterClause,
    FilterOp,
    Scope,
)
from jiuwen_memory.config import AssemblyContext
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource
from jiuwen_memory.storage.bootstrap import register_backends
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.types import VectorQuery, VectorRecord
from jiuwen_memory.storage.vector import VectorProducer
from jiuwen_memory.storage.vector_impl.mariadb_vector import MariaDBVectorStore
from tests.unit.storage.mysql_fixtures import (
    RecordingConnection,
    RecordingCursor,
    RecordingPool,
    RoutedCursor,
    bind_cursor,
)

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
    assert store.resource_descriptor() == "example.invalid:3306/memory/agent_memory_vectors"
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
        {"dim": 15_613},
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


@pytest.mark.parametrize(("version", "comment", "error"), [
    ("8.4.3", "MySQL Community Server", "target"),
    ("10.11.9-MariaDB", "MariaDB Server", "11.7"),
])
def test_unsupported_server_rejected_before_creating_database(version, comment, error):
    store = make_store()
    cursor = RecordingCursor(one=[(version, comment, 0, "memory", "agent_memory_vectors")])
    conn = RecordingConnection(cursor)

    def connect(**options):
        if "database" in options:
            raise Exception(1049, "unknown database")
        return conn

    with pytest.raises(ValidationError, match=error):
        store._connect(SimpleNamespace(connect=connect), store._connect_kwargs(DSN))
    assert not calls(cursor, "create")
    assert not conn.open


@pytest.mark.parametrize(
    "distances",
    [
        (0.0, 1e-30),
        (2.0**64, 0.0),
        (None, None),
        (float("inf"), 1e-30),
        (True, 1e-30),
        (2.0**64,),
        None,
    ],
)
def test_l2_rejects_inaccurate_native_distance_before_serving(distances):
    store = make_store(metric_type="L2")
    cursor = RecordingCursor(one=[distances])
    with pytest.raises(ValidationError, match="L2"):
        store._check_l2_distance(cursor)


def test_l2_probe_accepts_float64_rounding_tolerance():
    store = make_store(metric_type="L2")
    tiny = struct.unpack("<f", struct.pack("<f", 1e-30))[0]
    cursor = RecordingCursor(one=[(2.0**64, tiny * (1.0 + 1e-9))])
    store._check_l2_distance(cursor)


def test_l2_inaccurate_server_rejected_before_creating_database():
    store = make_store(metric_type="L2")
    cursor = RecordingCursor(
        one=[
            ("11.7.2-MariaDB", "MariaDB Server", 0, "memory", "agent_memory_vectors"),
            (0.0, 0.0),
        ]
    )
    conn = RecordingConnection(cursor)

    def connect(**options):
        if "database" in options:
            raise Exception(1049, "unknown database")
        return conn

    with pytest.raises(ValidationError, match="L2"):
        store._connect(SimpleNamespace(connect=connect), store._connect_kwargs(DSN))
    assert not calls(cursor, "create")
    assert not conn.open


# -- schema DDL 与预存表校验 ---------------------------------------------------------- #


def test_schema_ddl_is_exact_scan_only():
    store = make_store()
    cursor = RecordingCursor()
    store._create_schema_objects(cursor)
    table_sql, _ = cursor.calls[0]
    assert table_sql.startswith(f"create table if not exists {store._table_ref} (")
    assert "embedding vector(3) not null" in table_sql
    assert "metadata json not null" in table_sql
    assert "collate=utf8mb4_nopad_bin" in table_sql
    assert (
        "primary key (scope_org, scope_space, scope_user, scope_agent, scope_session, id)"
        in table_sql
    )
    # 仅精确扫描：不存在 VECTOR INDEX 语句。
    assert not calls(cursor, "create vector index")


@pytest.mark.parametrize("column_type", [None, "blob", "vector(7)", "other_vector(3)"])
def test_preexisting_embedding_type_must_match_exactly(column_type):
    store = make_store()
    cursor = RecordingCursor(one=[(column_type, "NO")] if column_type else [])
    with pytest.raises(ValidationError, match="embedding"):
        store._validate_embedding_dim(cursor)
    sql, params = cursor.calls[0]
    assert "information_schema.columns" in sql and "column_name = 'embedding'" in sql
    assert params == ("memory", "memory", "agent_memory_vectors", "agent_memory_vectors")


def test_preexisting_embedding_type_accepts_matching_dimension():
    store = make_store()
    store._validate_embedding_dim(RecordingCursor(one=[("vector(3)", "NO")]))


def _valid_shape_routes(
    *,
    metadata_row=("longtext", "NO", "utf8mb4", 1),
    show_create=None,
    unique_indexes=None,
):
    pk_rows = [
        ("scope_org", None, "utf8mb4_nopad_bin", "varchar", 120),
        ("scope_space", None, "utf8mb4_nopad_bin", "varchar", 120),
        ("scope_user", None, "utf8mb4_nopad_bin", "varchar", 120),
        ("scope_agent", None, "utf8mb4_nopad_bin", "varchar", 120),
        ("scope_session", None, "utf8mb4_nopad_bin", "varchar", 120),
        ("id", None, "utf8mb4_nopad_bin", "varchar", 165),
    ]
    return {
        "select column_name from information_schema.columns": [
            (col,) for col in MariaDBVectorStore.EXPECTED_SHAPE_COLUMNS
        ],
        "s.index_name = 'primary'": pk_rows,
        "select engine from information_schema.tables": ("InnoDB",),
        "non_unique = 0 and index_name <> 'primary'": unique_indexes or [],
        "column_name = 'embedding'": ("vector(3)", "NO"),
        "column_name = 'metadata'": metadata_row,
        "show create table": show_create,
    }


def test_validate_existing_shape_accepts_check_constraints_and_ddl_fallback():
    store = make_store()
    direct = RoutedCursor(_valid_shape_routes(metadata_row=("longtext", "NO", "utf8mb4", 1)))
    store._validate_existing_shape(direct)
    assert not calls(direct, "show create table")

    inline_ddl = (
        "CREATE TABLE `agent_memory_vectors` (\n"
        "  `metadata` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL "
        "CHECK (json_valid(`metadata`)),\n"
        ") ENGINE=InnoDB"
    )
    named_ddl = (
        "CREATE TABLE `agent_memory_vectors` (\n"
        "  `metadata` longtext NOT NULL,\n"
        "  CONSTRAINT `chk_meta` CHECK (json_valid(`metadata`))\n"
        ") ENGINE=InnoDB"
    )
    for ddl in (inline_ddl, named_ddl):
        cursor = RoutedCursor(
            _valid_shape_routes(
                metadata_row=("longtext", "NO", "utf8mb4", 0),
                show_create=("agent_memory_vectors", ddl),
            )
        )
        store._validate_existing_shape(cursor)
        assert len(calls(cursor, "show create table")) == 1


@pytest.mark.parametrize(
    ("metadata_row", "ddl"),
    [
        (("longtext", "NO", "utf8mb3", 1), None),
        (("longtext", "YES", "utf8mb4", 1), None),
        (("longtext", "NO", "utf8mb4", 0), "CREATE TABLE `t` (\n  `metadata` longtext NOT NULL\n)"),
        (
            ("longtext", "NO", "utf8mb4", 0),
            "CREATE TABLE `t` (\n"
            "  `metadata` longtext NOT NULL COMMENT 'CHECK (json_valid(`metadata`))'\n)",
        ),
        (
            ("longtext", "NO", "utf8mb4", 0),
            "CREATE TABLE `t` (\n"
            "  `metadata` longtext NOT NULL CHECK (json_valid(`metadata`) OR 1=1)\n)",
        ),
    ],
)
def test_validate_existing_shape_rejects_invalid_metadata_constraints(metadata_row, ddl):
    store = make_store()
    cursor = RoutedCursor(
        _valid_shape_routes(
            metadata_row=metadata_row,
            show_create=("agent_memory_vectors", ddl) if ddl is not None else None,
        )
    )
    with pytest.raises(ValidationError, match="metadata"):
        store._validate_existing_shape(cursor)


def test_validate_existing_shape_rejects_narrow_unique_index():
    store = make_store()
    cursor = RoutedCursor(
        _valid_shape_routes(unique_indexes=[("uniq_id_only", "id", None)])
    )
    with pytest.raises(ValidationError, match="unique index"):
        store._validate_existing_shape(cursor)


class BatchCursor(RecordingCursor):
    def executemany(self, statement, rows):
        for row in rows:
            self.execute(statement, row)


def test_insert_binds_float32_bytes_and_metadata_json():
    store = make_store()
    cursor = BatchCursor()
    bind_cursor(store, cursor)
    store.insert(
        SCOPE,
        [VectorRecord(id="u1", vector=[1.0, -2.0, 3.0], metadata={"unit_id": "mem1"})],
    )
    insert_sql, params = calls(cursor, "insert into")[0]
    assert "vec_fromtext" not in insert_sql
    assert params == (*SCOPE_PARAMS, "u1", packed([1.0, -2.0, 3.0]), '{"unit_id":"mem1"}')


def test_insert_duplicate_key_is_reported_as_conflict():
    store = make_store()
    cursor = BatchCursor(failures={"insert into": RuntimeError(1062, "duplicate")})
    bind_cursor(store, cursor)
    with pytest.raises(ConflictError):
        store.insert(SCOPE, [VectorRecord(id="u1", vector=[1.0, 2.0, 3.0])])


@pytest.mark.parametrize(
    "vector",
    [
        [1.0],
        [0.0, 0.0, 0.0],
        [1.0, float("nan"), 0.0],
        [1.0, 0.0, 1e40],
        [-1e-100, 0, 1e-100],
        [1e-30, 0, 0],
        [1e30, 0, 0],
    ],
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


def test_update_missing_id_is_not_found():
    store = make_store()
    cursor = RecordingCursor(rowcounts=[0])
    bind_cursor(store, cursor)
    with pytest.raises(NotFoundError):
        store.update(SCOPE, [VectorRecord(id="gone", vector=[1.0, 2.0, 3.0])])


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
    assert params == (packed([1.0, 0.0, 0.0]), *SCOPE_PARAMS, bytes(12), 2.0**-63, 2.0**63, 5)


def test_search_orders_tied_rows_by_id_then_write_scope():
    store = make_store()
    cursor = RecordingCursor(batches=[[("u1", 0.1)]])
    bind_cursor(store, cursor)
    store.search(SCOPE, VectorQuery(vector=[1.0, 0.0, 0.0]))
    statement = calls(cursor, "select id")[0][0]
    # A parent-scope query can match the same id in several child scopes; the LIMIT cut
    # must not depend on the scan order, so the scope columns belong to the sort key.
    assert (
        "order by distance asc, id asc, scope_org, scope_space, scope_user, scope_agent, "
        "scope_session limit %s" in statement
    ), statement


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
    [(statement, _)] = cursor.calls
    assert statement.startswith("select id") and "metadata" in statement
    assert "vec_totext" not in statement

    plain = RecordingCursor(batches=[[("u1", 0.2)]])
    bind_cursor(store, plain)
    hits = store.recall(SCOPE, VectorQuery(vector=[1.0, 0.0, 0.0]), output_fields=[])
    assert hits[0].metadata == {}


def test_search_returns_metadata_only_when_requested():
    store = make_store()
    row = ("u1", 0.25, '{"entity_vector_owner_id":"e1"}')
    with_meta = RecordingCursor(batches=[[row]])
    bind_cursor(store, with_meta)
    hits = store.search(SCOPE, VectorQuery(vector=[1.0, 0.0, 0.0], return_metadata=True))
    assert hits[0].metadata == {"entity_vector_owner_id": "e1"}
    assert ", metadata from" in calls(with_meta, "select id")[0][0]

    without_meta = RecordingCursor(batches=[[("u1", 0.25)]])
    bind_cursor(store, without_meta)
    plain = store.search(SCOPE, VectorQuery(vector=[1.0, 0.0, 0.0], return_metadata=False))
    assert plain[0].metadata is None
    assert ", metadata from" not in calls(without_meta, "select id")[0][0]


def test_insert_for_relocation_retries_identical_float32_and_rejects_type_mismatch():
    store = make_store()
    record = VectorRecord(id="u1", vector=[0.123456789, -0.5, 0.25], metadata={"flag": True})
    stored_bytes = packed(record.vector)
    cursor = BatchCursor(
        batches=[[("u1", stored_bytes, '{"flag": true}')]],
        failures={"insert into": RuntimeError(1062, "duplicate")},
    )
    bind_cursor(store, cursor)
    store.insert_for_relocation(SCOPE, [record])

    mismatched = BatchCursor(
        batches=[[("u1", stored_bytes, '{"flag": 1}')]],
        failures={"insert into": RuntimeError(1062, "duplicate")},
    )
    bind_cursor(store, mismatched)
    with pytest.raises(ConflictError):
        store.insert_for_relocation(SCOPE, [record])


def test_health_probes_required_columns_and_classifies_errors():
    store = make_store()
    ok_cursor = RecordingCursor()
    bind_cursor(store, ok_cursor)
    store.health()
    sql, _ = ok_cursor.calls[0]
    assert sql.startswith("select ") and sql.endswith(" limit 0")
    for column in MariaDBVectorStore.EXPECTED_SHAPE_COLUMNS:
        assert f"`{column}`" in sql

    val_cursor = RecordingCursor(failures={"select": ValidationError("bad metadata schema")})
    bind_cursor(store, val_cursor)
    with pytest.raises(ValidationError, match="bad metadata schema"):
        store.health()

    err_cursor = RecordingCursor(failures={"select": RuntimeError("table dropped")})
    bind_cursor(store, err_cursor)
    with pytest.raises(HealthCheckError, match="RuntimeError"):
        store.health()


# -- 点查 / 删除 / unit 反查 ---------------------------------------------------------- #


def test_get_reads_raw_float32_bytes_for_exact_roundtrip():
    """搬迁的幂等复制依赖 float32 原始字节的精确往返。"""
    store = make_store()
    original = [0.123456789, -0.987654321, 0.000123456789]
    raw = packed(original)
    cursor = RecordingCursor(batches=[[("u1", raw, '{"unit_id":"mem1"}')]])
    bind_cursor(store, cursor)
    records = store.get(SCOPE, ["u1"])
    assert records[0].id == "u1" and records[0].metadata == {"unit_id": "mem1"}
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
    assert "json_type(json_extract(metadata, %s)) = 'string'" in statement
    assert "binary json_unquote(json_extract(metadata, %s)) in" in statement
    assert params == ('$."unit_id"', *SCOPE_PARAMS, '$."unit_id"', '$."unit_id"', "mem1")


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


def test_dsn_rotation_keeps_old_pool_until_its_last_transaction_returns(monkeypatch):
    source = DictConfigSource()
    store = make_store(config_source=source)
    old, new = RecordingPool(), RecordingPool()
    # 运行期只放行同位置的凭据轮换：主机、端口和库名不变，仅账号口令变化。
    rotated = DSN.replace("user:secret", "rotated:fresh")
    assert rotated != DSN
    pools = {DSN: old, rotated: new}
    monkeypatch.setattr(store, "_new_pool", pools.__getitem__)

    with store.transaction() as old_cursor:
        source.put("vector_store.dsn", rotated)
        with store.transaction() as fresh_cursor:
            assert fresh_cursor is new.connection.recording_cursor
            assert old.closed == 0
        assert old_cursor is old.connection.recording_cursor and old.closed == 0
    assert old.closed == 1

    with store.transaction() as fresh_cursor:
        assert fresh_cursor is new.connection.recording_cursor and new.closed == 0
    store.close()
    store.close()
    assert (old.closed, new.closed) == (1, 1)


@pytest.mark.parametrize(
    "rotated",
    [
        "mariadb://user:secret@replica.invalid:3306/memory",
        "mariadb://user:secret@example.invalid:3307/memory",
        "mariadb://user:secret@example.invalid:3306/other_db",
    ],
)
def test_dsn_rotation_across_locations_is_rejected(monkeypatch, rotated):
    """向量表的语句目标与资源描述符绑定构造期位置，换主机/端口/库须重新装配。"""
    store = make_store()
    monkeypatch.setattr(
        "jiuwen_memory.config.binding.resolve_connection_url",
        lambda *args, **kwargs: rotated,
    )
    with pytest.raises(ValidationError, match="物理位置"):
        store._resolved_dsn()
