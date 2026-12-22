# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native MariaDB VECTOR contracts. Set MARIADB_TEST_DSN to use an isolated database."""

from __future__ import annotations

import math
import operator
import random
import struct
import uuid
from contextlib import closing
from dataclasses import replace
from urllib.parse import urlsplit, urlunsplit

import pytest

from jiuwen_memory.common.errors import (
    BackendError,
    ConflictError,
    HealthCheckError,
    NotFoundError,
    ValidationError,
)
from jiuwen_memory.common.type_def import FilterClause, FilterGroup, FilterLogic, FilterOp
from jiuwen_memory.common.type_def import filter as filter_types
from jiuwen_memory.config import Config
from jiuwen_memory.config.defaults import default_context
from jiuwen_memory.storage.bootstrap import register_backends
from jiuwen_memory.storage.shard_routing import RuleBasedShardResolver
from jiuwen_memory.storage.shard_search import LazyShardLocator
from jiuwen_memory.storage.store_manager import StoreManagerProducer
from jiuwen_memory.storage.types import VectorQuery, VectorRecord
from jiuwen_memory.storage.vector_impl.in_memory_vector_store import InMemoryVectorStore
from jiuwen_memory.storage.vector_impl.mariadb_vector import MariaDBVectorStore
from jiuwen_memory.storage.vector_impl.shard_routed_vector import ShardRoutedVectorStore
from tests.integration.storage.mysql_it_common import ADMIN_DSN, DSN, SCOPE

pytestmark = pytest.mark.integration


@pytest.fixture
def vector_table():
    return "it_vec_" + uuid.uuid4().hex


@pytest.fixture
def vec_store(vector_table):
    if not DSN:
        pytest.skip("MARIADB_TEST_DSN is required for MariaDB VECTOR integration")
    store = MariaDBVectorStore(dsn=DSN, dim=8, table=vector_table)
    try:
        store.health()
        yield store
    finally:
        try:
            with store.transaction() as cursor:
                cursor.execute(f"DROP TABLE IF EXISTS `{vector_table}`")
        finally:
            store.close()


def record(key, vector=None, **metadata):
    fields = {k if k == "unit_id" else f"user_metadata.{k}": v for k, v in metadata.items()}
    return VectorRecord(key, vector if vector is not None else [1.0] + [0.0] * 7, fields)


@pytest.fixture(params=["memory", "mariadb"])
def contract_vector(request):
    if request.param == "memory":
        return InMemoryVectorStore()
    return request.getfixturevalue("vec_store")


def test_vector_crud_and_filtered_top_k_contract(contract_vector):
    store = contract_vector
    wanted = record("wanted", [1.0, 1.0] + [0.0] * 6, keep=True)
    hidden = record("other", keep=False)
    other = replace(SCOPE, space="another-space")
    store.insert(SCOPE, [wanted, hidden])
    store.insert(other, [record(wanted.id, keep=True)])
    with pytest.raises(ConflictError):
        store.insert(SCOPE, [wanted])
    with pytest.raises(NotFoundError):
        store.update(SCOPE, [record("missing")])
    store.update(SCOPE, [wanted])
    assert store.get(SCOPE, ["missing", wanted.id]) == [wanted]
    query = VectorQuery(hidden.vector, top_k=1, filters=FilterClause("keep", FilterOp.EQ, True))
    [hit] = store.search(SCOPE, query)
    assert store.score_higher_is_better() and hit.id == wanted.id
    assert hit.score == pytest.approx(1.0 / math.sqrt(2.0))
    store.delete(SCOPE, [wanted.id, "missing"])
    assert store.search(SCOPE, query) == []
    assert [hit.id for hit in store.search(other, query)] == [wanted.id]


def test_crud_relocation_and_scope(vec_store):
    a = record("a", [0.123456789] * 8, unit_id="u")
    vec_store.insert_for_relocation(SCOPE, [a])
    [readback] = vec_store.get_for_relocation(SCOPE, ["a", "missing"])
    assert readback == replace(a, vector=list(struct.unpack("<8f", struct.pack("<8f", *a.vector))))
    assert vec_store.record_ids_for_units(SCOPE, ["u"]) == {"u": ["a"]}
    other = replace(SCOPE, session=SCOPE.session + " ")
    with pytest.raises(NotFoundError):
        vec_store.update(other, [record("a", unit_id="wrong-scope")])
    assert vec_store.get(SCOPE, ["a"]) == [readback]
    vec_store.insert(other, [record("a", unit_id=1)])
    assert vec_store.record_ids_for_units(other, ["1"]) == {}
    vec_store.update(SCOPE, [record("a", unit_id="u ")])
    assert vec_store.record_ids_for_units(SCOPE, ["u"]) == {}
    vec_store.delete(SCOPE, ["a", "missing"])
    assert vec_store.get(SCOPE, ["a"]) == []
    assert vec_store.get(other, ["a"]) == [record("a", unit_id=1)]


@pytest.mark.parametrize("value", [0.123456789, 1.0], ids=["rounded", "exact"])
def test_relocation_retry_compares_vectors_at_destination_precision(vec_store, value):
    source = InMemoryVectorStore()
    row = record("chunk", [value] * 8, unit_id="unit", rank=True)
    source.insert(SCOPE, [row])
    resolver = RuleBasedShardResolver(shards=["source", "target"], default_shard="source", rules=[])
    routed = ShardRoutedVectorStore(
        resolver=resolver,
        locator=LazyShardLocator("default"),
        mode="split",
        stores={"source": source, "target": vec_store},
    )
    routed.relocate_unit(SCOPE, "unit", "source", "target")
    routed.relocate_unit(SCOPE, "unit", "source", "target")
    [stored] = vec_store.get(SCOPE, [row.id])
    assert stored.vector == list(struct.unpack("<8f", struct.pack("<8f", *row.vector)))
    assert source.get(SCOPE, [row.id]) == [row]

    source.update(SCOPE, [replace(row, metadata={"unit_id": "unit", "user_metadata.rank": 1})])
    with pytest.raises(ConflictError):
        routed.relocate_unit(SCOPE, "unit", "source", "target")
    assert vec_store.get(SCOPE, [row.id]) == [stored]
    with pytest.raises(ConflictError):
        vec_store.insert(SCOPE, [row])


def test_parent_scope_point_operations_leave_child_records_untouched(vec_store):
    parent = replace(SCOPE, session="")
    child = record("child", unit_id="unit")
    vec_store.insert(SCOPE, [child])
    # The parent includes the child in search but cannot address the child's row by id.
    assert [hit.id for hit in vec_store.search(parent, VectorQuery(child.vector))] == ["child"]
    assert vec_store.get(parent, [child.id]) == []
    assert vec_store.record_ids_for_units(parent, ["unit"]) == {}
    with pytest.raises(NotFoundError):
        vec_store.update(parent, [record(child.id, unit_id="changed")])
    vec_store.delete(parent, [child.id])
    assert vec_store.get(SCOPE, [child.id]) == [child]


def test_later_batch_conflict_rolls_back_all_inserts_and_updates(vec_store):
    original = record("z", unit_id="original")
    vec_store.insert(SCOPE, [original])
    # Exceed PyMySQL's multi-row statement threshold before the final duplicate.
    rows = [record(str(i), note="a" * 6000) for i in range(200)]
    with pytest.raises(ConflictError):
        vec_store.insert(SCOPE, [*rows, original])
    assert vec_store.get(SCOPE, [r.id for r in rows]) == []
    with pytest.raises(NotFoundError):
        vec_store.update(SCOPE, [record("z", unit_id="changed"), record("zz-missing")])
    assert vec_store.get(SCOPE, ["z"]) == [original]


def test_exact_cosine_top_k_after_scope_and_metadata_filters(vec_store):
    check_filtered_top_k(vec_store, "COSINE")


def test_l2_numeric_range_and_filtered_top_k(vec_store, vector_table):
    # The same vector type exists in builds with different L2 arithmetic.
    with vec_store.transaction() as cursor:
        cursor.execute(
            "SELECT VEC_DISTANCE_EUCLIDEAN(VEC_FromText('[1e-30]'), VEC_FromText('[0]')), "
            "VEC_DISTANCE_EUCLIDEAN(VEC_FromText('[9223372036854775808]'), "
            "VEC_FromText('[-9223372036854775808]'))"
        )
        tiny, large = cursor.fetchone()
    with closing(MariaDBVectorStore(dsn=DSN, dim=8, table=vector_table, metric_type="L2")) as l2:
        tiny_ok = tiny == pytest.approx(1e-30, rel=1e-6, abs=0)
        large_ok = large == pytest.approx(2.0**64, rel=1e-6, abs=0)
        if not (tiny_ok and large_ok):
            with pytest.raises(ValidationError, match="L2"):
                l2.health()
            return
        check_filtered_top_k(l2, "L2")
        for label, near, far in [("small", 0.0, 1e-30), ("large", 2.0**63, -(2.0**63))]:
            scope = replace(SCOPE, session=label)
            query = [near] + [0.0] * 7
            l2.insert(scope, [record("a-far", [far] + [0.0] * 7), record("z-near", query)])
            assert [h.id for h in l2.search(scope, VectorQuery(query, top_k=1))] == ["z-near"]


def check_filtered_top_k(vec_store, metric):
    rng = random.Random(732)
    vectors = [[rng.uniform(-1, 1) for _ in range(8)] for _ in range(45)]
    query = [0.5] * 8
    rows = [record(str(i), v, keep=True, rank=i) for i, v in enumerate(vectors)]
    vec_store.insert(SCOPE, [*rows, record("filter-me", query, keep=False)])
    vec_store.insert(replace(SCOPE, space="other"), [record("cross-space", query, keep=True)])
    scope = replace(SCOPE, session="")
    request = VectorQuery(query, top_k=8, filters=FilterClause("keep", FilterOp.EQ, True))
    searched = vec_store.search(scope, request)
    hits = vec_store.recall(scope, request, output_fields=["metadata", "embedding"])

    def score(v):
        if metric == "L2":
            return 1.0 / (1.0 + math.dist(v, query))
        return sum(x * y for x, y in zip(v, query)) / (math.hypot(*v) * math.hypot(*query))

    expected = sorted(rows, key=lambda r: score(r.vector), reverse=True)[:8]
    assert [h.id for h in hits] == [r.id for r in expected]
    assert [h.score for h in hits] == pytest.approx([score(r.vector) for r in expected], abs=2e-6)
    assert [h.metadata for h in hits] == [r.metadata for r in expected]
    assert [h.id for h in searched] == [r.id for r in expected]
    assert [h.score for h in searched] == pytest.approx([h.score for h in hits])


def test_search_returns_entity_owner_only_when_metadata_is_requested(vec_store):
    row = VectorRecord("legacy#sf-key#sf0", [1.0] * 8, {"entity_vector_owner_id": "legacy#sf-key"})
    vec_store.insert(SCOPE, [row])
    [plain] = vec_store.search(SCOPE, VectorQuery(row.vector))
    [with_metadata] = vec_store.search(SCOPE, VectorQuery(row.vector, return_metadata=True))
    assert plain.metadata is None
    assert (with_metadata.id, with_metadata.score) == (plain.id, plain.score)
    assert with_metadata.metadata == row.metadata


def test_max_dimension_can_be_written_and_searched(vec_store, vector_table):
    table = vector_table + "_max"
    vector = [1.0] + [0.0] * 15_611
    with closing(MariaDBVectorStore(dsn=DSN, dim=len(vector), table=table)) as store:
        try:
            store.insert(SCOPE, [VectorRecord("max", vector)])
            assert [hit.id for hit in store.search(SCOPE, VectorQuery(vector))] == ["max"]
        finally:
            with vec_store.transaction() as cursor:
                cursor.execute(f"DROP TABLE IF EXISTS `{table}`")


def test_recall_without_metadata_preserves_hits(vec_store):
    vec_store.insert(SCOPE, [record("hit", label="stored")])
    query = VectorQuery([1.0] + [0.0] * 7)
    for options in ({}, {"output_fields": None}, {"output_fields": []},
                    {"output_fields": ["embedding"]}):
        hits = vec_store.recall(SCOPE, query, **options)
        assert [(h.id, h.score, h.metadata) for h in hits] == [("hit", 1.0, {})]


def test_nested_filter_groups_select_only_matching_rows(vec_store):
    vec_store.insert(SCOPE, [
        record("color", kind=["work"], color="red", priority=1),
        record("priority", kind=["work"], color="blue", priority=7),
        record("missing_color", kind=["work"], priority=7),
        record("neither", kind=["work"], color="blue", priority=1),
        record("excluded", kind=["work"], color="green", priority=9),
        record("scalar", kind="work", color="red", priority=9),
    ])
    expr = FilterGroup(FilterLogic.AND, [
        FilterClause("kind", FilterOp.CONTAINS, "work"),
        FilterGroup(FilterLogic.OR, [
            FilterClause("color", FilterOp.EQ, "red"),
            FilterClause("priority", FilterOp.GTE, 7),
        ]),
        FilterGroup(FilterLogic.NOT, [FilterClause("color", FilterOp.EQ, "green")]),
    ])
    vector = [1.0] * 8
    hits = vec_store.search(SCOPE, VectorQuery(vector, filters=expr))
    assert {h.id for h in hits} == {"color", "priority", "missing_color"}
    for op, value in [(FilterOp.NE, "green"), (FilterOp.NOT_IN, ["green"])]:
        negated = FilterClause("color", op, value)
        hits = vec_store.search(SCOPE, VectorQuery(vector, filters=negated))
        assert {h.id for h in hits} == {"color", "priority", "missing_color", "neither", "scalar"}
    scalar = FilterClause("kind", FilterOp.EQ, "work")
    hits = vec_store.search(SCOPE, VectorQuery(vector, filters=scalar))
    assert [h.id for h in hits] == ["scalar"]


def test_search_normalizes_filter_fields_once(vec_store, monkeypatch):
    vec_store.insert(SCOPE, [record("selected", kind="work", rank=2, pinned=True)])
    expr = FilterGroup(FilterLogic.AND, [
        FilterClause("kind", FilterOp.EQ, "work"),
        FilterGroup(FilterLogic.OR, [
            FilterClause("rank", FilterOp.GT, 1),
            FilterClause("rank", FilterOp.LT, 0),
        ]),
        FilterGroup(FilterLogic.NOT, [FilterGroup(FilterLogic.NOT, [
            FilterClause("pinned", FilterOp.EQ, True),
        ])]),
    ])
    canonicalize = filter_types.canonical_filter_field
    fields = []

    def record_field(field):
        fields.append(field)
        return canonicalize(field)

    monkeypatch.setattr(filter_types, "canonical_filter_field", record_field)
    hits = vec_store.search(SCOPE, VectorQuery([1.0] * 8, filters=expr))
    assert [hit.id for hit in hits] == ["selected"]
    assert fields == ["kind", "rank", "rank", "pinned"]


def test_range_filters_match_numeric_values_at_exact_boundaries(vec_store):
    numbers = {
        "negative": -12, "same_negative_exponent": -1.23, "negative_equal": -1.2,
        "zero": -0.0, "small": 1e-100, "positive_equal": 1.2, "same_exponent": 1.23,
        "different_exponent": 12, "large": 2**53, "large_neighbor": 2**53 + 1,
    }
    rows = [record(key, n=value) for key, value in numbers.items()]
    noise = [record("text", n="0"), record("bool", n=True), record("missing")]
    vec_store.insert(SCOPE, [*rows, *noise])
    operators = {FilterOp.LT: operator.lt, FilterOp.LTE: operator.le,
                 FilterOp.GT: operator.gt, FilterOp.GTE: operator.ge}
    for op, compare in operators.items():
        for boundary in (-1.2, 0.0, 1.2, 2**53 + 1):
            query = VectorQuery([1.0] * 8, top_k=20, filters=FilterClause("n", op, boundary))
            expected = {key for key, value in numbers.items() if compare(value, boundary)}
            assert {hit.id for hit in vec_store.search(SCOPE, query)} == expected, (op, boundary)


def test_typed_filters_keep_distinct_metadata_values(vec_store):
    vec_store.insert(
        SCOPE,
        [
            record("a", n=2**53, s="x"),
            record("b", n=2**53 + 1, s="x "),
            record("negative", n=-(2**60) - 1, s="X"),
        ],
    )
    for key, op, value, expected in [
        ("n", FilterOp.EQ, 2**53 + 1, "b"),
        ("n", FilterOp.LT, -(2**60), "negative"),
        ("s", FilterOp.EQ, "x", "a"),
    ]:
        hits = vec_store.search(SCOPE, VectorQuery([1.0] * 8, filters=FilterClause(key, op, value)))
        assert [hit.id for hit in hits] == [expected]


@pytest.mark.parametrize(
    ("query", "expected"),
    [(2**53 + 1, "int"), (1.000000000002, "decimal"), ("word", "string"), (True, "bool")],
)
def test_contains_matches_exact_immediate_json_members(vec_store, query, expected):
    vec_store.insert(SCOPE, [
        record("int", values=[2**53 + 1]),
        record("int-neighbor", values=[2**53]),
        record("decimal", values=[1.000000000002]),
        record("decimal-neighbor", values=[1.000000000001]),
        record("string", values=["word"]),
        record("bool", values=[True]),
        record("number", values=[1]),
        record("nested", values=[[query]]),
        record("scalar", values=query),
        record("missing"),
    ])
    hits = vec_store.search(
        SCOPE, VectorQuery([1.0] * 8, filters=FilterClause("values", FilterOp.CONTAINS, query))
    )
    assert [hit.id for hit in hits] == [expected]


def test_cosine_skips_zero_and_extreme_existing_rows(vec_store, vector_table):
    # Simulate pre-existing rows even on servers which cannot serve L2 queries.
    vec_store.insert(SCOPE, [record("zero"), record("tiny"), record("valid")])
    with vec_store.transaction() as cursor:
        for label, value in [("zero", 0.0), ("tiny", 1e-30)]:
            cursor.execute(
                f"UPDATE `{vector_table}` SET embedding = %s WHERE id = %s",
                (struct.pack("<8f", *([value] * 8)), label),
            )
            with pytest.raises(ValidationError):
                vec_store.search(SCOPE, VectorQuery([value] * 8))
    hits = vec_store.search(SCOPE, VectorQuery([0.0, 1.0] + [0.0] * 6))
    assert [(hit.id, hit.score) for hit in hits] == [("valid", pytest.approx(0.0))]


def test_credential_marker_uses_the_same_value_as_the_index_projection(vec_store):
    vector = [1.0] + [0.0] * 7
    field = "system_metadata.is_credential"
    vec_store.insert(SCOPE, [VectorRecord("marked", vector, {field: "true"}), record("ordinary")])
    query = VectorQuery(vector, top_k=1, filters=FilterClause(field, FilterOp.NOT_IN, [True]))
    assert [hit.id for hit in vec_store.search(SCOPE, query)] == ["ordinary"]


@pytest.mark.parametrize(
    ("column", "new_type"),
    [
        ("embedding", "VECTOR(7) NOT NULL"),
        ("embedding", "VECTOR(8) NULL"),
        ("metadata", "JSON NULL"),
        pytest.param(
            "metadata", "LONGTEXT CHARACTER SET utf8mb3 NOT NULL CHECK (JSON_VALID(metadata))",
            id="metadata-utf8mb3",
        ),
    ],
)
def test_reopen_rejects_incompatible_columns(vec_store, vector_table, column, new_type):
    with vec_store.transaction() as cursor:
        cursor.execute(f"ALTER TABLE `{vector_table}` MODIFY {column} {new_type}")
    reopened = MariaDBVectorStore(dsn=DSN, dim=8, table=vector_table, auto_create_schema=False)
    try:
        with pytest.raises(ValidationError, match=column):
            reopened.get(SCOPE, ["a"])
    finally:
        reopened.close()


@pytest.mark.parametrize("auto_create_schema", [False, True])
@pytest.mark.parametrize(
    "constraint", ["", " CHECK (JSON_VALID(metadata) OR metadata = 'text')"],
    ids=["missing", "allows-invalid-json"],
)
def test_health_rejects_longtext_without_json_constraint(
    vec_store, vector_table, auto_create_schema, constraint,
):
    with vec_store.transaction() as cursor:
        cursor.execute(
            f"ALTER TABLE `{vector_table}` MODIFY metadata LONGTEXT NOT NULL{constraint}"
        )
    with closing(MariaDBVectorStore(
        dsn=DSN, dim=8, table=vector_table, auto_create_schema=auto_create_schema,
    )) as reopened:
        with pytest.raises(ValidationError, match="metadata.*JSON_VALID"):
            reopened.health()


def test_health_accepts_named_table_check_for_json_metadata(vec_store, vector_table):
    with vec_store.transaction() as cursor:
        cursor.execute(f"ALTER TABLE `{vector_table}` MODIFY metadata LONGTEXT NOT NULL")
        cursor.execute(f"ALTER TABLE `{vector_table}` ADD CONSTRAINT metadata_json "
                       "CHECK (JSON_VALID(metadata))")
    with closing(MariaDBVectorStore(
        dsn=DSN, dim=8, table=vector_table, auto_create_schema=False,
    )) as reopened:
        reopened.health()


def test_custom_table_preserves_scoped_ids(vec_store, vector_table):
    table = vector_table + "%custom"
    with closing(MariaDBVectorStore(dsn=DSN, dim=8, table=table)) as custom:
        try:
            custom.insert(SCOPE, [record("same")])
            custom.insert(replace(SCOPE, org="other"), [record("same")])
            assert custom.get(SCOPE, ["same"]) == [record("same")]
            custom.delete(replace(SCOPE, org="other"), ["same"])
            with vec_store.transaction() as cursor:
                cursor.execute(f"ALTER TABLE `{table}` ADD UNIQUE KEY local_id (id)")
            with closing(MariaDBVectorStore(dsn=DSN, dim=8, table=table)) as reopened:
                with pytest.raises(ValidationError, match="unique index"):
                    reopened.health()
        finally:
            with vec_store.transaction() as cursor:
                cursor.execute(f"DROP TABLE IF EXISTS `{table}`")


@pytest.fixture
def table_dml():
    if not DSN or not ADMIN_DSN:
        pytest.skip("MARIADB_TEST_DSN and MARIADB_TEST_ADMIN_DSN are required for table grants")
    table = "it_vec_" + uuid.uuid4().hex
    user = "it_" + uuid.uuid4().hex[:20]
    password = uuid.uuid4().hex
    endpoint = urlsplit(ADMIN_DSN)
    host = endpoint.netloc.rsplit("@", 1)[-1]
    dsn = urlunsplit((endpoint.scheme, f"{user}:{password}@{host}",
                      endpoint.path, endpoint.query, endpoint.fragment))
    with closing(MariaDBVectorStore(dsn=ADMIN_DSN, dim=8, table=table)) as owner:
        owner.health()
        try:
            with owner.transaction() as cursor:
                cursor.execute("CREATE USER %s@%s IDENTIFIED BY %s", (user, "%", password))
                cursor.execute(
                    f"GRANT SELECT, INSERT, UPDATE, DELETE ON `{table}` TO %s@%s",
                    (user, "%"),
                )
            yield owner, dsn, user, table
        finally:
            with owner.transaction() as cursor:
                cursor.execute("DROP USER IF EXISTS %s@%s", (user, "%"))
                cursor.execute(f"DROP TABLE IF EXISTS `{table}`")


@pytest.mark.parametrize("named_constraint", [False, True])
def test_precreated_vector_with_table_dml_grants(table_dml, named_constraint):
    owner, dsn, user, table = table_dml
    if named_constraint:
        with owner.transaction() as cursor:
            cursor.execute(f"ALTER TABLE `{table}` MODIFY metadata LONGTEXT NOT NULL")
            cursor.execute(
                f"ALTER TABLE `{table}` ADD CONSTRAINT metadata_json "
                "CHECK (JSON_VALID(metadata))"
            )
    with closing(MariaDBVectorStore(
        dsn=dsn, dim=8, table=table, auto_create_schema=False,
    )) as store:
        store.health()
        row = record("allowed", unit_id="unit", label="记忆 🧪")
        store.insert(SCOPE, [row])
        assert store.get(SCOPE, [row.id]) == [row]
        with owner.transaction() as cursor:
            cursor.execute(f"REVOKE SELECT ON `{table}` FROM %s@%s", (user, "%"))
        with pytest.raises(HealthCheckError):
            store.health()


@pytest.mark.parametrize("definition", [
    "LONGTEXT NOT NULL COMMENT 'CHECK (json_valid(`metadata`))'",
    "LONGTEXT NOT NULL CHECK (JSON_VALID(metadata) OR metadata = 'text')",
])
def test_table_dml_cannot_bypass_json_constraint(table_dml, definition):
    owner, dsn, _, table = table_dml
    with owner.transaction() as cursor:
        cursor.execute(f"ALTER TABLE `{table}` MODIFY metadata {definition}")
    with closing(MariaDBVectorStore(
        dsn=dsn, dim=8, table=table, auto_create_schema=False,
    )) as store:
        with pytest.raises(ValidationError, match="metadata.*JSON_VALID"):
            store.health()


@pytest.mark.parametrize("ddl", ["DROP TABLE {table}", "RENAME TABLE {table} TO {retired}"])
def test_health_detects_removed_vector_table(vec_store, vector_table, ddl):
    retired = f"{vector_table}_retired"
    try:
        with vec_store.transaction() as cursor:
            cursor.execute(ddl.format(table=f"`{vector_table}`", retired=f"`{retired}`"))
        with pytest.raises(HealthCheckError):
            vec_store.health()
    finally:
        with vec_store.transaction() as cursor:
            cursor.execute(f"DROP TABLE IF EXISTS `{retired}`")


def test_search_reports_failed_backend_instead_of_empty_results(vec_store, vector_table):
    query = VectorQuery([1.0] * 8)
    assert vec_store.search(SCOPE, query) == []
    with vec_store.transaction() as cursor:
        cursor.execute(f"DROP TABLE `{vector_table}`")
    with pytest.raises(BackendError):
        vec_store.search(SCOPE, query)


def test_standard_store_manager_replaces_only_vector_backend(vec_store, vector_table):
    register_backends()
    selection = Config.from_dict({"vector_store": {"default": {
        "target": "mariadb", "params": {
            "dsn": DSN, "dim": 8, "table": vector_table, "auto_create_schema": False,
        },
    }}})
    context = default_context().merged(selection.context())
    manager = StoreManagerProducer.build_named("default", context)
    with closing(manager.vector()) as vector:
        manager.health()
        row = record("configured")
        vector.insert(SCOPE, [row])
        assert vec_store.get(SCOPE, [row.id]) == [row]
        assert [hit.id for hit in vector.search(SCOPE, VectorQuery(row.vector))] == [row.id]
        kv = manager.kv()
        assert kv.backend_info() == ("InMemoryKVStore", None)
        kv.insert(SCOPE, "unchanged", b"value")
        assert kv.get(SCOPE, "unchanged") == b"value"
        with vec_store.transaction() as cursor:
            cursor.execute(f"DROP TABLE `{vector_table}`")
        with pytest.raises(HealthCheckError):
            manager.health()


def test_search_and_recall_match_child_scopes(vec_store):
    parent = replace(SCOPE, space="", session="")
    s1, s2 = (replace(parent, session=name) for name in ("s1", "s2"))
    for key, scope in [("one", s1), ("two", s2), ("shared", s1), ("shared", s2)]:
        vec_store.insert(scope, [record(key, origin=scope.session)])
    for key in ("org", "space", "user", "agent"):
        vec_store.insert(replace(s1, **{key: "foreign"}), [record(key)])
    query = VectorQuery(vector=record("q").vector, top_k=20)
    expected = [("one", "s1"), ("shared", "s1"), ("shared", "s2"), ("two", "s2")]
    for fields in ([], ["metadata"]):
        hits = vec_store.recall(parent, query, output_fields=fields)
        ids = vec_store.search(parent, replace(query, return_metadata=bool(fields)))
        for results in (hits, ids):
            assert [r.id for r in results] == [key for key, _ in expected]
            if fields:
                assert [(r.id, r.metadata["user_metadata.origin"]) for r in results] == expected
    assert {r.id for r in vec_store.search(s2, query)} == {"two", "shared"}
    assert "agent" in {r.id for r in vec_store.search(replace(parent, agent=""), query)}


def test_tied_rows_across_child_scopes_are_cut_in_primary_key_order(vec_store):
    parent = replace(SCOPE, space="", session="")
    # The later session is written first, so insertion order disagrees with key order.
    late, early = replace(parent, session="zz"), replace(parent, session="aa")
    for scope in (late, early):
        vec_store.insert(scope, [record("same", origin=scope.session)])
    query = VectorQuery(vector=record("q").vector, return_metadata=True)
    [hit] = vec_store.search(parent, replace(query, top_k=1))
    assert (hit.id, hit.metadata["user_metadata.origin"]) == ("same", "aa")
    hits = vec_store.recall(parent, query, output_fields=["metadata"])
    assert [(r.id, r.metadata["user_metadata.origin"]) for r in hits] == [
        ("same", "aa"), ("same", "zz"),
    ], "recall must return tied rows in scope order"
