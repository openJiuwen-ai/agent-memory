"""RoutingStoreManager/RoutingDomainStore：按 active 动态选用（F02/Store拆分 F07）。"""

from __future__ import annotations

from time import monotonic
from unittest.mock import MagicMock

import pytest

from jiuwen_memory.common.errors import BackendError, PermissionDeniedError, ValidationError
from jiuwen_memory.common.type_def import Context, MemoryUnit, Scope, Segment
from jiuwen_memory.common.type_def.entity import EntityStoreFilters
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource
from jiuwen_memory.config.routing import ActiveRouter, RoutingStoreManager
from jiuwen_memory.storage.kv import LeaseRenewal
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.security import StorageAction, StorageSecurity
from jiuwen_memory.storage.store_manager_impl import CompositeStoreManager
from jiuwen_memory.storage.types import VectorQuery, VectorRecord
from jiuwen_memory.storage.vector_impl.in_memory_vector_store import InMemoryVectorStore
from tests.conftest import make_storage

pytestmark = pytest.mark.unit

_SCOPE = Scope(org="o", user="u")


def _unit(unit_id: str, content: str = "c") -> MemoryUnit:
    return MemoryUnit(id=unit_id, scope=_SCOPE, segments=[Segment(content=content)])


def _router(
    instances: dict[str, CompositeStoreManager],
    cfg: DictConfigSource,
    default: str = "ops",
) -> ActiveRouter:
    return ActiveRouter(
        namespace="store_manager",
        instances=instances,
        config_source=cfg,
        default_name=default,
    )


def test_routing_store_manager_switches_by_active() -> None:
    ops = make_storage(kv=InMemoryKVStore())
    compliance = make_storage(kv=InMemoryKVStore())
    cfg = DictConfigSource({"store_manager.active": "ops"})
    storage = RoutingStoreManager(_router({"ops": ops, "compliance": compliance}, cfg))

    domain = storage.domain_store()
    domain.add(_SCOPE, [_unit("in-ops")])
    assert {u.id for u in domain.list(_SCOPE).items} == {"in-ops"}

    cfg.put("store_manager.active", "compliance")
    assert domain.list(_SCOPE).items == [], "切换后旧实例数据不可见（无迁移）"
    domain.add(_SCOPE, [_unit("in-compliance")])
    assert {u.id for u in domain.list(_SCOPE).items} == {"in-compliance"}

    cfg.put("store_manager.active", "ops")
    assert {u.id for u in domain.list(_SCOPE).items} == {"in-ops"}


def test_routed_shared_profile_delete_reaches_active_document_store(tmp_path):
    from jiuwen_memory.control.engine_impl.doc_mode_support import delete_document
    from tests.unit.storage.test_composite_domain_store import SCOPE, _build_doc_store, _write_unit

    backend = _build_doc_store(tmp_path)
    _write_unit(backend, "profile", "profile fact", metadata={
        "memory_class": "user_profile", "md_filename": "USER.md", "md_title": "Profile",
    })
    manager = MagicMock()
    manager.domain_store.return_value = backend
    cfg = DictConfigSource({"store_manager.active": "docs"})
    storage = RoutingStoreManager(_router({"docs": manager}, cfg, default="docs"))
    context = Context(scope=SCOPE, extensions={"_authorized_profile_scopes": [SCOPE]})
    assert delete_document(storage.domain_store(), context, "USER.md", "", "profile") == ["profile"]
    assert (tmp_path / "USER.md").read_text(encoding="utf8") == ""
    assert backend.get(SCOPE, ["profile"]) == []


def test_routing_store_manager_unknown_active_raises() -> None:
    cfg = DictConfigSource({"store_manager.active": "ghost"})
    storage = RoutingStoreManager(
        _router({"ops": make_storage(kv=InMemoryKVStore())}, cfg)
    )
    with pytest.raises(ValidationError, match="ghost"):
        storage.health()


def test_lazy_port_follows_active_after_construct_cache() -> None:
    """模拟 IndexBuilder：构造期缓存 manager.vector()，切换 active 后仍打到新实例。"""
    vec_a = InMemoryVectorStore()
    vec_b = InMemoryVectorStore()
    instance_a = CompositeStoreManager(kv=InMemoryKVStore(), vector=vec_a)
    instance_b = CompositeStoreManager(kv=InMemoryKVStore(), vector=vec_b)
    cfg = DictConfigSource({"store_manager.active": "a"})
    storage = RoutingStoreManager(
        _router({"a": instance_a, "b": instance_b}, cfg, default="a")
    )

    # 构造期握端口（与 VectorIndexBuilder / VectorDedup 相同）
    cached_vector = storage.vector()
    assert cached_vector is storage.vector(), "默认端口代理对象身份应稳定"

    rec_a = VectorRecord(id="va", vector=[1.0, 0.0], metadata={})
    cached_vector.insert(_SCOPE, [rec_a])
    assert instance_a.vector().get(_SCOPE, ["va"]), "active=a 时应写入实例 a"
    assert instance_b.vector().get(_SCOPE, ["va"]) == []

    cfg.put("store_manager.active", "b")
    rec_b = VectorRecord(id="vb", vector=[0.0, 1.0], metadata={})
    cached_vector.insert(_SCOPE, [rec_b])
    assert instance_b.vector().get(_SCOPE, ["vb"]), "切换后缓存端口须打到实例 b"
    assert instance_a.vector().get(_SCOPE, ["vb"]) == []
    hits = cached_vector.search(_SCOPE, VectorQuery(vector=[0.0, 1.0], top_k=1))
    assert hits and hits[0].id == "vb"


def test_coordinated_kv_keeps_the_selected_authorized_port() -> None:
    class DenyInserts(StorageSecurity):
        def authorize(self, access, scope, action, resource):
            if action is StorageAction.ADD:
                raise PermissionDeniedError("insert denied")

    a = CompositeStoreManager(kv=InMemoryKVStore())
    b = CompositeStoreManager(kv=InMemoryKVStore(), security=DenyInserts())
    cfg = DictConfigSource({"store_manager.active": "a"})
    manager = RoutingStoreManager(_router({"a": a, "b": b}, cfg, default="a"))
    cached_kv = manager.kv()
    key = cached_kv.coordination_key()

    with cached_kv.bind_coordination(key):
        cfg.put("store_manager.active", "b")
        cached_kv.insert(_SCOPE, "during", b"a")
        assert cached_kv.coordination_key() == key
        lease = "/ingest/leases/job"
        cached_kv.insert(_SCOPE, lease, b"active", ttl=1)
        assert cached_kv.supports_lease_renewal()
        assert cached_kv.renew_leases([(_SCOPE, lease)], ttl=30, deadline=monotonic() + 2) == [
            LeaseRenewal.RENEWED
        ]
        assert a.kv().remaining_ttl(_SCOPE, lease) > 20
        assert not b.kv().exists(_SCOPE, lease)

    assert a.kv().get(_SCOPE, "during") == b"a"
    assert not b.kv().exists(_SCOPE, "during")
    with pytest.raises(PermissionDeniedError, match="insert denied"):
        cached_kv.insert(_SCOPE, "after", b"b")
    with pytest.raises(BackendError, match="store changed"), cached_kv.bind_coordination(key):
        pytest.fail("stale coordination key was accepted")


def test_capabilities_follow_active() -> None:
    kv_only = CompositeStoreManager(kv=InMemoryKVStore())
    with_vector = CompositeStoreManager(kv=InMemoryKVStore(), vector=InMemoryVectorStore())
    cfg = DictConfigSource({"store_manager.active": "kv"})
    storage = RoutingStoreManager(
        _router({"kv": kv_only, "vec": with_vector}, cfg, default="kv")
    )
    assert storage.has_kv() and not storage.has_vector()
    cfg.put("store_manager.active", "vec")
    assert storage.has_vector()


def test_entity_port_follows_active() -> None:
    """ENTITY 端口（Store拆分 F07 第七席）与其余六类同样随 active 切换，走同一 _lazy_port 机制。"""
    from tests.unit.construction.test_entity_linker import InMemoryEntityStore

    ent = InMemoryEntityStore()
    kv_only = CompositeStoreManager(kv=InMemoryKVStore())
    with_entity = CompositeStoreManager(kv=InMemoryKVStore(), entity=ent)
    cfg = DictConfigSource({"store_manager.active": "kv"})
    storage = RoutingStoreManager(
        _router({"kv": kv_only, "ent": with_entity}, cfg, default="kv")
    )

    assert not storage.has_entity()
    # 构造期握端口（与 KeywordRecaller / EntityLinkService 相同）
    cached_entity = storage.entity()
    assert cached_entity is storage.entity(), "默认端口代理对象身份应稳定"

    cfg.put("store_manager.active", "ent")
    assert storage.has_entity()
    # 缓存的惰性端口在切换后解析到新实例；_LazyStorePort 透明转发不做签名假设
    cached_entity.ensure_index()
    assert cached_entity.find_by_entity_text_hash(
        Scope(space="space"), ("h1",), filters=EntityStoreFilters(actor_id="u1")
    ) == []


def test_routing_store_manager_delegates_management_to_mock() -> None:
    """管理面方法每次 get()，与 Store 级 Routing 同构。"""
    a = MagicMock(name="store-manager-a")
    b = MagicMock(name="store-manager-b")
    a.capabilities.return_value = frozenset()
    b.capabilities.return_value = frozenset()
    cfg = DictConfigSource({"store_manager.active": "a"})
    storage = RoutingStoreManager(
        ActiveRouter(
            namespace="store_manager",
            instances={"a": a, "b": b},
            config_source=cfg,
            default_name="a",
        )
    )
    storage.health()
    a.health.assert_called_once()
    cfg.put("store_manager.active", "b")
    storage.health()
    b.health.assert_called_once()


def test_routing_store_manager_document_ports_follow_active() -> None:
    """markdown/shadow_index 端口（Store拆分 F07 文档模式）与其余端口同机制随 active 切换。"""
    a = MagicMock(name="store-manager-a")
    b = MagicMock(name="store-manager-b")
    a.capabilities.return_value = frozenset()
    b.capabilities.return_value = frozenset()
    a.has_markdown.return_value = False
    a.has_shadow_index.return_value = False
    b.has_markdown.return_value = True
    b.has_shadow_index.return_value = True
    cfg = DictConfigSource({"store_manager.active": "a"})
    storage = RoutingStoreManager(
        ActiveRouter(
            namespace="store_manager",
            instances={"a": a, "b": b},
            config_source=cfg,
            default_name="a",
        )
    )

    assert storage.has_markdown() is False
    assert storage.has_shadow_index() is False

    # 构造期握端口（与 DocumentIndexBuilder / ShadowRecaller 相同）：惰性代理，不解析。
    cached_md = storage.markdown()
    assert cached_md is storage.markdown(), "默认端口代理对象身份应稳定"
    cached_shadow = storage.shadow_index()
    assert cached_shadow is storage.shadow_index()
    a.markdown.assert_not_called()
    a.shadow_index.assert_not_called()

    cfg.put("store_manager.active", "b")
    assert storage.has_markdown() is True
    assert storage.has_shadow_index() is True
    # 缓存的惰性端口在切换后解析到新实例
    cached_md.health()
    b.markdown.assert_called_once_with("default")
    cached_shadow.health()
    b.shadow_index.assert_called_once_with("default")


@pytest.mark.parametrize("selector", [None, "A\nB"])
def test_routed_document_read_preserves_block_filter_and_authorized_path(selector):
    """Routing preserves optional selectors and the exact trusted document path."""
    backend = MagicMock()
    manager = MagicMock()
    manager.domain_store.return_value = backend
    cfg = DictConfigSource({"store_manager.active": "docs"})
    storage = RoutingStoreManager(_router({"docs": manager}, cfg, default="docs"))
    path = "memory/collective/projects/repo/teams/reviewers/MEMORY.md"
    result = storage.domain_store().read_md_file(
        _SCOPE, "MEMORY.md", body_contains=selector, team="reviewers", collective_path=path,
    )
    assert result is backend.read_md_file.return_value
    backend.read_md_file.assert_called_once_with(
        _SCOPE, "MEMORY.md", project="", line_range=None, access=None,
        team="reviewers", collective_path=path,
        **({"body_contains": selector} if selector is not None else {}),
    )
