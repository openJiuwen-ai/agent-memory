"""Issue #390: KV recall materialization follows hierarchical retrieval Scope."""

from contextlib import contextmanager
from dataclasses import replace

import pytest

from jiuwen_memory.common.errors import NotFoundError, PermissionDeniedError
from jiuwen_memory.common.type_def import MemoryUnit, Scope, Segment, memory_key
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.kv_impl.mysql_kv import MySQLKVStore
from jiuwen_memory.storage.kv_impl.postgres_kv import PostgresKVStore
from jiuwen_memory.storage.kv_impl.shard_routed_kv import ShardRoutedKVStore
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
from jiuwen_memory.storage.security import StorageAction, StorageSecurity
from jiuwen_memory.storage.shard_routing import RuleBasedShardResolver
from tests.conftest import make_storage
from tests.unit.storage.mysql_fixtures import RecordingCursor

pytestmark = pytest.mark.unit


@pytest.fixture(params=["memory", "sqlite"])
def kv(request, tmp_path):
    store = (
        InMemoryKVStore() if request.param == "memory"
        else SQLiteKVStore(str(tmp_path / "kv.sqlite3"))
    )
    yield store
    if request.param == "sqlite":
        store.close()


def _put(kv, scope, uid, *, ttl=0.0):
    unit = MemoryUnit(id=uid, scope=scope, segments=[Segment(content=uid)])
    kv.insert(scope, memory_key(uid), dumps(unit), ttl=ttl)
    return unit


def test_cross_session_materialization_preserves_order_and_missing_semantics(kv):
    query_scope = Scope(org="demo", user="alice")
    first = _put(kv, replace(query_scope, session="s-1"), "one")
    second = _put(kv, replace(query_scope, session="s-2"), "two")
    domain = make_storage(kv=kv).domain_store()

    result = domain.get_for_recall(query_scope, ["two", "missing", "one", "two"])

    assert result == [second, first, second], "跨 session 候选应按输入顺序物化"
    assert domain.get(query_scope, ["one", "two"]) == [], "普通点读仍严格匹配五维"
    assert domain.list(query_scope).items == [], "列表不放宽 session"
    with pytest.raises(NotFoundError):
        kv.mget(query_scope, [memory_key("one")])
    assert domain.get_for_recall(first.scope, ["one", "two"]) == [first]


@pytest.mark.parametrize("axis", ["org", "space", "user", "agent", "session"])
def test_recall_materialization_respects_each_explicit_dimension(kv, axis):
    query_scope = Scope(org="demo", space="work", user="alice", agent="bot", session="s-1")
    wanted = _put(kv, query_scope, "wanted")
    _put(kv, replace(query_scope, **{axis: "other"}), "foreign")
    domain = make_storage(kv=kv).domain_store()

    assert domain.get_for_recall(query_scope, ["foreign", "wanted"]) == [wanted], (
        f"显式 {axis} 不得被检索物化放宽"
    )


def test_empty_space_does_not_read_named_space(kv):
    query_scope = Scope(org="demo", user="alice")
    _put(kv, replace(query_scope, space="work", session="s-1"), "foreign")
    assert make_storage(kv=kv).domain_store().get_for_recall(query_scope, ["foreign"]) == []


def test_empty_recall_batch_does_not_enumerate_namespaces(kv, monkeypatch):
    def unexpected():
        pytest.fail("empty candidate batch must not enumerate namespaces")

    monkeypatch.setattr(kv, "scopes", unexpected)
    assert kv.mget_for_recall(Scope(org="demo"), []) == []


def test_recall_materialization_uses_hierarchical_agent_scope(kv):
    query_scope = Scope(org="demo", user="alice")
    unit = _put(kv, replace(query_scope, agent="bot", session="s-1"), "one")
    assert make_storage(kv=kv).domain_store().get_for_recall(query_scope, ["one"]) == [unit]


def test_recall_materialization_skips_expired_corrupt_and_misbound_records(kv):
    query_scope = Scope(org="demo", user="alice")
    owner = replace(query_scope, session="s-1")
    valid = _put(kv, owner, "valid")
    _put(kv, owner, "expired", ttl=-1)
    kv.insert(owner, memory_key("corrupt"), b"{broken json")
    foreign = MemoryUnit(id="misbound", scope=replace(owner, user="bob"))
    kv.insert(owner, memory_key("misbound"), dumps(foreign))
    kv.insert(owner, memory_key("wrong-id"), dumps(valid))

    result = make_storage(kv=kv).domain_store().get_for_recall(
        query_scope, ["expired", "corrupt", "misbound", "wrong-id", "missing", "valid"]
    )
    assert result == [valid], "物化必须读取未过期且归属、ID 与存储位置相符的真源"


def test_recall_materialization_omits_ambiguous_ids(kv):
    query_scope = Scope(org="demo", user="alice")
    _put(kv, replace(query_scope, session="s-1"), "duplicate")
    _put(kv, replace(query_scope, session="s-2"), "duplicate")
    valid = _put(kv, query_scope, "valid")

    result = make_storage(kv=kv).domain_store().get_for_recall(
        query_scope, ["duplicate", "valid"]
    )
    assert result == [valid], "仅含 ID 的候选无法区分同 ID 的多个 Scope，不能任取一个"


def test_recall_materialization_does_not_require_global_admin(kv):
    query_scope = Scope(org="demo", user="alice")
    unit = _put(kv, replace(query_scope, session="s-1"), "one")

    class ReadOnlySecurity(StorageSecurity):
        def authorize(self, access, scope, action, resource):
            if action is not StorageAction.GET or scope.org != "demo" or scope.user != "alice":
                raise PermissionDeniedError(action.value)

    domain = make_storage(kv=kv, security=ReadOnlySecurity()).domain_store()
    assert domain.get_for_recall(query_scope, ["one"]) == [unit], (
        "检索物化是作用域内的读取，不能要求调用者具备全局 Scope 枚举管理权限"
    )


@pytest.mark.parametrize("session", ["", "s-1"])
def test_postgres_recall_read_pushes_scope_keys_and_expiry_down(monkeypatch, session):
    store = PostgresKVStore(dsn="postgresql://example.invalid/db")
    query_scope = Scope(org="demo", user="alice", session=session)
    owner = replace(query_scope, session="s-1")
    key = memory_key("one")
    statements = []

    def fetch(statement, params):
        statements.append((statement, params))
        return [(owner.org, owner.space, owner.user, owner.agent, owner.session, key, b"value")]

    monkeypatch.setattr(store, "_fetch_all", fetch)
    assert store.mget_for_recall(query_scope, [key, key]) == [(owner, key, b"value")]
    statement, params = statements[0]
    assert "scope_org = %s" in statement and "scope_space = %s" in statement
    assert "scope_user = %s" in statement
    assert ("scope_session = %s" in statement) is bool(session)
    assert "key = ANY(%s)" in statement
    assert "expires_at > extract(epoch from clock_timestamp())" in statement
    assert params == ("demo", "", "alice", *([session] if session else []), [key])
    assert store.mget_for_recall(query_scope, []) == []
    assert len(statements) == 1, "空候选不能访问数据库"


@pytest.mark.parametrize("allowed", [True, False])
def test_recall_authorizes_actual_owner_before_value_read(kv, monkeypatch, allowed):
    query_scope = Scope(org="demo", user="alice")
    owner = replace(query_scope, session="private")
    expected = _put(kv, owner, "one")
    access = object()
    checked = []
    reads = []
    original = kv.mget

    def read(scope, keys):
        reads.append(scope)
        return original(scope, keys)

    class SessionSecurity(StorageSecurity):
        def authorize(self, received_access, scope, action, resource):
            assert received_access is access
            checked.append(scope)
            if scope == owner and not allowed:
                raise PermissionDeniedError("private session")

    monkeypatch.setattr(kv, "mget", read)
    domain = make_storage(kv=kv, security=SessionSecurity()).domain_store()
    if allowed:
        assert domain.get_for_recall(query_scope, ["one"], access=access) == [expected]
        assert reads == [owner]
    else:
        with pytest.raises(PermissionDeniedError, match="private session"):
            domain.get_for_recall(query_scope, ["one"], access=access)
        assert not reads, "实际归属拒绝时不能读取正文"
    assert query_scope in checked and owner in checked


def test_postgres_owner_denial_precedes_plaintext_query(monkeypatch):
    store = PostgresKVStore(dsn="postgresql://example.invalid/db")
    query_scope = Scope(org="demo", user="alice")
    owner = replace(query_scope, session="private")

    def fetch(statement, params):
        assert "SELECT DISTINCT scope_org" in statement
        assert "value" not in statement, "授权前只允许查询坐标，不能查询正文"
        return [(owner.org, owner.space, owner.user, owner.agent, owner.session)]

    def deny(scope):
        assert scope == owner
        raise PermissionDeniedError("private session")

    monkeypatch.setattr(store, "_fetch_all", fetch)
    with pytest.raises(PermissionDeniedError):
        store.mget_for_recall(query_scope, [memory_key("one")], authorize_owner=deny)


def test_sharded_recall_materialization_uses_actual_owner_for_placement():
    query_scope = Scope(org="demo", user="alice")
    kv = ShardRoutedKVStore(
        resolver=RuleBasedShardResolver(shards=["main"], default_shard="main", rules=[]),
        passthrough=InMemoryKVStore(),
        placement=InMemoryKVStore(),
        shard_stores={"main": InMemoryKVStore()},
    )
    unit = _put(kv, replace(query_scope, session="s-1"), "one")
    _put(kv, replace(query_scope, user="bob", session="s-1"), "foreign")

    result = make_storage(kv=kv).domain_store().get_for_recall(
        query_scope, ["missing", "foreign", "one"]
    )
    assert result == [unit], "分片定位须使用命中的完整落盘 Scope"


def test_mysql_owner_denial_precedes_plaintext_query():
    """MySQL 下推版同样只在授权后取明文：授权前只查 owner 坐标。"""
    store = MySQLKVStore(
        dsn="mariadb://user:secret@example.invalid:3306/memory", dialect="mariadb"
    )
    query_scope = Scope(org="demo", user="alice")
    owner = replace(query_scope, session="private")
    executed: list[str] = []

    @contextmanager
    def transaction(deadline=None):
        cursor = RecordingCursor(batches=[
            [(owner.org, owner.space, owner.user, owner.agent, owner.session)],
        ])
        yield cursor
        executed.extend(sql for sql, _ in cursor.calls)

    store.transaction = transaction

    def deny(scope):
        assert scope == owner
        assert all("value" not in sql for sql in executed), "授权前不得查询正文"
        raise PermissionDeniedError("private session")

    with pytest.raises(PermissionDeniedError):
        store.mget_for_recall(query_scope, [memory_key("one")], authorize_owner=deny)
