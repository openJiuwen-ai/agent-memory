# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""跨 session 召回物化：KV mget 按四段身份放宽 session 等值。"""

from __future__ import annotations

from fnmatch import fnmatch

import pytest

from jiuwen_memory.common.errors import NotFoundError
from jiuwen_memory.common.security.cryptography import CryptographyProvider
from jiuwen_memory.common.type_def import (
    MemoryTier,
    MemoryUnit,
    ParsedQuery,
    RecallChannel,
    RetrievalPipeline,
    Scope,
    ScoredUnit,
    Segment,
    memory_key,
)
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.storage.domain_store_impl import CompositeDomainStore
from jiuwen_memory.storage.domain_store_impl.recaller import Recaller
from jiuwen_memory.storage.kv_impl.encrypted_kv_store import EncryptedKVStore
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.kv_impl.postgres_kv import PostgresKVStore
from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore
from jiuwen_memory.storage.kv_impl.shard_routed_kv import ShardRoutedKVStore
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
from jiuwen_memory.storage.shard_routing import RuleBasedShardResolver
from jiuwen_memory.storage.store_manager_impl import CompositeStoreManager

pytestmark = pytest.mark.unit

STORED = Scope(org="org", space="space", user="user", agent="agent", session="s-1")
QUERY = Scope(org="org", space="space", user="user", agent="agent")
KEY = memory_key("u1")


class _FakeRedisClient:
    """只实现本用例触达的 Redis 命令。"""

    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}

    def set(self, key, value, *, nx=False, xx=False, px=None):
        _ = px
        if nx and key in self.data:
            return False
        if xx and key not in self.data:
            return False
        self.data[key] = value
        return True

    def get(self, key):
        return self.data.get(key)

    def exists(self, key):
        return int(key in self.data)

    def delete(self, key):
        self.data.pop(key, None)

    def scan_iter(self, match):
        return [key for key in self.data if fnmatch(key, match)]

    def mget(self, keys):
        return [self.data.get(key) for key in keys]

    @staticmethod
    def ping():
        return True


class _FakeRedisKVStore(RedisKVStore):
    def __init__(self) -> None:
        super().__init__()
        self.fake_client = _FakeRedisClient()

    @property
    def client(self):
        return self.fake_client


class _AadBoundCryptography(CryptographyProvider):
    """把 AAD 编进密文，解密时必须用同一 AAD（模拟真实信封的完整性绑定）。"""

    def is_ciphertext(self, value: bytes) -> bool:
        return value.startswith(b"ENC:")

    def encrypt(self, plaintext, *, context, aad=b""):
        _ = context
        return b"ENC:" + aad + b"|" + plaintext

    def decrypt(self, ciphertext, *, context, aad=b""):
        _ = context
        prefix = b"ENC:" + aad + b"|"
        if not ciphertext.startswith(prefix):
            raise ValueError("aad mismatch")
        return ciphertext[len(prefix):]


def _make_shard_store() -> ShardRoutedKVStore:
    resolver = RuleBasedShardResolver(
        shards=["working", "profile", "main"],
        default_shard="main",
        rules=[
            {"shard": "working", "match": {"tier": "working"}},
            {"shard": "profile", "match": {"tier": "core"}},
        ],
    )
    return ShardRoutedKVStore(
        resolver=resolver,
        passthrough=InMemoryKVStore(),
        placement=InMemoryKVStore(),
        shard_stores={name: InMemoryKVStore() for name in ("working", "profile", "main")},
    )


@pytest.fixture(params=("memory", "sqlite", "redis", "encrypted", "shard"))
def kv_store(request, tmp_path):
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
        yield _FakeRedisKVStore()
        return
    if request.param == "encrypted":
        yield EncryptedKVStore(InMemoryKVStore(), _AadBoundCryptography())
        return
    yield _make_shard_store()


def _insert(store, scope: Scope, unit_id: str, content: str) -> None:
    unit = MemoryUnit(
        id=unit_id,
        scope=scope,
        tier=MemoryTier.CORE,
        segments=[Segment(content=content)],
    )
    store.insert(scope, memory_key(unit_id), dumps(unit), 0.0)


def test_mget_relax_session_reads_same_identity_across_sessions(kv_store) -> None:
    _insert(kv_store, STORED, "u1", "cross-session")

    with pytest.raises(NotFoundError):
        kv_store.mget(QUERY, [KEY])

    assert kv_store.mget(QUERY, [KEY], relax_session=True) == [
        kv_store.mget(STORED, [KEY])[0]
    ]


def test_mget_relax_session_keeps_other_scope_dims_exact(kv_store) -> None:
    _insert(kv_store, STORED, "u1", "cross-session")

    for other in (
        Scope(org="org", space="space", user="another", agent="agent"),
        Scope(org="org", space="space", user="user", agent="another"),
    ):
        with pytest.raises(NotFoundError):
            kv_store.mget(other, [KEY], relax_session=True)


def test_mget_partial_returns_hit_subset_without_failing_batch(kv_store) -> None:
    """内部批读接口一次取回命中子集；缺失省略，不改变严格 mget 契约。"""
    _insert(kv_store, STORED, "u1", "present")

    partial = kv_store.mget_partial(
        STORED, [KEY, memory_key("missing")]
    )

    assert set(partial) == {KEY}
    assert partial[KEY] == kv_store.get(STORED, KEY)
    with pytest.raises(NotFoundError):
        kv_store.mget(STORED, [KEY, memory_key("missing")])


def test_mget_relax_session_reports_missing_key(kv_store) -> None:
    _insert(kv_store, STORED, "u1", "cross-session")

    with pytest.raises(NotFoundError):
        kv_store.mget(QUERY, [KEY, memory_key("missing")], relax_session=True)


class _FixedRecaller(Recaller):
    def __init__(self, unit_ids: list[str]) -> None:
        self._unit_ids = unit_ids

    def channel(self) -> RecallChannel:
        return RecallChannel.KEYWORD

    def health(self) -> None:
        return None

    def recall(self, scope, query, top_k):
        return [ScoredUnit(unit_id, 1.0, RecallChannel.KEYWORD) for unit_id in self._unit_ids]


def _make_domain_store(unit_ids: list[str]) -> CompositeDomainStore:
    manager = CompositeStoreManager(kv=InMemoryKVStore())
    store = CompositeDomainStore(
        manager=manager, preferred_pipeline=RetrievalPipeline.RECALL_AND_GET_RANK
    )
    store.bind_recallers([_FixedRecaller(unit_ids)])
    manager.bind_domain_store(store)
    return store


def test_recall_and_get_materializes_unit_written_in_another_session() -> None:
    """issue #390：请求不带 session 时，召回命中但 KV 点读按五段精确匹配拉不到。"""
    store = _make_domain_store(["u1"])
    store.add(
        STORED,
        [MemoryUnit(id="u1", scope=STORED, segments=[Segment(content="cross-session")])],
    )

    result = store.recall_and_get(QUERY, ParsedQuery(raw="cross"), channels=None, recall_limit=10)

    assert [unit.unit.id for batch in result.batches for unit in batch.candidates] == ["u1"]
    assert [error.error_type for error in result.errors] == []


def test_recall_and_get_skips_deleted_candidate_while_reading_cross_session() -> None:
    """一条候选被删不应拖垮同批其它跨 session 命中的回读。"""
    store = _make_domain_store(["u1", "gone"])
    store.add(
        STORED,
        [
            MemoryUnit(id="u1", scope=STORED, segments=[Segment(content="cross-session")]),
            MemoryUnit(id="u2", scope=STORED, segments=[Segment(content="other")]),
        ],
    )

    result = store.recall_and_get(QUERY, ParsedQuery(raw="cross"), channels=None, recall_limit=10)

    assert [unit.unit.id for batch in result.batches for unit in batch.candidates] == ["u1"]
    assert [error.error_type for error in result.errors] == ["MissingMemoryUnit"]


class _ScopedRecaller(Recaller):
    """按候选自带写入 Scope 召回；模拟真实通道在命中行上回带归属。"""

    def __init__(self, candidates: list[ScoredUnit]) -> None:
        self._candidates = candidates

    def channel(self) -> RecallChannel:
        return RecallChannel.KEYWORD

    def health(self) -> None:
        return None

    def recall(self, scope, query, top_k):
        return list(self._candidates)


OTHER = Scope(org="org", space="space", user="user", agent="agent", session="s-2")


def _scoped_domain_store(candidates: list[ScoredUnit]) -> CompositeDomainStore:
    manager = CompositeStoreManager(kv=InMemoryKVStore())
    store = CompositeDomainStore(
        manager=manager, preferred_pipeline=RetrievalPipeline.RECALL_AND_GET_RANK
    )
    store.bind_recallers([_ScopedRecaller(candidates)])
    manager.bind_domain_store(store)
    return store


def test_recall_materializes_the_candidate_write_scope_when_ids_collide() -> None:
    """跨 session 同 ID：只命中一条时，返回的必须是该候选写入 scope 的正文。"""
    store = _scoped_domain_store([
        ScoredUnit("u1", 1.0, RecallChannel.KEYWORD, scope=STORED)
    ])
    store.add(STORED, [MemoryUnit(id="u1", scope=STORED, segments=[Segment(content="from-s1")])])
    store.add(OTHER, [MemoryUnit(id="u1", scope=OTHER, segments=[Segment(content="from-s2")])])

    result = store.recall_and_get(QUERY, ParsedQuery(raw="from"), channels=None, recall_limit=10)

    units = [entry.unit for batch in result.batches for entry in batch.candidates]
    assert [unit.content for unit in units] == ["from-s1"]
    assert [unit.scope.session for unit in units] == ["s-1"]
    assert result.errors == []


def test_recall_materializes_the_other_write_scope_when_that_one_hits() -> None:
    store = _scoped_domain_store([
        ScoredUnit("u1", 1.0, RecallChannel.KEYWORD, scope=OTHER)
    ])
    store.add(STORED, [MemoryUnit(id="u1", scope=STORED, segments=[Segment(content="from-s1")])])
    store.add(OTHER, [MemoryUnit(id="u1", scope=OTHER, segments=[Segment(content="from-s2")])])

    result = store.recall_and_get(QUERY, ParsedQuery(raw="from"), channels=None, recall_limit=10)

    units = [entry.unit for batch in result.batches for entry in batch.candidates]
    assert [unit.content for unit in units] == ["from-s2"]
    assert [unit.scope.session for unit in units] == ["s-2"]


def test_unscoped_candidate_with_duplicate_ids_is_not_guessed() -> None:
    """旧候选未带 scope 且同 id 跨 session 时 fail-closed，不返回任意一条正文。"""
    store = _make_domain_store(["u1"])
    store.add(STORED, [MemoryUnit(id="u1", scope=STORED, segments=[Segment(content="from-s1")])])
    store.add(OTHER, [MemoryUnit(id="u1", scope=OTHER, segments=[Segment(content="from-s2")])])

    result = store.recall_and_get(QUERY, ParsedQuery(raw="from"), channels=None, recall_limit=10)

    assert [entry for batch in result.batches for entry in batch.candidates] == []
    assert [error.error_type for error in result.errors] == ["MissingMemoryUnit"]


class _CountingPartialKVStore(InMemoryKVStore):
    def __init__(self) -> None:
        super().__init__()
        self.partial_calls = 0
        self.scopes_calls = 0

    def mget_partial(self, scope, keys):
        self.partial_calls += 1
        return super().mget_partial(scope, keys)

    def scopes(self):
        self.scopes_calls += 1
        return super().scopes()


def test_stale_candidate_does_not_degrade_batch_into_per_candidate_reads() -> None:
    """一条陈旧候选只让整组批读少一个命中，不触发逐候选点读或 scope 枚举。"""
    kv = _CountingPartialKVStore()
    manager = CompositeStoreManager(kv=kv)
    store = CompositeDomainStore(
        manager=manager, preferred_pipeline=RetrievalPipeline.RECALL_AND_GET_RANK
    )
    store.bind_recallers([
        _ScopedRecaller([
            ScoredUnit("u1", 1.0, RecallChannel.KEYWORD, scope=STORED),
            ScoredUnit("gone", 0.9, RecallChannel.KEYWORD, scope=STORED),
        ])
    ])
    manager.bind_domain_store(store)
    store.add(STORED, [MemoryUnit(id="u1", scope=STORED, segments=[Segment(content="kept")])])

    result = store.recall_and_get(QUERY, ParsedQuery(raw="kept"), channels=None, recall_limit=10)

    assert [entry.unit.id for batch in result.batches for entry in batch.candidates] == ["u1"]
    assert [error.error_type for error in result.errors] == ["MissingMemoryUnit"]
    assert kv.partial_calls == 1
    assert kv.scopes_calls == 0


def test_postgres_relaxed_mget_uses_four_dim_predicate_and_parameter_order(monkeypatch) -> None:
    """PG 放宽分支只约束 org/space/user/agent，参数顺序与谓词一致。"""
    store = PostgresKVStore(dsn="postgresql://example.invalid/db")
    captured: list[tuple[str, tuple]] = []

    def fake_fetch_all(statement, params):
        captured.append((statement, tuple(params)))
        return []

    monkeypatch.setattr(store, "_fetch_all", fake_fetch_all)

    with pytest.raises(NotFoundError):
        store.mget(QUERY, [KEY], relax_session=True)

    statement, params = captured[-1]
    assert (
        "scope_org = %s AND scope_space = %s AND scope_user = %s AND scope_agent = %s"
        in statement
    )
    assert "scope_session" not in statement
    assert params == (QUERY.org, QUERY.space, QUERY.user, QUERY.agent, [KEY])


def test_postgres_strict_mget_still_filters_session(monkeypatch) -> None:
    """严格分支保留 scope_session，缺失仍整批 NotFoundError。"""
    store = PostgresKVStore(dsn="postgresql://example.invalid/db")
    captured: list[tuple[str, tuple]] = []

    def fake_fetch_all(statement, params):
        captured.append((statement, tuple(params)))
        return []

    monkeypatch.setattr(store, "_fetch_all", fake_fetch_all)

    with pytest.raises(NotFoundError):
        store.mget(QUERY, [KEY])

    statement, params = captured[-1]
    assert "scope_session = %s" in statement
    assert params == (
        QUERY.org,
        QUERY.space,
        QUERY.user,
        QUERY.agent,
        QUERY.session,
        [KEY],
    )
