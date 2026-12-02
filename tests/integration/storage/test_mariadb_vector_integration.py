# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native MariaDB VECTOR contracts. Set MARIADB_TEST_DSN to use an isolated database."""

from __future__ import annotations

import math
import random
import struct
import uuid
from contextlib import closing
from dataclasses import replace

import pytest

from jiuwen_memory.common.errors import ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.type_def import FilterClause, FilterOp
from jiuwen_memory.storage.types import VectorQuery, VectorRecord
from jiuwen_memory.storage.vector_impl.mariadb_vector import MariaDBVectorStore
from tests.integration.storage.mariadb_it_common import DSN, SCOPE, requires_db

pytestmark = [pytest.mark.integration, requires_db]


@pytest.fixture
def vector_table():
    return "it_vec_" + uuid.uuid4().hex


@pytest.fixture
def vec_store(vector_table):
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


def test_crud_relocation_and_scope(vec_store):
    a = record("a", [0.123456789] * 8, unit_id="u")
    vec_store.insert_for_relocation(SCOPE, [a])
    [readback] = vec_store.get_for_relocation(SCOPE, ["a", "missing"])
    assert readback == replace(a, vector=list(struct.unpack("<8f", struct.pack("<8f", *a.vector))))
    assert vec_store.record_ids_for_units(SCOPE, ["u"]) == {"u": ["a"]}
    other = replace(SCOPE, session=SCOPE.session + " ")
    vec_store.insert(other, [record("a", unit_id=1)])
    assert vec_store.record_ids_for_units(other, ["1"]) == {}
    vec_store.update(SCOPE, [record("a", unit_id="u ")])
    assert vec_store.record_ids_for_units(SCOPE, ["u"]) == {}
    vec_store.delete(SCOPE, ["a", "missing"])
    assert vec_store.get(SCOPE, ["a"]) == []
    assert vec_store.get(other, ["a"]) == [record("a", unit_id=1)]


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
    check_filtered_top_k(vec_store)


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
        if not (tiny == pytest.approx(1e-30, rel=1e-6, abs=0) and large == 2.0**64):
            with pytest.raises(ValidationError, match="L2"):
                l2.health()
            return
        check_filtered_top_k(l2)
        for label, near, far in [("small", 0.0, 1e-30), ("large", 2.0**63, -(2.0**63))]:
            scope = replace(SCOPE, session=label)
            query = [near] + [0.0] * 7
            l2.insert(scope, [record("a-far", [far] + [0.0] * 7), record("z-near", query)])
            assert [h.id for h in l2.search(scope, VectorQuery(query, top_k=1))] == ["z-near"]


def check_filtered_top_k(vec_store):
    rng = random.Random(732)
    vectors = [[rng.uniform(-1, 1) for _ in range(8)] for _ in range(45)]
    query = [0.5] * 8
    rows = [record(str(i), v, keep=True) for i, v in enumerate(vectors)]
    vec_store.insert(SCOPE, [*rows, record("filter-me", query, keep=False)])
    vec_store.insert(replace(SCOPE, space="other"), [record("cross-space", query, keep=True)])
    hits = vec_store.recall(
        replace(SCOPE, session=""),
        VectorQuery(query, top_k=8, filters=FilterClause("keep", FilterOp.EQ, True)),
        output_fields=["metadata"],
    )

    def score(v):
        if vec_store.distance_metric() == "L2":
            return 1.0 / (1.0 + math.dist(v, query))
        return sum(x * y for x, y in zip(v, query)) / (math.hypot(*v) * math.hypot(*query))

    expected = sorted(rows, key=lambda r: score(r.vector), reverse=True)[:8]
    assert [h.id for h in hits] == [r.id for r in expected]
    assert [h.score for h in hits] == pytest.approx([score(r.vector) for r in expected], abs=2e-6)
    assert all(h.metadata == {"user_metadata.keep": True} for h in hits)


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
