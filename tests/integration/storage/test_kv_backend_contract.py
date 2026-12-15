# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public KV and DomainStore contracts shared by the default and SQL targets."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from jiuwen_memory.common.bootstrap import register_plugins
from jiuwen_memory.common.errors import ConflictError, NotFoundError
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
from jiuwen_memory.storage.kv import LeaseRenewal
from jiuwen_memory.storage.store_manager import StoreManagerProducer
from tests.integration.storage.mysql_it_common import DIALECT, DSN, requires_db, sql_rows


@pytest.fixture(
    scope="module",
    params=[
        pytest.param("memory", marks=pytest.mark.unit),
        pytest.param(DIALECT, marks=[pytest.mark.integration, requires_db]),
    ],
)
def manager(request):
    target = request.param
    table = f"kv_contract_{uuid4().hex}"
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
    # 「存活」与「到期」用两条记录：存活记录给足余量，到期记录靠 sleep 越过短 TTL。
    # 时间只会往前走，到期方向不存在竞态；把两侧混在一条 0.6 秒记录上则会。
    kv.insert(scope, "alive", b"value", ttl=60)
    assert kv.get(scope, "alive") == b"value"
    assert 0 < kv.remaining_ttl(scope, "alive") <= 60

    kv.insert(scope, "expiring", b"value", ttl=0.05)
    time.sleep(0.1)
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


def test_atomic_batch_replaces_or_creates_in_one_transaction(kv, scope):
    """对话遗忘 / 巩固依赖整批原子：任一条不匹配就整批不写。"""
    kv.insert(scope, "a", b"old")
    kv.insert(scope, "expired", b"old", ttl=0.05)
    time.sleep(0.1)

    assert kv.compare_and_swap_many([(scope, "a", b"old", b"new")])
    assert kv.get(scope, "a") == b"new"
    assert kv.remaining_ttl(scope, "a") == 0.0

    # 一条不匹配 → 另一条也不得落盘。
    assert not kv.compare_and_swap_many(
        [(scope, "a", b"new", b"changed"), (scope, "b", b"stale", b"created")]
    )
    assert kv.get(scope, "a") == b"new"
    assert not kv.exists(scope, "b")

    # expected=None 要求缺席或已过期：过期行复活，存活行判不匹配。
    assert not kv.compare_and_swap_many([(scope, "a", None, b"created")])
    assert kv.compare_and_swap_many([(scope, "expired", None, b"revived")])
    assert kv.get(scope, "expired") == b"revived"
    assert kv.remaining_ttl(scope, "expired") == 0.0
    assert kv.compare_and_swap_many([(scope, "created", None, b"fresh")])
    assert kv.get(scope, "created") == b"fresh"
    assert kv.compare_and_swap_many([])


def test_atomic_batch_spans_scopes(kv, scope):
    other = replace(scope, session="other")
    kv.insert(scope, "a", b"1")
    kv.insert(other, "a", b"2")
    assert kv.compare_and_swap_many(
        [(scope, "a", b"1", b"one"), (other, "a", b"2", b"two")]
    )
    assert kv.get(scope, "a") == b"one"
    assert kv.get(other, "a") == b"two"


def test_lease_renewal_extends_only_live_leases(kv, scope):
    live, permanent, expired, missing = (
        "/ingest/leases/live",
        "/ingest/leases/permanent",
        "/ingest/leases/expired",
        "/ingest/leases/missing",
    )
    # 存活租约给足余量：断言只要求「续租后比原到期更远」，不能让存活本身依赖调度延迟。
    # 过期租约靠 sleep 越过 TTL——时间只会往前走，这一侧不存在竞态。
    kv.insert(scope, live, b"holder", ttl=120)
    kv.insert(scope, permanent, b"p")
    kv.insert(scope, expired, b"e", ttl=0.05)
    time.sleep(0.1)

    outcomes = kv.renew_leases(
        [(scope, live), (scope, permanent), (scope, expired), (scope, missing)],
        ttl=300.0,
        deadline=time.monotonic() + 10,
    )
    assert outcomes == [
        LeaseRenewal.RENEWED,
        LeaseRenewal.LOST,
        LeaseRenewal.LOST,
        LeaseRenewal.LOST,
    ], "永久记录不因续租变成临时记录，按 LOST 返回"
    assert kv.remaining_ttl(scope, live) > 120
    assert kv.get(scope, live) == b"holder", "续租不写值"
    assert kv.remaining_ttl(scope, permanent) == 0.0
    assert not kv.exists(scope, expired), "已过期租约不得被续租复活"
    assert kv.renew_leases([], ttl=30.0, deadline=time.monotonic() + 10) == []


def test_prefix_scan_is_bounded_and_literal(kv, scope):
    for key in ("/memory/a", "/memory/b", "/memoryx/c", "/other/d"):
        kv.insert(scope, key, key.encode())
    kv.insert(scope, "/memory/expired", b"e", ttl=0.05)
    time.sleep(0.1)

    assert kv.scan_prefix(scope, "/memory/", limit=1) == [("/memory/a", b"/memory/a")]
    assert [key for key, _ in kv.scan_prefix(scope, "/memory/", limit=10)] == [
        "/memory/a",
        "/memory/b",
    ], "字面前缀不做通配，过期行不返回"
    assert kv.scan_prefix(scope, "/memory_/", limit=10) == [], "_ 不是通配符"
    assert kv.scan_prefix(scope, "/memory/", limit=0) == []


def test_recall_reads_candidates_across_sessions_and_omits_missing(kv, scope):
    other = replace(scope, session="other")
    parent = replace(scope, session="")
    kv.insert(scope, "k", b"mine")
    kv.insert(other, "k", b"theirs")
    kv.insert(scope, "expired", b"old", ttl=0.05)
    time.sleep(0.1)

    candidates = kv.mget_for_recall(parent, ["k", "expired", "missing"])
    assert sorted(
        (owner.session, key, value) for owner, key, value in candidates
    ) == [("other", "k", b"theirs"), ("session", "k", b"mine")], "跨会话候选，过期/缺失不返回"
    assert kv.mget_for_recall(scope, ["k"]) == [(scope, "k", b"mine")], "精确 scope 只读自己"
    assert kv.mget_for_recall(parent, []) == []


def test_coordination_key_identifies_the_resource(kv):
    kind, digest = kv.coordination_key()
    assert isinstance(kind, str) and kind
    assert isinstance(digest, str | int)
    with kv.bind_coordination((kind, digest)):
        kv.health()
