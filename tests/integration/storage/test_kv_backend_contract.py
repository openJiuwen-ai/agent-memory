# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public KV and DomainStore contracts shared by the default and SQL targets."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from jiuwen_memory.common.bootstrap import register_plugins
from jiuwen_memory.common.errors import ConflictError, HealthCheckError, NotFoundError
from jiuwen_memory.common.type_def import (
    FilterClause,
    FilterOp,
    MemoryUnit,
    Scope,
    Segment,
    Temporal,
    memory_key,
)
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.config.context import AssemblyContext
from jiuwen_memory.storage._mysql import quote_identifier
from jiuwen_memory.storage.bootstrap import register_backends
from jiuwen_memory.storage.store_manager import StoreManagerProducer
from tests.integration.storage.mysql_it_common import DIALECT, DSN, requires_db, sql_rows


@pytest.fixture(name="kv_contract_table", scope="module")
def _kv_contract_table():
    return f"kv_contract_{uuid4().hex}"


@pytest.fixture(
    scope="module",
    params=[
        pytest.param("memory", marks=pytest.mark.unit),
        pytest.param(DIALECT, marks=[pytest.mark.integration, requires_db]),
    ],
)
def manager(request, kv_contract_table):
    target = request.param
    table = kv_contract_table
    truth = {"target": target}
    if target != "memory":
        truth["params"] = {"dsn": DSN, "table": table}
    config = {
        "globals": {
            "store_manager": "main",
            "vector_enabled": False,
            "graph_enabled": False,
            "layers_index_enabled": False,
        },
        "kv_store": {"default": {"target": "memory"}, "truth": truth},
        "fulltext_store": {"default": {"target": "memory", "params": {"tokenizer": "default"}}},
        "tokenizer": {"default": "whitespace"},
        "recaller": {"keyword": {"target": "keyword"}},
        "store_manager": {
            "main": {
                "target": "composite",
                "params": {"domain_stores": {"default": {"kv_store": "truth"}}},
            },
        },
    }
    register_plugins()
    register_backends()
    built = StoreManagerProducer.build_named("main", AssemblyContext.from_dict(config))
    try:
        yield built
    finally:
        if target != "memory":
            store = built.kv("truth")
            try:
                sql_rows(store, f"DROP TABLE IF EXISTS {quote_identifier(table)}")
            finally:
                store.close()


@pytest.fixture
def kv(manager):
    return manager.kv("truth")


@pytest.fixture
def scope():
    return Scope(org=uuid4().hex, space="space", user="user", agent="agent", session="session")


def test_point_operations_and_ordered_batch_reads(kv, scope):
    kv.insert(scope, "empty", b"")
    kv.insert(scope, "key", b"value")
    with pytest.raises(ConflictError):
        kv.insert(scope, "key", b"different")
    kv.update(scope, "key", b"value")  # A match with no changed bytes is still an update.
    assert kv.mget(scope, ["key", "empty", "key"]) == [b"value", b"", b"value"]

    kv.delete(scope, "key")
    kv.delete(scope, "key")
    with pytest.raises(NotFoundError):
        kv.get(scope, "key")
    with pytest.raises(NotFoundError):
        kv.mget(scope, ["empty", "key"])


def test_ttl_creation_and_expiry(kv, scope):
    kv.insert(scope, "expiring", b"value", ttl=0.6)
    assert kv.get(scope, "expiring") == b"value"
    assert 0 < kv.remaining_ttl(scope, "expiring") <= 0.6
    time.sleep(0.65)
    assert kv.remaining_ttl(scope, "expiring") is None
    assert not kv.exists(scope, "expiring")


@pytest.mark.parametrize("dimension", ["org", "space", "user", "agent", "session"])
def test_scope_dimensions_isolate_same_key(kv, scope, dimension):
    other = replace(scope, **{dimension: "other"})
    kv.insert(scope, dimension, b"original")
    kv.insert(other, dimension, b"other")

    assert kv.get(scope, dimension) == b"original"
    assert kv.get(other, dimension) == b"other"
    assert not kv.compare_and_swap(other, dimension, b"original", b"changed")


def test_conditions_on_permanent_placement_records(kv, scope):
    kv.create_if_absent(scope, "placement", b"pending")
    kv.replace_if_value(scope, "placement", b"pending", b"pending")
    assert kv.remaining_ttl(scope, "placement") == 0.0
    with pytest.raises(ConflictError):
        kv.replace_if_value(scope, "placement", b"stale", b"active")
    kv.replace_if_value(scope, "placement", b"pending", b"active")
    assert kv.read_many(scope, ["missing", "placement", "placement"]) == {"placement": b"active"}
    assert not kv.delete_if_value(scope, "placement", b"pending")
    assert kv.delete_if_value(scope, "placement", b"active")
    assert kv.read_many(scope, ["placement"]) == {}


def test_same_value_compare_exchange_keeps_existing_expiry(kv, scope):
    kv.insert(scope, "key", b"value", ttl=30.0)
    started = time.monotonic()
    before = kv.remaining_ttl(scope, "key")
    assert kv.compare_exchange(scope, "key", b"value", b"value")
    after = kv.remaining_ttl(scope, "key")
    assert 0 < after <= before
    assert before - after <= time.monotonic() - started


def test_same_value_cas_matches_and_clears_ttl(kv, scope):
    assert not kv.compare_and_swap(scope, "key", b"value", b"value")
    kv.insert(scope, "key", b"value", ttl=30.0)
    assert kv.compare_and_swap(scope, "key", b"value", b"value")
    assert kv.remaining_ttl(scope, "key") == 0.0
    assert kv.compare_and_swap(scope, "key", b"value", b"value")
    assert not kv.compare_and_swap(scope, "key", b"stale", b"value")


def test_list_filters_and_counts_before_pagination(kv, scope):
    for day, project in enumerate(("alpha", "alpha", "beta"), start=1):
        unit = MemoryUnit(
            id=f"unit-{day}",
            scope=scope,
            segments=[Segment(content="memory")],
            temporal=Temporal(t_ingest=datetime(2026, 7, day, tzinfo=UTC)),
            user_metadata={"project": project},
        )
        kv.insert(scope, memory_key(unit.id), dumps(unit))

    page = kv.list(
        scope,
        offset=1,
        limit=1,
        filters=FilterClause("user_metadata.project", FilterOp.EQ, "alpha"),
    )
    assert page.count == 2
    assert [key for key, _ in page.entries] == [memory_key("unit-1")]


def test_configured_domain_store_reads_and_writes_named_kv(manager, scope):
    domain = manager.domain_store()
    domain.health()
    unit = MemoryUnit(id="unit", scope=scope, segments=[Segment(content="payload")])

    domain.add(scope, [unit])

    [saved] = domain.get(scope, [unit.id])
    assert saved.segments[0].content == "payload"
    assert manager.kv("truth").get(scope, memory_key(unit.id)) == dumps(saved)
    assert not manager.kv().exists(scope, memory_key(unit.id))


def test_configured_domain_reports_unavailable_sql_kv(manager, kv, kv_contract_table):
    if kv.backend_info()[0] == "InMemoryKVStore":
        pytest.skip("The in-memory store has no physical table")
    domain = manager.domain_store()
    domain.health()
    table = quote_identifier(kv_contract_table)
    retired = quote_identifier(f"{kv_contract_table}_retired")
    sql_rows(kv, f"RENAME TABLE {table} TO {retired}")
    try:
        with pytest.raises(HealthCheckError):
            domain.health()
    finally:
        sql_rows(kv, f"RENAME TABLE {retired} TO {table}")
