# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CompositeStoreManager — 默认管理面实现。

组合九类 Store + 端口代理 + 健康聚合；数据面实例由 manager 工厂内的
``DomainStoreProducer.build`` 构建并经 :meth:`bind_domain_store` 注入（装配链路见
模块尾部 ``_build``）。召回路装配在 manager ``_build`` 末尾完成（F06 内收设计保留）：
按 ``vector_enabled`` / ``graph_enabled`` / ``layers_index_enabled`` 与 ``*_recaller``
配置同步组装，装配错误 fail-fast。

命名数据面（F07）：``domain_store(name)`` 多槽——``default`` 之外可经
``store_manager.<inst>.params.domain_stores`` 声明任意命名数据面（差异 = 检索
profile：``preferred_retrieval_pipeline`` + recaller 选择键覆盖）；各套共享同一
物理 Store 集。

命名端口（F07）：九类存储命名空间（含 ``shadow_index``）下所有具名实例（含 ``default``）**全量自动**
成为端口（声明即端口）；encrypted 的明文 raw 若以具名声明会随之暴露，raw 推荐
inline 声明（见 F04/S06）；统一加密开关开启后具名 raw 别名也指向保护对象。

recaller builder 会经 ``StoreManagerProducer.resolve`` 回取本 manager 实例，故工厂
先把构建中的实例预注册进具名缓存再组装召回路，打破循环依赖：具名构建用
``config.name`` 预注册；匿名构建用合成名（``id(manager)`` 唯一）预注册并把 manager
引用注入 recaller params。详见 F06/F07 特性文档。
"""

from __future__ import annotations

from typing import Any, cast

from jiuwen_memory.common.errors import (
    BackendError,
    PermissionDeniedError,
    UnsupportedStorageCapabilityError,
    ValidationError,
)
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import RetrievalPipeline, Scope
from jiuwen_memory.common.type_def.entity import EntityOpType
from jiuwen_memory.config.context import ComponentConfig
from jiuwen_memory.storage.domain_store import DomainStore, DomainStoreProducer
from jiuwen_memory.storage.domain_store_impl import CompositeDomainStore
from jiuwen_memory.storage.entity_store import EntityStore, EntityStoreProducer
from jiuwen_memory.storage.fs import FsProducer, FSStore
from jiuwen_memory.storage.fulltext import FulltextProducer, FulltextStore
from jiuwen_memory.storage.fusion import FusionProducer, FusionStore
from jiuwen_memory.storage.graph import GraphProducer, GraphStore
from jiuwen_memory.storage.kv import KvProducer, KVStore, LeaseRenewal, lease_remaining
from jiuwen_memory.storage.markdown import MarkdownProducer, MarkdownStore
from jiuwen_memory.storage.security import (
    AllowAllStorageSecurity,
    StorageAction,
    StorageSecurity,
)
from jiuwen_memory.storage.shadow import DocumentShadowIndex, ShadowIndexProducer
from jiuwen_memory.storage.shard_port import (
    ShardLocatorConsumer,
    ShardPlacementOwner,
    ShardRoutedPort,
)
from jiuwen_memory.storage.store_manager import (
    StorageCapability,
    StoreManager,
    StoreManagerProducer,
)
from jiuwen_memory.storage.vector import VectorProducer, VectorStore, resolve_search_batch

logger = get_logger(__name__)


class _AuthorizedStoreProxy:
    """给现有 Store 方法增加可选 access，同时避免暴露原始实例。"""

    def __init__(self, store: Any, security: StorageSecurity, resource: str,
                 *, default_policy: bool = False) -> None:
        self._store = store
        self._security = security
        self._resource = resource
        self._default_policy = default_policy

    def space_queries(self):
        # A custom policy can authorize individual underlying keys differently.
        if self._default_policy:
            return self._store.space_queries()
        return None

    def __getattr__(self, name: str) -> Any:
        member = getattr(self._store, name)
        if not callable(member):
            return member

        # Backend metadata and coordination do not access scoped records.
        # CRUD still passes through the authorization wrapper.
        if name in {
            "backend_info",
            "capabilities",
            "coordination_key",
            "bind_coordination",
            "supports_compare_and_swap",
            "supports_lease_renewal",
            "score_higher_is_better",
            "similarity_metric",
            "supports_shared_records",
            "supports_remaining_ttl",
        }:
            return member

        if name == "mget_for_recall":
            def recall_read(scope, keys, *, access=None):
                def authorize_owner(owner):
                    self._security.authorize(access, owner, StorageAction.GET, self._resource)

                authorize_owner(scope)
                return member(scope, keys, authorize_owner=authorize_owner)

            return recall_read

        if name == "renew_leases":
            def renew_leases(
                keys: list[tuple[Scope, str]], *, ttl: float, deadline: float, access=None
            ) -> list[LeaseRenewal]:
                if not keys:
                    return []
                admitted = []
                positions = []
                results = [LeaseRenewal.RETRY] * len(keys)
                try:
                    for index, (scope, key) in enumerate(keys):
                        lease_remaining(deadline)
                        try:
                            self._security.authorize(
                                access, scope, StorageAction.UPDATE, self._resource
                            )
                        except PermissionDeniedError:
                            results[index] = LeaseRenewal.DENIED
                            continue
                        admitted.append((scope, key))
                        positions.append(index)
                    if not admitted:
                        return results
                    lease_remaining(deadline)
                    renewed = member(admitted, ttl=ttl, deadline=deadline)
                    lease_remaining(deadline)
                    if len(renewed) != len(admitted):
                        raise BackendError("invalid lease renewal result count")
                except (BackendError, TimeoutError) as exc:
                    # A transient failure must not turn an explicit denial into a retry.
                    if LeaseRenewal.DENIED in results:
                        logger.warning("partial lease renewal failure", exc_info=True)
                        return results
                    if isinstance(exc, TimeoutError):
                        raise BackendError("lease renewal timed out") from exc
                    raise
                for index, result in zip(positions, renewed, strict=True):
                    results[index] = result
                return results

            return renew_leases

        if name == "compare_and_swap_many":
            def compare_many(scope, writes=None, *, access=None):
                # 兼容 KVStore 的单参数批写及 DomainStore 显式传入归属域的调用。
                if writes is None:
                    writes = list(scope)
                    scope = writes[0][0] if writes else Scope()
                self._security.authorize(access, scope, StorageAction.UPDATE, self._resource)
                for bucket, _, previous, _ in writes:
                    action = StorageAction.ADD if previous is None else StorageAction.UPDATE
                    self._security.authorize(access, bucket, action, self._resource)
                return member(writes)

            return compare_many

        def authorized(*args: Any, **kwargs: Any) -> Any:
            access = kwargs.pop("access", None)
            candidate = args[0] if args else kwargs.get("scope")
            scope = candidate if isinstance(candidate, Scope) else Scope()
            for action in _actions_for_store_method(name, args, kwargs):
                self._security.authorize(access, scope, action, self._resource)
            return member(*args, **kwargs)

        return authorized


class _AuthorizedBatchVectorStoreProxy(_AuthorizedStoreProxy):
    """为声明 ``StoreCapability.BATCH_SEARCH`` 的向量端口静态暴露 ``search_batch``。

    Python 3.12+ 的 ``isinstance(..., runtime_checkable Protocol)`` 依赖
    ``inspect.getattr_static``，不触发 ``__getattr__``；通过专用子类静态定义方法，
    同时确保 ``search_batch`` 仍受 ``StorageAction.SEARCH`` 鉴权保护。
    """

    def search_batch(self, scope: Any, queries: Any, *, access: Any = None) -> Any:
        auth_scope = scope if isinstance(scope, Scope) else Scope()
        self._security.authorize(access, auth_scope, StorageAction.SEARCH, self._resource)
        return resolve_search_batch(self._store)(scope, queries)


def _actions_for_store_method(
    name: str,
    args: tuple[Any, ...] = (),
    kwargs: dict[str, Any] | None = None,
) -> tuple[Any, ...]:
    if name == "upsert":
        return (StorageAction.ADD, StorageAction.UPDATE)
    return (_action_for_store_method(name, args, kwargs),)


def _action_for_store_method(
    name: str,
    args: tuple[Any, ...] = (),
    kwargs: dict[str, Any] | None = None,
) -> Any:
    if name == "consolidation_cursor":
        writes_cursor = (kwargs or {}).get("through") is not None
        return StorageAction.UPDATE if writes_cursor else StorageAction.GET
    if name in {
        "save_consolidation_members", "consolidation_guard", "save_summary_headers",
    }:
        return StorageAction.UPDATE
    if name == "insert":
        return StorageAction.ADD
    if name == "compare_and_swap":
        fields = kwargs or {}
        expected = args[2] if len(args) > 2 else fields.get("expected")
        value = args[3] if len(args) > 3 else fields.get("value")
        if expected is None:
            return StorageAction.GET if value is None else StorageAction.ADD
        return StorageAction.DELETE if value is None else StorageAction.UPDATE
    if name == "compare_exchange":
        replacement = args[3] if len(args) > 3 else (kwargs or {}).get("replacement")
        return StorageAction.DELETE if replacement is None else StorageAction.UPDATE
    if name in {"update", "change_experience", "sync_experience_document"}:
        return StorageAction.UPDATE
    if name == "delete":
        return StorageAction.DELETE
    if name in {"search", "search_batch", "recall", "seed_ids", "incident_edges", "locate"}:
        return StorageAction.SEARCH
    if name in {
        "get", "mget", "mget_for_recall", "exists", "remaining_ttl", "scan", "list", "stat",
        "profile_input_high_watermark", "profile_input_owner_scopes", "profile_input_page",
        "consolidation_vectors", "consolidation_members", "consolidation_cluster_revision",
        "summary_headers",
    }:
        return StorageAction.GET
    return StorageAction.ADMIN


# -- ENTITY 端口的授权适配（F07）------------------------------------------------ #
# execute_operations 的动作必须按 batch 内 op 类型派生——方法名不足以判定，故不复用
# 通用 _AuthorizedStoreProxy / _action_for_store_method，独立一套。F09 起 EntityStore
# 首参已改为完整 Scope（与其它 Store 对齐），授权不再需要「由 space_id 反推 Scope」。

_ENTITY_QUERY_METHODS = frozenset({"find_by_entity_text_hash", "find_by_linked_memory_id"})

_ENTITY_OP_ACTIONS = {
    EntityOpType.INSERT: StorageAction.ADD,
    EntityOpType.LINK: StorageAction.UPDATE,
    EntityOpType.UNLINK: StorageAction.UPDATE,
    EntityOpType.UNLINK_UPDATE: StorageAction.UPDATE,
    EntityOpType.DELETE_IF_EMPTY: StorageAction.DELETE,
    EntityOpType.DELETE: StorageAction.DELETE,
}


def _entity_scope(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """取首参真实 Scope（F09）；缺失时回退为空 Scope（仅防御性）。"""
    _ = kwargs
    if args and isinstance(args[0], Scope):
        return args[0]
    return Scope()


def _entity_actions(name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[Any, ...]:
    """entity 方法 → StorageAction；batch 方法按 op 类型派生动作集（去重、定序）。

    ``find_*`` 归 SEARCH 而非 GET：既有 GET 是「按 id 点查 / 枚举」，把反向索引的批量
    反查归进去，会让只授了「读自己记录」的身份意外获得全库反查能力。
    ``execute_operations`` 不归 ADMIN：写入是常规数据面动作，授 ADMIN 等于解锁全部
    Store 的所有未映射方法；也不用固定的 {ADD,UPDATE,DELETE} 并集——纯 INSERT 的 batch
    会被迫要求 DELETE 权限。空 batch 返回空元组（零次 authorize），因为它不执行任何动作。
    """
    if name in _ENTITY_QUERY_METHODS:
        return (StorageAction.SEARCH,)
    if name != "execute_operations":
        return (StorageAction.ADMIN,)  # ensure_index 及未来的 DDL 方法
    operations = args[1] if len(args) > 1 else kwargs.get("operations") or []
    actions = {_ENTITY_OP_ACTIONS.get(op.type, StorageAction.ADMIN) for op in operations}
    return tuple(sorted(actions, key=lambda action: action.value))


class _AuthorizedEntityStoreProxy:
    """ENTITY 端口的授权代理：保持逐条动作推导，Scope 直接取自首参（F09）。

    F09 D9 起 entity 方法首参是完整 ``Scope``，授权不再有损：``org`` / ``space`` /
    ``user`` / ``agent`` / ``session`` 都可用于判定。批量操作仍按 batch 内每条 op 的
    类型推导动作（``INSERT``→ADD、``LINK``/``UNLINK``/``UNLINK_UPDATE``→UPDATE、
    ``DELETE_IF_EMPTY``/``DELETE``→DELETE），任一动作被拒则整批不执行。
    """

    def __init__(self, store: Any, security: StorageSecurity, resource: str) -> None:
        self._store = store
        self._security = security
        self._resource = resource

    def __getattr__(self, name: str) -> Any:
        member = getattr(self._store, name)
        if not callable(member):
            return member

        def authorized(*args: Any, **kwargs: Any) -> Any:
            access = kwargs.pop("access", None)
            scope = _entity_scope(args, kwargs)
            for action in _entity_actions(name, args, kwargs):
                self._security.authorize(access, scope, action, self._resource)
            return member(*args, **kwargs)

        return authorized


def _proxy_for(capability: StorageCapability, store: Any, security: StorageSecurity,
               *, default_policy: bool) -> Any:
    """ENTITY 端口用专用代理；声明 BATCH_SEARCH 的 VECTOR 端口用静态批量代理；其余走通用代理。"""
    from jiuwen_memory.storage.capability import StoreCapability, capabilities_of

    if capability is StorageCapability.ENTITY:
        return _AuthorizedEntityStoreProxy(store, security, capability.value)
    if (
        capability is StorageCapability.VECTOR
        and StoreCapability.BATCH_SEARCH in capabilities_of(store)
    ):
        return _AuthorizedBatchVectorStoreProxy(
            store, security, capability.value, default_policy=default_policy
        )
    return _AuthorizedStoreProxy(store, security, capability.value, default_policy=default_policy)


def _as_ports(value: Any) -> dict[str, Any]:
    """把端口入参归一为 ``{name: store}`` 表。

    单实例是 ``{"default": store}`` 的语法糖（手工构造/测试的常见形态）；传 dict 则
    原样收下，``"default"`` 只是其中一个普通键——本类不再把默认端口与具名端口分成
    两个入参，端口表是唯一事实来源（``capabilities()`` 与 ``has_*()`` 同源推导）。

    值为 None 的条目在此丢弃：端口值非 None 是本类的不变量（``health()`` 直接
    ``store.security`` / ``store.health()``，授权代理也假定非 None）。增强层 builder
    （如 entity 的 ES 实现在 hosts 未配时）约定返 None 表示「未配即降级关闭」。
    """
    if value is None:
        return {}
    if isinstance(value, dict):
        return {name: port for name, port in value.items() if port is not None}
    return {"default": value}


class CompositeStoreManager(StoreManager):
    """默认管理面实现：组合九类 Store + 端口代理 + 健康聚合。

    数据面领域操作（add/recall/...）由 :meth:`domain_store` 返回的
    :class:`~storage.domain_store.DomainStore` 承担；本类只管端口暴露与授权代理。

    两条入口：:meth:`__init__` 收**已构造的 Store 实例**（手工接线与测试路径）；
    :meth:`from_config` 从装配配置内部构造全部 Store 与默认数据面（装配路径，
    ``_build`` 即其一行封装）。
    """

    def __init__(
        self,
        *,
        kv: KVStore | dict[str, KVStore] | None = None,
        vector: VectorStore | dict[str, VectorStore] | None = None,
        fulltext: FulltextStore | dict[str, FulltextStore] | None = None,
        graph: GraphStore | dict[str, GraphStore] | None = None,
        fusion: FusionStore | dict[str, FusionStore] | None = None,
        fs: FSStore | dict[str, FSStore] | None = None,
        entity: EntityStore | dict[str, EntityStore] | None = None,
        markdown: MarkdownStore | dict[str, MarkdownStore] | None = None,
        shadow_index: DocumentShadowIndex | dict[str, DocumentShadowIndex] | None = None,
        security: StorageSecurity | None = None,
    ) -> None:
        self._named_stores: dict[StorageCapability, dict[str, Any]] = {
            StorageCapability.KV: _as_ports(kv),
            StorageCapability.VECTOR: _as_ports(vector),
            StorageCapability.FULLTEXT: _as_ports(fulltext),
            StorageCapability.GRAPH: _as_ports(graph),
            StorageCapability.FUSION: _as_ports(fusion),
            StorageCapability.FS: _as_ports(fs),
            StorageCapability.ENTITY: _as_ports(entity),
            StorageCapability.MARKDOWN: _as_ports(markdown),
            StorageCapability.DOCUMENT_SHADOW: _as_ports(shadow_index),
        }
        # capability = 该类存储至少有一个端口可用（与 has_*() 同源，二者不会分叉）。
        self._capabilities = frozenset(
            capability for capability, ports in self._named_stores.items() if ports
        )
        self._security = security or AllowAllStorageSecurity()
        self._proxies = {
            capability: {
                name: _proxy_for(capability, store, self._security, default_policy=security is None)
                for name, store in ports.items()
            }
            for capability, ports in self._named_stores.items()
        }
        # 命名数据面实例表：装配路径由 from_config 构建并注入（default 自动构建
        # + domain_stores 配置段逐项构建）；未绑定名字的 domain_store(name) 报错
        # （手工构造场景需显式 bind_domain_store）。
        self._domain_stores: dict[str, DomainStore] = {}

    @property
    def security(self) -> StorageSecurity:
        return self._security

    def iter_named_ports(self) -> list[tuple[StorageCapability, str, Any]]:
        """按 ``(capability, port_name, store)`` 遍历已装配端口。

        装配期校验（支持矩阵、拓扑登记、能力绑定）用它代替直接读 ``_named_stores``：
        端口表是 manager 的内部表示，校验逻辑不应依赖它的形状（S09 #7）。返回的是
        端口对象本身（不是授权代理），调用方只用于自描述信息，不做数据操作。
        """
        return [
            (capability, name, store)
            for capability, ports in self._named_stores.items()
            for name, store in ports.items()
        ]

    @classmethod
    def from_config(cls, config: Any) -> CompositeStoreManager:
        """装配入口：内部构造全部 Store 与默认数据面，返回就绪的 manager。

        顺序是刚性的——数据面持有 manager 引用，故必须**先**把九类 Store 装齐、
        manager 自身构造完成，**最后**才构造 ``CompositeDomainStore`` 并注入：

        1. 九类 Store 全量聚合（:func:`_collect_ports`）→ 构造 manager；
        2. 预注册进具名缓存——召回路 builder 会经 ``StoreManagerProducer.resolve``
           回取本实例，不先注册就会递归新建第二套 manager（F06 双分支：具名构建用
           ``config.name``，匿名构建用含 ``id()`` 的合成名）；
        3. :func:`_build_domain_stores` 按 ``domain_stores`` 段逐套构造并绑定
           （``default`` 必建；每套自带检索 profile 与召回路）。

        本方法**不校验任何 capability 的必需性**：manager 的职责是如实报告装配出的
        能力，「哪类存储不可或缺」是消费方的约束（数据面缺 KV 真源时，其领域方法自会
        抛 ``UnsupportedStorageCapabilityError``）。这也让两条入口行为一致——
        :meth:`__init__` 同样允许构造不含 KV 的 manager（分层索引专用装配即如此）。
        """
        from jiuwen_memory.storage.encryption import protect_ports

        kv_ports = _collect_ports(KvProducer, config)
        fs_ports = _collect_ports(FsProducer, config)
        kv_ports, fs_ports = protect_ports(config, kv_ports, fs_ports)
        manager = cls(
            kv=kv_ports,
            vector=_collect_ports(VectorProducer, config),
            fulltext=_collect_ports(FulltextProducer, config),
            graph=_collect_ports(GraphProducer, config),
            fusion=_collect_ports(FusionProducer, config),
            fs=fs_ports,
            entity=_collect_ports(EntityStoreProducer, config),
            markdown=_collect_ports(MarkdownProducer, config),
            shadow_index=_collect_ports(ShadowIndexProducer, config),
        )
        if config.name:
            storage_ref = config.name
        else:
            storage_ref = f"__anon_store_manager_{id(manager)}__"
        StoreManagerProducer.put(storage_ref, manager)
        _validate_shard_support(config, manager)
        _register_shard_topology(manager)
        _bind_shard_locators(manager)
        _bind_shard_relocation(manager)
        _validate_connection_budget(config, manager)

        _build_domain_stores(config, manager, storage_ref)
        return manager

    def capabilities(self) -> frozenset[StorageCapability]:
        return self._capabilities

    def encryption_inventory(self) -> dict[StorageCapability, dict[str, object]]:
        return {capability: dict(self._proxies[capability]) for capability in self._capabilities}

    def domain_store(self, name: str = "default") -> DomainStore:
        try:
            return self._domain_stores[name]
        except KeyError as exc:
            raise UnsupportedStorageCapabilityError(
                f"domain_store is not available: {name!r}"
            ) from exc

    def domain_store_for_kv(self, name: str = "default") -> DomainStore:
        """Expose a codec-compatible reader through this manager's authorized KV port."""
        self.kv(name)
        return CompositeDomainStore(
            manager=self, kv_name=name,
            preferred_pipeline=RetrievalPipeline.RECALL_GET_RANK,
        )

    def has_domain_store(self, name: str = "default") -> bool:
        return name in self._domain_stores

    def bind_domain_store(self, domain_store: DomainStore, name: str = "default") -> None:
        """注入命名数据面实例（manager 工厂装配末尾调用；手工构造场景显式调用）。

        多套命名数据面共享同一物理 Store 集，差异仅在检索 profile；同名重复绑定
        覆盖（手工接线口，非热切换入口）。
        """
        self._domain_stores[name] = domain_store

    def kv(self, name: str = "default") -> KVStore:
        return cast(KVStore, self._port(StorageCapability.KV, name))

    def vector(self, name: str = "default") -> VectorStore:
        return cast(VectorStore, self._port(StorageCapability.VECTOR, name))

    def fulltext(self, name: str = "default") -> FulltextStore:
        return cast(FulltextStore, self._port(StorageCapability.FULLTEXT, name))

    def graph(self, name: str = "default") -> GraphStore:
        return cast(GraphStore, self._port(StorageCapability.GRAPH, name))

    def fusion(self, name: str = "default") -> FusionStore:
        return cast(FusionStore, self._port(StorageCapability.FUSION, name))

    def fs(self, name: str = "default") -> FSStore:
        return cast(FSStore, self._port(StorageCapability.FS, name))

    def entity(self, name: str = "default") -> EntityStore:
        return cast(EntityStore, self._port(StorageCapability.ENTITY, name))

    def markdown(self, name: str = "default") -> MarkdownStore:
        return cast(MarkdownStore, self._port(StorageCapability.MARKDOWN, name))

    def shadow_index(self, name: str = "default") -> DocumentShadowIndex:
        return cast(DocumentShadowIndex, self._port(StorageCapability.DOCUMENT_SHADOW, name))

    def has_kv(self, name: str = "default") -> bool:
        return self._has_port(StorageCapability.KV, name)

    def has_vector(self, name: str = "default") -> bool:
        return self._has_port(StorageCapability.VECTOR, name)

    def has_fulltext(self, name: str = "default") -> bool:
        return self._has_port(StorageCapability.FULLTEXT, name)

    def has_graph(self, name: str = "default") -> bool:
        return self._has_port(StorageCapability.GRAPH, name)

    def has_fusion(self, name: str = "default") -> bool:
        return self._has_port(StorageCapability.FUSION, name)

    def has_fs(self, name: str = "default") -> bool:
        return self._has_port(StorageCapability.FS, name)

    def has_entity(self, name: str = "default") -> bool:
        return self._has_port(StorageCapability.ENTITY, name)

    def has_markdown(self, name: str = "default") -> bool:
        return self._has_port(StorageCapability.MARKDOWN, name)

    def has_shadow_index(self, name: str = "default") -> bool:
        return self._has_port(StorageCapability.DOCUMENT_SHADOW, name)

    def health(self) -> None:
        self._security.health()
        checked: set[int] = set()
        for ports in self._named_stores.values():
            for store in ports.values():
                if id(store) in checked:
                    continue
                checked.add(id(store))
                store.security.health()
                store.health()

    def _port(self, capability: StorageCapability, name: str = "default") -> Any:
        try:
            return self._proxies[capability][name]
        except KeyError as exc:
            raise UnsupportedStorageCapabilityError(
                f"storage capability is not available: {capability.value}.{name}"
            ) from exc

    def _has_port(self, capability: StorageCapability, name: str) -> bool:
        return name in self._named_stores[capability]


def _collect_ports(producer: type[Factory], config: Any) -> dict[str, Any]:
    """全量聚合：该类 Store 命名空间下**所有**具名实例（含 ``default``）都成为端口。

    声明即端口——消费者经 ``manager.xxx(name)`` 直接可达，manager 侧不再列白名单，
    也不再用 params 引用键单独指定默认端口：``default`` 只是端口表里的一个普通键，
    即命名空间中名为 ``"default"`` 的实例。

    这消除了「manager params 漏写 ``<ns>_store`` 引用键 → 该能力静默消失」的陷阱：
    配置合并是实例级整体覆盖（``AssemblyContext.merged`` 按实例名 update 整个
    ``RawSpec``，无 params 深合并），部署一旦覆写 ``store_manager.default.params``
    就得全量抄写其全部键，漏一个即静默丢能力。改由命名空间推导后，声明了后端就有
    对应端口，与「是否启用某条链路」（``vector_enabled`` 等开关）解耦。

    **builder 返 None 的实例被丢弃**：增强层后端（如 entity_store 的 ES 实现在
    ``hosts`` 未配时）约定返 None 表示「未配即降级关闭」。端口表的值非 None 是
    :class:`CompositeStoreManager` 的不变量（``health()`` 直接 ``store.security`` /
    ``store.health()``，代理也假定非 None），故在这个**唯一的**「命名空间 → 端口」
    构造点上统一过滤，而不是把 None 判断散进 health/代理。对其他返回 Store 的实现无影响。

    注意：encrypted KV 的明文 raw 若以具名声明（``raw_kv_store: <name>``），也会随之
    暴露为端口；统一加密开启后该端口也受保护，关闭时 raw 推荐 inline 声明。
    """
    namespace = config.ctx.namespaces.get(producer.TOP_NAME, {})
    ports: dict[str, Any] = {}
    for name in namespace:
        store = producer.build_named(name, config.ctx)
        if store is None:
            logger.warning(
                "%s.%s 未装配（builder 返 None，通常是必填连接参数未配），该端口丢弃",
                producer.TOP_NAME,
                name,
            )
            continue
        ports[name] = store
    return ports


#: 标准三层索引的端口名（向量 / 全文各一套）。`_validate_shard_support` 只对这三个
#: 端口要求「全分片或全单资源」——它们构成同一条检索链路；`schema_entities` 等其它
#: 向量空间独立选型。这里按配置名划定范围，不涉及实现类型或 target（S09 #9）。
_SHARD_LAYER_PORTS = frozenset({"default", "layers_l0", "layers_l1"})


def _shard_routed_ports(manager: CompositeStoreManager) -> dict[str, ShardRoutedPort]:
    """按能力声明取出分片路由端口，标签为 ``{capability}:{port_name}``。

    ``SHARD_ROUTED`` 现在同时承诺实现 :class:`~storage.shard_port.ShardRoutedPort`，
    因此这里按能力筛完后直接按协议访问，不再逐个 ``getattr`` 探测方法（S09 #6 / #9）。
    """
    from jiuwen_memory.storage.capability import StoreCapability, capabilities_of

    return {
        f"{capability.value}:{name}": cast(ShardRoutedPort, port)
        for capability, name, port in manager.iter_named_ports()
        if StoreCapability.SHARD_ROUTED in capabilities_of(port)
    }


def _validate_shard_support(config: Any, manager: CompositeStoreManager) -> None:
    """分片部署的支持矩阵与资源一致性校验（F09 D12）。

    - Document Mode（``write_document=true``）与分片组合不支持；
    - 任何 FusionStore 消费者与分片组合不支持（FusionStore 当前不在召回链路）；
    - 校验依据能力声明与端口形态，不按具体 target / 模块路径判断。
    """
    from jiuwen_memory.config.document_flag import WRITE_DOCUMENT_KEY
    from jiuwen_memory.storage.capability import StoreCapability, capabilities_of

    ports_by_capability: dict[StorageCapability, dict[str, Any]] = {}
    for capability, name, port in manager.iter_named_ports():
        ports_by_capability.setdefault(capability, {})[name] = port
    sharded_ports = _shard_routed_ports(manager)
    if not sharded_ports:
        return
    kv_ports = ports_by_capability.get(StorageCapability.KV) or {}
    kv_capabilities = {name: capabilities_of(port) for name, port in kv_ports.items()}
    if not any(
        StoreCapability.SHARD_LOCATOR in caps for caps in kv_capabilities.values()
    ):
        raise ValidationError(
            "sharded deployment requires at least one kv port declaring SHARD_LOCATOR"
        )
    declared_shards = [(label, tuple(port.shards)) for label, port in sharded_ports.items()]
    distinct = {shards for _, shards in declared_shards}
    if len(distinct) > 1:
        detail = ", ".join(f"{label}={list(shards)}" for label, shards in declared_shards)
        raise ValidationError(f"sharded ports declare inconsistent shard sets: {detail}")
    for label, port in sharded_ports.items():
        locator_name = port.locator_name()
        if locator_name is None:
            continue
        if (
            locator_name not in kv_capabilities
            or StoreCapability.SHARD_LOCATOR not in kv_capabilities[locator_name]
        ):
            raise ValidationError(
                f"{label} locator {locator_name!r} must reference a kv port declaring "
                "SHARD_LOCATOR"
            )
    for capability in (StorageCapability.VECTOR, StorageCapability.FULLTEXT):
        ports = ports_by_capability.get(capability) or {}
        # 只约束同一条分层索引的三个端口；schema_entities 等其它向量空间独立选型，
        # 不参与三层一致性要求。这三个键是标准三层索引的**配置名**（向量/全文各一套），
        # 不是某个实现的类名或 target，故只能按名字划定范围。
        layers = {
            name: port for name, port in ports.items() if name in _SHARD_LAYER_PORTS
        }
        if not layers:
            continue
        flags = {
            name: StoreCapability.SHARD_ROUTED in capabilities_of(port)
            for name, port in layers.items()
        }
        if any(flags.values()) and not all(flags.values()):
            raise ValidationError(
                f"{capability.value}_store layers must all be shard_routed or all be "
                f"single-resource: {flags}"
            )
    if manager.has_fusion():
        raise ValidationError(
            "FusionStore consumers cannot be combined with logical sharding"
        )
    domain_configs = config.params.get("domain_stores") or {}
    if not isinstance(domain_configs, dict):
        raise ValidationError("domain_stores must be a mapping")
    if bool(config.get(WRITE_DOCUMENT_KEY, False)):
        raise ValidationError("document mode cannot be combined with logical sharding")
    for name, entry in domain_configs.items():
        if isinstance(entry, dict) and bool(entry.get(WRITE_DOCUMENT_KEY, False)):
            raise ValidationError(
                f"document mode cannot be combined with logical sharding (domain_stores.{name})"
            )


def _register_shard_topology(manager: CompositeStoreManager) -> None:
    """启动期自动登记分片物理标识（F09 D13，运维见 deploy/sharding/README.md）。

    每个端口用 ``{capability}:{port_name}`` 作登记键，避免向量 L2/L0/L1 三个端口
    互相覆盖。只登记能声明稳定物理身份的后端（PG / Redis / ES / SQLite / Milvus）；
    内存等进程内后端返回 ``None``，此时跳过自动登记并记 info——它们本来就没有跨重启
    稳定的资源身份。KV 只声明了一部分分片的标识时视为装配错误，不再静默跳过。
    """
    from jiuwen_memory.storage.capability import StoreCapability, capabilities_of

    sharded = list(_shard_routed_ports(manager).items())
    if not sharded:
        return
    owners = [
        (label, port)
        for label, port in sharded
        if StoreCapability.SHARD_PLACEMENT in capabilities_of(port)
    ]
    if not owners:
        raise ValidationError(
            "sharded deployment requires a shard_routed KV port declaring "
            "SHARD_PLACEMENT (placement ledger + topology registry)"
        )
    owner_label, owner = owners[0]
    owner = cast(ShardPlacementOwner, owner)
    owner_descriptors = owner.shard_descriptors(owner_label)
    if not owner_descriptors:
        logger.info(
            "skip automatic shard topology registration: KV backend has no stable "
            "resource identity (in-process storage)"
        )
        return
    expected = set(owner.shards)
    missing = sorted(expected - set(owner_descriptors))
    if missing:
        raise ValidationError(
            f"shard topology registration is incomplete: shards {missing} have no "
            "physical resource identity"
        )
    merged: dict[str, dict[str, str]] = {shard: {} for shard in expected}
    for label, port in sharded:
        for shard, mapping in port.shard_descriptors(label).items():
            merged.setdefault(shard, {}).update(mapping)
    owner.register_topology({shard: merged[shard] for shard in owner.shards})
    logger.info("registered shard topology for %d shard(s)", len(expected))


def _bind_shard_locators(manager: CompositeStoreManager) -> None:
    """把各 ``shard_routed`` 包装层的定位器绑定到已构建的具名 KV 端口。

    包装层的 ``locator`` 参数只是一个端口名（端口在 manager 构造前不存在），
    必须在**装配期**完成绑定：定位端口缺失、未声明 ``SHARD_LOCATOR`` 都在这里
    启动失败，而不是等第一次 ``locate`` 才暴露（S09 #3 / #4）。绑定的是
    ``manager.kv(name)`` 的授权代理，保持 ``locate`` 走既有 SEARCH 判定。

    解析器自己就是定位提供方（``locator_name() is None``）时跳过。
    """
    from jiuwen_memory.storage.capability import StoreCapability, capabilities_of

    kv_ports = {
        name: port
        for capability, name, port in manager.iter_named_ports()
        if capability is StorageCapability.KV
    }
    for capability, name, port in manager.iter_named_ports():
        if StoreCapability.SHARD_ROUTED not in capabilities_of(port):
            continue
        shard_port = cast(ShardRoutedPort, port)
        locator_name = shard_port.locator_name()
        if locator_name is None:
            continue
        target = kv_ports.get(locator_name)
        if target is None or StoreCapability.SHARD_LOCATOR not in capabilities_of(target):
            raise ValidationError(
                f"{capability.value}:{name} locator {locator_name!r} must reference "
                "an assembled kv port declaring SHARD_LOCATOR"
            )
        if not isinstance(shard_port, ShardLocatorConsumer):
            raise ValidationError(
                f"{capability.value}:{name} declares a locator but does not implement "
                "the shard locator consumer protocol"
            )
        shard_port.bind_shard_locator(manager.kv(locator_name))


def _bind_shard_relocation(manager: CompositeStoreManager) -> None:
    """按显式 locator 依赖把派生端口绑定给各自的分片 KV，并校验搬迁能力（F09 D16）。

    每个 ``shard_routed`` 派生端口经 ``locator_name()`` 指名它跟随的 KV 端口，搬迁只能
    移动 / 清理跟随同一个 KV 的派生记录：两个独立 KV 即使分片名与 Scope / id 相同，
    一方的搬迁也不能动另一方的索引。同一 KV 对象以多个具名别名出现、或同一派生端口
    以多个名字出现时按对象身份去重。开关打开的 KV 所跟随的派生端口必须声明
    ``SHARD_RELOCATABLE``，否则启动失败。
    """
    from jiuwen_memory.storage.capability import StoreCapability, capabilities_of

    kv_by_name: dict[str, Any] = {}
    owners: dict[int, ShardPlacementOwner] = {}
    for capability, name, port in manager.iter_named_ports():
        if capability is not StorageCapability.KV:
            continue
        kv_by_name[name] = port
        if StoreCapability.SHARD_PLACEMENT in capabilities_of(port):
            owners.setdefault(id(port), cast(ShardPlacementOwner, port))
    followers: dict[int, dict[int, tuple[str, Any]]] = {key: {} for key in owners}
    for capability, name, port in manager.iter_named_ports():
        if capability not in (
            StorageCapability.VECTOR,
            StorageCapability.FULLTEXT,
            StorageCapability.ENTITY,
            StorageCapability.GRAPH,
        ):
            continue
        if StoreCapability.SHARD_ROUTED not in capabilities_of(port):
            continue
        locator_name = cast(ShardRoutedPort, port).locator_name()
        owner = kv_by_name.get(locator_name) if locator_name is not None else None
        if owner is None or id(owner) not in followers:
            continue  # 定位端口的存在与能力已由 _bind_shard_locators 校验
        followers[id(owner)].setdefault(id(port), (f"{capability.value}:{name}", port))
    for key, owner in owners.items():
        bound = followers[key]
        if not owner.relocation_enabled():
            owner.bind_relocatable_ports(())
            continue
        missing = sorted(
            label
            for label, port in bound.values()
            if StoreCapability.SHARD_RELOCATABLE not in capabilities_of(port)
        )
        if missing:
            raise ValidationError(
                "relocate_on_update requires every shard_routed derived port that follows "
                "this KV to declare SHARD_RELOCATABLE (with UNIT_RECORD_LOOKUP inner); "
                f"missing: {missing}"
            )
        owner.bind_relocatable_ports(tuple(port for _, port in bound.values()))


def _validate_connection_budget(config: Any, manager: CompositeStoreManager) -> None:
    """装配期汇总全部分支的连接上限，并对部署预算做校验（F09 D13 / 性能基线）。

    每个物理 Store 实例各持一个连接池（``PgStoreBase`` 实例级池），分片数直接
    放大总连接数：N 张分片表就是 N 个池。只调小单表池上限不够——部署还需要一个
    「总量」上限，超出在这里拒绝启动，而不是等运行期打满数据库连接。

    - 总预算键：``globals.storage_connection_budget``（正整数）。未配置时只汇总并记
      日志（不改变既有部署行为）；
    - 从端口表出发按对象身份去重，并沿 ``connection_dependencies()`` 递归：分片表 /
      归属存储多是包装层内联构建的实例，端口表看不到，必须跟着依赖走；
    - 只累加能自报上限的后端（PG 返回 ``pool_max_size``）。不暴露上限的后端
      （ES / Milvus / Redis 客户端池）不参与累加——按 0 估算会给出虚假的安全感。
    """
    seen: set[int] = set()
    pending = [port for _, _, port in manager.iter_named_ports()]
    total = 0
    breakdown: list[str] = []
    while pending:
        store = pending.pop()
        if id(store) in seen:
            continue
        seen.add(id(store))
        pending.extend(store.connection_dependencies())
        value = store.connection_budget()
        if value is None:
            continue
        total += int(value)
        breakdown.append(f"{store.resource_descriptor() or type(store).__name__}={value}")
    configured = config.get("storage_connection_budget", None)
    if configured is not None:
        invalid_type = isinstance(configured, bool) or not isinstance(configured, int)
        if invalid_type or configured <= 0:
            # 配置错误必须报出来，即使当前拓扑没有可汇总的池（否则配错永远不生效）。
            raise ValidationError(
                "globals.storage_connection_budget must be a positive integer, "
                f"got {configured!r}"
            )
    if not breakdown:
        return
    if configured is None:
        logger.info(
            "storage connection budget: total=%d (%s)", total, ", ".join(breakdown)
        )
        return
    if total > configured:
        raise ValidationError(
            f"storage connection budget exceeded: {total} > {configured} "
            f"({', '.join(breakdown)}). Reduce per-store pool sizes or raise "
            "globals.storage_connection_budget"
        )


def _build_domain_stores(config: Any, manager: CompositeStoreManager, storage_ref: str) -> None:
    """装配全部命名数据面（含 ``default``），逐个绑定进 manager。

    数据面的全部装配参数都住在 ``store_manager.<inst>.params.domain_stores.<name>``：
    检索首选路径、真源 KV 端口名、``domain_store_target`` 与七个 ``*_recaller`` 选择键。
    manager 段自身不承载数据面配置——九类 Store 端口由 :func:`_collect_ports` 扫命名
    空间得来，与 params 无关。

    **继承规则只有一条，对所有键统一生效**：``default`` entry 是 base，命名 entry
    overlay 在其上；再经 ``ComponentConfig.get`` 回退 ``globals``（``vector_enabled``
    等跨切面开关走这条）。base 不是便利而是必需——``Factory.dep`` 读 ``config.params``
    直读不回退 globals，命名 entry 漏掉 ``*_recaller`` 键会让 ``dep`` 匿名新建一套
    不共享的 recaller。

    ``domain_stores`` 整段缺省时 base 为空，仍建出全默认的 ``default`` 数据面。
    ``composite``（默认 target）走 :meth:`CompositeDomainStore.for_manager` 直接构造
    ——manager 手里已有自身引用，无须再经 Producer 绕一圈按名回取；其余 target 仍走
    ``DomainStoreProducer``（可换实现能力保留），靠上游已完成的具名预注册让 builder
    内的 ``dep`` 命中缓存。
    """
    entries = config.params.get("domain_stores") or {}
    if not isinstance(entries, dict):
        raise ValidationError(
            "store_manager params.domain_stores 必须是 {<name>: {<数据面参数>...}} 的映射，"
            f"got {type(entries).__name__}"
        )
    for ds_name, entry in entries.items():
        if not isinstance(entry, dict):
            raise ValidationError(
                f"store_manager params.domain_stores.{ds_name} 必须是映射，"
                f"got {type(entry).__name__}"
            )
    base = entries.get("default") or {}
    for ds_name in ("default", *(name for name in entries if name != "default")):
        params = base if ds_name == "default" else {**base, **entries[ds_name]}
        target = params.get("domain_store_target", "composite")
        if target == "composite":
            # ds_config.name 取 manager 的实例名：_assemble_recallers 的具名/匿名双
            # 分支据此判断能否走 recaller 命名空间的具名引用，不能改成数据面名。
            ds_config = ComponentConfig(
                params=params, ctx=config.ctx, target=config.target, name=config.name
            )
            domain_store: Any = CompositeDomainStore.for_manager(manager, ds_config)
        else:
            domain_store = DomainStoreProducer.build(
                target, {**params, "store_manager": storage_ref}, config.ctx
            )
        manager.bind_domain_store(domain_store, ds_name)


@StoreManagerProducer.register("composite")
def _build(config):
    """YAML 装配入口：一行封装 :meth:`CompositeStoreManager.from_config`。"""
    return CompositeStoreManager.from_config(config)
