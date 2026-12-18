"""Store 连接类 ConfigSource 晚绑定（F01 §2.1.4 改值）。"""

from __future__ import annotations

import asyncio
import sys
import types
from io import BytesIO
from pathlib import Path
from time import monotonic
from unittest.mock import AsyncMock, MagicMock

import pytest

from jiuwen_memory.common.errors import BackendError, ValidationError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource
from jiuwen_memory.config.routing import ActiveRouter, RoutingKVStore
from jiuwen_memory.storage._privacy_kv import PrivacyKVStore
from jiuwen_memory.storage.fs_impl.local_fs import LocalFSStore
from jiuwen_memory.storage.kv import LeaseRenewal, kv_call_timeout
from jiuwen_memory.storage.kv_impl.encrypted_kv_store import EncryptedKVStore
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.kv_impl.postgres_kv import PostgresKVStore
from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
from jiuwen_memory.storage.security import StorageSecurity
from jiuwen_memory.storage.store_manager_impl import CompositeStoreManager

pytestmark = pytest.mark.unit

_SCOPE = Scope(org="o", user="u")


def test_redis_kv_late_binds_host_port_when_no_url(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = DictConfigSource(
        {
            "kv_store.host": "host-a",
            "kv_store.port": "6379",
            "kv_store.db": "0",
            "kv_store.password": "pw-a",
        }
    )
    store = RedisKVStore(url=None, host="localhost", port=6379, db=0, config_source=cfg)
    created: list[dict] = []

    class _FakeRedis:
        def __init__(self, **kwargs):
            created.append(kwargs)
            self.ping = MagicMock(return_value=True)

        @classmethod
        def from_url(cls, url: str, **kwargs):
            raise AssertionError("should not use from_url when url unbound")

    fake_mod = types.ModuleType("redis")
    fake_mod.Redis = _FakeRedis  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "redis", fake_mod)

    store.health()
    assert created[0]["host"] == "host-a"
    assert created[0]["password"] == "pw-a"

    cfg.put("kv_store.host", "host-b")
    cfg.put("kv_store.password", "pw-b")
    store.health()
    assert created[-1]["host"] == "host-b"
    assert created[-1]["password"] == "pw-b"


@pytest.mark.parametrize(
    ("field", "first", "second"),
    [
        ("url", "redis://a/0", "redis://b/1"),
        ("db", "0", "1"),
        ("dsn", "postgresql://a/db", "postgresql://b/db"),
    ],
)
def test_coordination_pins_live_connection_until_operation_ends(
    monkeypatch, field, first, second,
):
    setting = f"kv_store.{field}"
    config = DictConfigSource({setting: first})
    if field == "dsn":
        store = PostgresKVStore(dsn=first, config_source=config)
        pools = [MagicMock(close=AsyncMock()), MagicMock(close=AsyncMock())]
        monkeypatch.setattr(store, "_create_pool", AsyncMock(side_effect=pools))
        connection = "pool"
    else:
        redis = MagicMock()
        redis.Redis.side_effect = redis.Redis.from_url.side_effect = [MagicMock(), MagicMock()]
        monkeypatch.setitem(sys.modules, "redis", redis)
        store = RedisKVStore(config_source=config)
        connection = "client"

    key = store.coordination_key()
    try:
        with store.bind_coordination(key):
            original = getattr(store, connection)
            config.put(setting, second)
            with store.bind_coordination(key):
                assert getattr(store, connection) is original
            assert store.coordination_key() == key
        assert getattr(store, connection) is not original
        with pytest.raises(BackendError, match="ingest job store changed"):
            with store.bind_coordination(key):
                pytest.fail("stale controller must not access the replacement database")
    finally:
        store.close()


def test_redis_url_cannot_override_binary_mode(monkeypatch):
    redis = MagicMock()
    monkeypatch.setitem(sys.modules, "redis", redis)
    url = "rediss://h/1?decode_responses=true&client_name=a%26b&decode%5Fresponses=false"
    store = RedisKVStore(url=url)
    try:
        store.health()
        redis.Redis.from_url.assert_called_once_with(
            "rediss://h/1?client_name=a%26b", decode_responses=False,
        )
    finally:
        store.close()


@pytest.mark.parametrize("url", ["redis://example.invalid/1?", "unix:///test.sock?db=1&"])
def test_redis_background_timeout_caps_url_options_without_affecting_requests(url):
    pytest.importorskip("redis")
    store = RedisKVStore(url=url + "socket_timeout=60&socket_connect_timeout=1")
    try:
        foreground = store.client
        token = kv_call_timeout.set(5)
        try:
            connection = store.client.connection_pool.make_connection()
            assert connection.socket_timeout == 5
            assert connection.socket_connect_timeout == 1
            assert connection.db == 1
        finally:
            kv_call_timeout.reset(token)
        assert store.client is foreground
        assert foreground.connection_pool.connection_kwargs["socket_timeout"] == 60
    finally:
        store.close()


def test_postgres_background_timeout_cancels_waiting_query(monkeypatch):
    store = PostgresKVStore(dsn="postgresql://example.invalid/db")
    pool = MagicMock(close=AsyncMock())
    monkeypatch.setattr(store, "_create_pool", AsyncMock(return_value=pool))
    cancelled = []

    async def wait_for_slot():
        try:
            await asyncio.sleep(2)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    pool.acquire.return_value.__aenter__.side_effect = wait_for_slot
    token = kv_call_timeout.set(0.05)
    try:
        with pytest.raises(BackendError) as error:
            store.get(_SCOPE, "job")
        assert isinstance(error.value.__cause__, TimeoutError)
        assert cancelled, "the pool waiter must not outlive the timeout"
    finally:
        kv_call_timeout.reset(token)
        store.close()


def test_kv_backend_info_defaults_to_implementation_name() -> None:
    assert InMemoryKVStore().backend_info() == ("InMemoryKVStore", None)


def test_encrypted_kv_reports_the_wrapped_backend(tmp_path: Path, privacy_crypto) -> None:
    path = tmp_path / "encrypted.sqlite"
    raw = SQLiteKVStore(str(path))
    encrypted = EncryptedKVStore(raw, privacy_crypto)

    assert encrypted.backend_info() == ("SQLiteKVStore", str(path.resolve()))
    assert not path.exists()


def test_routing_kv_backend_info_follows_the_active_store(tmp_path: Path) -> None:
    path = tmp_path / "routed.sqlite"
    config = DictConfigSource({"kv_store.active": "memory"})
    router = ActiveRouter(
        namespace="kv_store",
        instances={"memory": InMemoryKVStore(), "sqlite": SQLiteKVStore(str(path))},
        config_source=config,
        default_name="memory",
    )
    routed = RoutingKVStore(router)

    assert routed.backend_info() == ("InMemoryKVStore", None)
    config.put("kv_store.active", "sqlite")
    assert routed.backend_info() == ("SQLiteKVStore", str(path.resolve()))
    assert not path.exists()


def test_kv_proxy_reports_backend_without_scoped_authorization(tmp_path: Path) -> None:
    path = tmp_path / "proxy.sqlite"
    security = MagicMock(spec=StorageSecurity)
    security.authorize.side_effect = AssertionError("metadata is not a scoped operation")
    manager = CompositeStoreManager(kv=SQLiteKVStore(str(path)), security=security)

    assert manager.kv().backend_info() == ("SQLiteKVStore", str(path.resolve()))
    security.authorize.assert_not_called()
    assert not path.exists()


def test_sqlite_kv_late_binds_db_path(tmp_path: Path) -> None:
    path_a = tmp_path / "a.db"
    path_b = tmp_path / "b.db"
    cfg = DictConfigSource({"kv_store.db_path": str(path_a)})
    store = SQLiteKVStore(db_path=str(path_a), config_source=cfg)

    assert store.backend_info() == ("SQLiteKVStore", str(path_a.resolve()))
    assert not path_a.exists()
    store.insert(_SCOPE, "k", b"v1")
    assert store.get(_SCOPE, "k") == b"v1"
    assert path_a.exists()

    cfg.put("kv_store.db_path", str(path_b))
    assert store.backend_info() == ("SQLiteKVStore", str(path_b.resolve()))
    assert not path_b.exists()
    store.insert(_SCOPE, "k", b"v2")
    assert store.get(_SCOPE, "k") == b"v2"
    assert path_b.exists()
    # 旧库仍保留原值；切换不迁移
    other = SQLiteKVStore(db_path=str(path_a))
    assert other.get(_SCOPE, "k") == b"v1"
    other.close()
    store.close()


def test_local_fs_late_binds_root(tmp_path: Path) -> None:
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    cfg = DictConfigSource({"fs_store.root": str(root_a)})
    store = LocalFSStore(root=str(root_a), config_source=cfg)

    ref = store.insert(_SCOPE, "f.txt", BytesIO(b"aaa"))
    assert store.get(_SCOPE, ref).read() == b"aaa"

    cfg.put("fs_store.root", str(root_b))
    store.insert(_SCOPE, "g.txt", BytesIO(b"bbb"))
    assert store.get(_SCOPE, "g.txt").read() == b"bbb"
    # 切换 root 不迁移：旧文件仍在 root_a
    assert any(root_a.rglob("f.txt"))
    assert any(root_b.rglob("g.txt"))


def test_milvus_late_binds_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    from jiuwen_memory.storage.vector_impl.milvus_vector import MilvusVectorStore

    cfg = DictConfigSource({"vector_store.uri": "http://milvus-a:19530"})
    store = MilvusVectorStore(
        uri="http://fallback:19530",
        dim=4,
        config_source=cfg,
    )
    created: list[str] = []

    class _FakeClient:
        def __init__(self, uri: str, **kwargs):
            created.append(uri)

        @staticmethod
        def has_collection(name: str, timeout: float | None = None) -> bool:
            return True

        @staticmethod
        def load_collection(name: str, timeout: float | None = None, _async: bool = False) -> None:
            return None

    fake_pymilvus = types.ModuleType("pymilvus")
    fake_pymilvus.MilvusClient = _FakeClient  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pymilvus", fake_pymilvus)

    _ = store.client
    assert created == ["http://milvus-a:19530"]
    cfg.put("vector_store.uri", "http://milvus-b:19530")
    _ = store.client
    assert created[-1] == "http://milvus-b:19530"


def test_elasticsearch_late_binds_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    from jiuwen_memory.storage.fulltext_impl.elasticsearch_fulltext import (
        ElasticsearchFulltextStore,
    )

    cfg = DictConfigSource({"fulltext_store.hosts": "http://es-a:9200"})
    store = ElasticsearchFulltextStore(hosts="http://fallback:9200", config_source=cfg)
    created: list[object] = []

    class _Indices:
        @staticmethod
        def exists(index: str) -> bool:
            return True

        @staticmethod
        def put_mapping(**kwargs) -> None:
            return None

        @staticmethod
        def create(**kwargs) -> None:
            return None

    class _FakeES:
        def __init__(self, hosts, **kwargs):
            created.append(hosts)
            self.indices = _Indices()

    fake = types.ModuleType("elasticsearch")
    fake.Elasticsearch = _FakeES  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "elasticsearch", fake)

    _ = store.client
    assert created[0] == "http://es-a:9200"
    cfg.put("fulltext_store.hosts", "http://es-b:9200")
    _ = store.client
    assert created[-1] == "http://es-b:9200"


def test_pg_store_base_late_binds_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    from jiuwen_memory.storage._pg import PgStoreBase

    class _Tiny(PgStoreBase):
        async def _ensure_schema(self, pool) -> None:
            return None

    cfg = DictConfigSource({"kv_store.dsn": "postgresql://a/db"})
    store = _Tiny(
        dsn="postgresql://fallback/db",
        schema="public",
        table="t",
        pool_min_size=1,
        pool_max_size=1,
        connect_timeout=1.0,
        application_name="t",
        auto_create_schema=False,
        config_source=cfg,
        config_namespace="kv_store",
        config_dsn_field="dsn",
    )
    pools: list[str] = []

    class _Pool:
        def __init__(self, dsn: str, **kwargs):
            pools.append(dsn)

        async def close(self):
            return None

    fake_asyncpg = types.ModuleType("asyncpg")

    async def create_pool(dsn=None, **kwargs):
        return _Pool(dsn, **kwargs)

    fake_asyncpg.create_pool = create_pool  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "asyncpg", fake_asyncpg)

    _ = store.pool
    assert pools == ["postgresql://a/db"]
    cfg.put("kv_store.dsn", "postgresql://b/db")
    _ = store.pool
    assert pools[-1] == "postgresql://b/db"


def test_nano_graph_late_binds_working_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jiuwen_memory.storage.graph_impl import nano_graphrag_graph as mod

    dir_a = tmp_path / "ga"
    dir_b = tmp_path / "gb"
    cfg = DictConfigSource({"graph_store.working_dir": str(dir_a)})

    class _FakeStorage:
        def __init__(self, namespace: str, global_config: dict):
            self.namespace = namespace
            self.working_dir = global_config["working_dir"]

    monkeypatch.setattr(mod, "_networkx_storage_cls", lambda: _FakeStorage)
    store = mod.NanoGraphRAGGraphStore(working_dir=str(dir_a), config_source=cfg)
    # 无公共注入口：字符串 getattr 避免 G.CLS.11 protected-access
    s1 = getattr(store, "_store")(_SCOPE)
    assert Path(s1.working_dir) == dir_a.resolve()

    cfg.put("graph_store.working_dir", str(dir_b))
    s2 = getattr(store, "_store")(_SCOPE)
    assert Path(s2.working_dir) == dir_b.resolve()
    assert s1 is not s2


def test_fusion_late_binds_uri_and_working_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jiuwen_memory.storage.fusion_impl.milvus_graph_fusion import MilvusGraphFusionStore

    cfg = DictConfigSource(
        {
            "fusion_store.uri": "http://fusion-a:19530",
            "fusion_store.working_dir": str(tmp_path / "fa"),
        }
    )
    created: list[str] = []

    class _FakeClient:
        def __init__(self, uri: str, **kwargs):
            created.append(uri)

        @staticmethod
        def has_collection(name: str, timeout: float | None = None) -> bool:
            return True

        @staticmethod
        def load_collection(name: str, timeout: float | None = None, _async: bool = False) -> None:
            return None

    fake_pymilvus = types.ModuleType("pymilvus")
    fake_pymilvus.MilvusClient = _FakeClient  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pymilvus", fake_pymilvus)

    class _FakeStorage:
        def __init__(self, namespace: str, global_config: dict):
            self.working_dir = global_config["working_dir"]

    monkeypatch.setattr(
        "jiuwen_memory.storage.fusion_impl.milvus_graph_fusion._networkx_storage_cls",
        lambda: _FakeStorage,
    )

    store = MilvusGraphFusionStore(
        working_dir=str(tmp_path / "fallback"),
        dim=4,
        milvus={"uri": "http://fallback:19530"},
        config_source=cfg,
    )
    # 无公共注入口：字符串 getattr 避免 G.CLS.11 protected-access
    _ = getattr(store, "_vec").client
    assert created[0] == "http://fusion-a:19530"

    cfg.put("fusion_store.uri", "http://fusion-b:19530")
    _ = getattr(store, "_vec").client
    assert created[-1] == "http://fusion-b:19530"

    g1 = getattr(store, "_graph")(_SCOPE)
    cfg.put("fusion_store.working_dir", str(tmp_path / "fb"))
    g2 = getattr(store, "_graph")(_SCOPE)
    assert Path(g1.working_dir) != Path(g2.working_dir)


def test_sqlite_literal_home_is_not_expanded_for_coordination(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cfg = DictConfigSource({"kv_store.db_path": "~/data.db"})
    store = SQLiteKVStore(config_source=cfg)
    try:
        original = store.coordination_key()
        store.insert(_SCOPE, "k", b"first")
        literal = tmp_path / "~" / "data.db"
        assert literal.exists()
        cfg.put("kv_store.db_path", str(literal))
        with store.bind_coordination(original):
            assert store.get(_SCOPE, "k") == b"first"
        other = Path.home() / "data.db"
        cfg.put("kv_store.db_path", str(other))
        with pytest.raises(BackendError, match="store changed"), store.bind_coordination(original):
            pytest.fail("literal ~ and the home directory refer to different databases")
        assert not other.exists()
    finally:
        store.close()


def test_renew_keeps_ciphertext(privacy_crypto):
    raw = InMemoryKVStore()
    routed = RoutingKVStore(ActiveRouter(
        namespace="kv_store", instances={"a": raw},
        config_source=DictConfigSource({}), default_name="a",
    ))
    protected = PrivacyKVStore(EncryptedKVStore(routed, privacy_crypto), MagicMock())
    store = CompositeStoreManager(kv=protected).kv()
    assert store.supports_lease_renewal()
    key = "/ingest/leases/job"
    store.insert(_SCOPE, key, b"active", ttl=10)
    value = raw.get(_SCOPE, key)
    assert value != b"active"
    assert store.renew_leases([(_SCOPE, key)], ttl=60, deadline=monotonic() + 2) == [
        LeaseRenewal.RENEWED
    ]
    assert raw.remaining_ttl(_SCOPE, key) > 50
    assert raw.get(_SCOPE, key) == value
    assert store.get(_SCOPE, key) == b"active"
    with pytest.raises(ValidationError):
        protected.renew_leases([(_SCOPE, "/memory/id")], ttl=60, deadline=monotonic() + 2)
