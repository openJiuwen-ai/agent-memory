from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fakeredis import FakeRedis
from redis import Redis

from jiuwen_memory.common.security.cryptography import CryptographyProvider
from jiuwen_memory.common.type_def import (
    FilterClause,
    FilterGroup,
    FilterLogic,
    FilterOp,
    MemoryUnit,
    Scope,
    Segment,
    Temporal,
    memory_key,
    messages_key,
)
from jiuwen_memory.common.type_def.memory_codec import dumps, loads
from jiuwen_memory.storage.kv_impl.encrypted_kv_store import EncryptedKVStore
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore

pytestmark = pytest.mark.unit


class _ReverseSecurity(CryptographyProvider):
    def encrypt(self, plaintext, *, context=None, aad=b""):
        _ = context, aad
        return plaintext[::-1]

    def decrypt(self, ciphertext, *, context=None, aad=b""):
        _ = context, aad
        return ciphertext[::-1]


@pytest.fixture(params=("memory", "sqlite", "redis", "encrypted"))
def kv_store(request, tmp_path, monkeypatch):
    if request.param == "memory":
        yield InMemoryKVStore()
        return
    if request.param == "sqlite":
        store = SQLiteKVStore(str(tmp_path / "memory.sqlite3"))
        try:
            yield store
        finally:
            store.close()
        return
    if request.param == "redis":
        monkeypatch.setattr(Redis, "from_url", lambda url, **options: FakeRedis(**options))
        store = RedisKVStore(url="redis://example.invalid:6379/0")
        try:
            yield store
        finally:
            store.close()
        return
    yield EncryptedKVStore(InMemoryKVStore(), _ReverseSecurity())


def _unit(
    unit_id: str,
    scope: Scope,
    *,
    day: int,
    memory_type: str,
    project: str,
    priority: int,
) -> MemoryUnit:
    return MemoryUnit(
        id=unit_id,
        scope=scope,
        segments=[Segment(content=unit_id)],
        temporal=Temporal(t_ingest=datetime(2026, 7, day, tzinfo=UTC)),
        system_metadata={"memory_type": memory_type},
        user_metadata={
            "project": project,
            "priority": priority,
        },
    )


def _seed(store, scope: Scope) -> dict[str, MemoryUnit]:
    units = {
        "u1": _unit(
            "u1",
            scope,
            day=2,
            memory_type="coding",
            project="alpha",
            priority=1,
        ),
        "u2": _unit(
            "u2",
            scope,
            day=2,
            memory_type="coding",
            project="alpha",
            priority=2,
        ),
        "u3": _unit(
            "u3",
            scope,
            day=3,
            memory_type="episodic",
            project="alpha",
            priority=3,
        ),
    }
    for unit in units.values():
        store.insert(scope, memory_key(unit.id), dumps(unit))
    store.insert(scope, messages_key("raw"), dumps(units["u3"]))
    other = Scope(org=scope.org, space=scope.space, user="other")
    other_unit = _unit(
        "u2",
        other,
        day=4,
        memory_type="coding",
        project="alpha",
        priority=4,
    )
    store.insert(other, memory_key("u2"), dumps(other_unit))
    return units


def test_kv_list_filters_counts_sorts_and_paginates(kv_store) -> None:
    scope = Scope(org="acme", space="coding", user="alice")
    _seed(kv_store, scope)
    filters = FilterGroup(
        FilterLogic.AND,
        [
            FilterClause("user_metadata.project", FilterOp.EQ, "alpha"),
            FilterClause("user_metadata.priority", FilterOp.GTE, 1),
        ],
    )
    extensions = {"vendor_mode": "strict"}

    result = kv_store.list(
        scope,
        offset=1,
        limit=1,
        memory_types=["coding"],
        filters=filters,
        extensions=extensions,
    )

    assert result.count == 2
    assert [loads(raw).id for _, raw in result.entries] == ["u1"]
    assert extensions == {"vendor_mode": "strict"}


def test_kv_list_mixed_ingest_times_preserve_pages_and_stored_values(kv_store) -> None:
    scope = Scope(org="acme", space="coding", user="alice")
    times = {
        "a": datetime(2026, 7, 1, 9),
        "b": datetime.fromisoformat("2026-07-01T17:00:00+08:00"),
        "c": datetime(2026, 7, 1, 9, microsecond=1, tzinfo=UTC),
        "d": None,
        # 固定偏移时间可直接比较，转成 UTC 日期会超出 datetime 的上限。
        "e": datetime.fromisoformat("9999-12-31T23:59:59-01:00"),
    }
    raw_by_id = {}
    for unit_id, ingested_at in times.items():
        unit = _unit(unit_id, scope, day=1, memory_type="coding", project="alpha", priority=1)
        unit.temporal.t_ingest = ingested_at
        raw_by_id[unit_id] = dumps(unit)
        kv_store.insert(scope, memory_key(unit_id), raw_by_id[unit_id])

    first = kv_store.list(scope, limit=3)
    second = kv_store.list(scope, offset=3, limit=2)

    assert first.count == second.count == 5
    assert first.entries + second.entries == [
        (memory_key(unit_id), raw_by_id[unit_id]) for unit_id in ("e", "c", "b", "a", "d")
    ]


def test_kv_list_excludes_messages_and_keeps_count_beyond_last_page(kv_store) -> None:
    scope = Scope(org="acme", space="coding", user="alice")
    _seed(kv_store, scope)

    result = kv_store.list(scope, offset=10, limit=1)
    empty = kv_store.list(
        scope,
        filters=FilterClause("metadata.project", FilterOp.EQ, "missing"),
    )

    assert result.entries == []
    assert result.count == 3
    assert empty.entries == []
    assert empty.count == 0
