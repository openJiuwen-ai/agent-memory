# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""存储数据面契约：MemoryUnit 领域 CRUD 与检索适配。

F07 把原统一 ``Storage`` ABC 拆为管理面 :class:`~storage.store_manager.StoreManager`
（分处不同文件）与数据面 :class:`DomainStore` 两个独立 ABC。上层调用领域接口
（add/get/list/recall/...）的组件依赖本接口；端口管理（kv/vector/...）由 StoreManager
承担，通过 ``manager.domain_store()`` 取本实例。

``DomainStore`` 实现经 :class:`DomainStoreProducer` 注册装配（``domain_store`` 命名
空间，默认拓扑不声明该段——domain_store 由 manager 工厂内部构建，是装配下游步骤，
不是平级入口；详见 ``docs/features/storage/F07-storage-manager-domain-store-split.md``）。

``bind_recallers`` 不下沉到本 ABC：仅 :class:`~storage.domain_store_impl.CompositeDomainStore`
实现（手工/测试接线口）；``RoutingDomainStore`` 不实现（active 切换语义要求各预装
实例装配期各自绑定）。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from jiuwen_memory.common.errors import UnsupportedStorageCapabilityError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.type_def import (
    CandidateFuser,
    FilterExpr,
    MemoryUnit,
    ParsedQuery,
    RankedStorageResult,
    RecallChannel,
    RecallResult,
    RetrievalPipeline,
    Scope,
    ScoredMemoryUnit,
    ScoredUnit,
)

from .security import StorageAccessContext, StorageSecurity
from .types import (
    ConsolidationMember,
    IndexRemoveMode,
    IndexWriteMode,
    MemoryListResult,
    ShardedGetResult,
)


class DomainStoreProducer(Factory):
    """DomainStore 的注册式工厂（``domain_store`` 命名空间）。

    装配链路：``StoreManagerProducer._build("composite")`` 先构建 manager 并预注册，
    再经本工厂 ``build`` 构建 domain_store 并 ``bind_domain_store``——manager 是唯一
    装配入口，本工厂不是平级 YAML 入口（默认拓扑不声明 ``domain_store:`` 段）。builder
    内经 ``StoreManagerProducer.dep(config)`` 回取 manager（字符串引用命中预注册缓存）。

    命名数据面（F07）：``store_manager.<inst>.params.domain_stores`` 段声明的每套
    命名数据面也经本工厂构建（同样回取 manager 引用），差异键（``preferred_retrieval_pipeline``
    / recaller 选择键、真源 ``kv_store``）随 params 透传；``default`` 段提供默认值，
    其他具名数据面可按项覆盖。

    ``store_manager`` 参数必填、无 default：独立构建 domain_store 会触发 manager
    匿名重建的无限递归，且违背「所有存储类从 StoreManager 获取」原则——缺引用时
    fail-fast。
    """

    TOP_NAME = "domain_store"


class DomainStore(ABC):
    """存储数据面契约：MemoryUnit 领域 CRUD 与检索适配入口。

    实现内部需要 KV 真源时应通过注入的 manager 引用获取，不另持 KV 连接
    （遵循「所有存储类从 StoreManager 获取」原则）。
    """

    @property
    def profile_unavailable_reason(self) -> str:
        """Empty when this domain supports authorized profile documents and incremental inputs."""
        return "Domain store does not support profile documents"

    def profile_snapshot(
        self, scope: Scope, *, document: str | None = None,
        access: StorageAccessContext | None = None,
    ) -> str | None:
        """Return the complete snapshot used for revision and source validation."""
        raise UnsupportedStorageCapabilityError(self.profile_unavailable_reason)

    def personal_summary_sources(
        self, scope: Scope, *, access: StorageAccessContext | None = None,
    ) -> list[str]:
        return []

    def publish_profile(
        self, scope: Scope, text: str, previous_text: str | None, *,
        document: str | None = None, access: StorageAccessContext | None = None,
        verify_inputs: Callable[[], list[MemoryUnit] | None] | None = None,
    ) -> bool:
        raise UnsupportedStorageCapabilityError(self.profile_unavailable_reason)

    def profile_input_window(
        self, scope: Scope, start: int, *, access: StorageAccessContext | None = None,
    ) -> tuple[int, list[Scope]]:
        raise UnsupportedStorageCapabilityError(self.profile_unavailable_reason)

    def profile_inputs(
        self, scope: Scope, buckets: list[Scope], start: int, upper: int, *,
        access: StorageAccessContext | None = None,
    ) -> list[MemoryUnit]:
        raise UnsupportedStorageCapabilityError(self.profile_unavailable_reason)

    @property
    def supports_document_consolidation(self) -> bool:
        return False

    def configure_kv_consolidation(
        self, embed: Callable[[list[str]], list[list[float]]],
        refresh: Callable[[list[MemoryUnit]], None], *, embedder_name: str = "default",
    ) -> bool:
        return False

    def consolidation_vectors(
        self, scope: Scope, texts: list[str], *, access: StorageAccessContext | None = None,
    ) -> list[list[float]]:
        raise UnsupportedStorageCapabilityError("consolidation embeddings unavailable")

    def consolidation_members(
        self, scope: Scope, buckets: list[Scope], key: str, *,
        partitions: list[str] | None = None,
        access: StorageAccessContext | None = None,
    ) -> list[ConsolidationMember]:
        """Read member vectors in the requested consolidation partitions."""
        raise UnsupportedStorageCapabilityError("consolidation clusters unavailable")

    def consolidation_guard(
        self, scope: Scope, key: str, *, access: StorageAccessContext | None = None,
    ) -> AbstractContextManager:
        raise UnsupportedStorageCapabilityError("consolidation writer unavailable")

    def consolidation_cluster_revision(
        self, scope: Scope, key: str, *, access: StorageAccessContext | None = None,
    ) -> int:
        raise UnsupportedStorageCapabilityError("consolidation clusters unavailable")

    def save_consolidation_members(
        self, scope: Scope, key: str, members: list[ConsolidationMember], *, revision: int,
        access: StorageAccessContext | None = None,
    ) -> None:
        raise UnsupportedStorageCapabilityError("consolidation clusters unavailable")

    def consolidation_page(
        self, scope: Scope, buckets: list[Scope], key: str, limit: int, *,
        document: str | None = None, matches: Callable[[MemoryUnit], bool] | None = None,
        access: StorageAccessContext | None = None,
    ) -> tuple[int, list[MemoryUnit]]:
        raise UnsupportedStorageCapabilityError(self.profile_unavailable_reason)

    def advance_consolidation(
        self, scope: Scope, buckets: list[Scope], key: str, through: int, *,
        access: StorageAccessContext | None = None,
    ) -> None:
        raise UnsupportedStorageCapabilityError(self.profile_unavailable_reason)

    def commit_consolidation(
        self, before: tuple[MemoryUnit, MemoryUnit], after: tuple[MemoryUnit, MemoryUnit], *,
        access: StorageAccessContext | None = None,
        on_commit: Callable[[], None] | None = None,
    ) -> bool | None:
        """Call on_commit once truth is durable, before any fallible index refresh."""
        raise UnsupportedStorageCapabilityError(self.profile_unavailable_reason)

    @property
    def supports_exact_metadata_lookup(self) -> bool:
        """Whether list metadata equality reads committed truth without index lag."""
        return False


    @property
    @abstractmethod
    def security(self) -> StorageSecurity:
        ...

    @abstractmethod
    def preferred_retrieval_pipeline(self) -> RetrievalPipeline:
        ...

    @abstractmethod
    def scopes(self, **kwargs: Any) -> list[Scope]:
        """返回当前存储内已有记忆数据的作用域。"""
        ...

    @abstractmethod
    def add(
        self,
        scope: Scope,
        units: list[MemoryUnit],
        *,
        mode: IndexWriteMode = IndexWriteMode.ALL,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> None:
        """写入一批记忆。

        覆盖范围是**实现相关**的：该实现按其能力落地——``CompositeDomainStore`` 无投影
        能力，只落记忆本体；一体化后端可一次建立正排、倒排、向量、图。

        ``mode=RETRIEVAL_ONLY`` 表示记忆本体已存在、只需补建检索索引；不具备检索索引
        能力的实现此时为空操作。
        """
        ...

    @abstractmethod
    def update(
        self,
        scope: Scope,
        units: list[MemoryUnit],
        *,
        mode: IndexWriteMode = IndexWriteMode.ALL,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> None:
        """更新一批记忆。覆盖范围同 :meth:`add`。

        ``mode=FORWARD_ONLY`` 表示只回写记忆本体、检索索引不动。无法拆分两者的实现应
        至少保证本体被写到——多刷新一次检索索引无害，漏写本体则丢数据。
        """
        ...

    @abstractmethod
    def delete(
        self,
        scope: Scope,
        unit_ids: list[str],
        *,
        mode: IndexRemoveMode = IndexRemoveMode.HARD,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> None:
        """删除一批记忆。覆盖范围同 :meth:`add`。

        ``mode=SOFT`` 为软删除：只移出检索索引（search/recall 不再召回），记忆本体
        保留，`get`/`list` 仍可读——用于归档/遗忘等非破坏式治理；不具备检索索引能力
        的实现此时为空操作。``mode=HARD`` 为硬删除：检索索引与记忆本体一并物理删除。
        """
        ...

    @abstractmethod
    def get(
        self,
        scope: Scope,
        unit_ids: list[str],
        *,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> list[MemoryUnit]:
        ...

    def get_for_recall(
        self,
        scope: Scope,
        unit_ids: list[str],
        *,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> list[MemoryUnit]:
        """检索物化同口径批量回读：默认委托 ``get``，文档存储覆写为召回同口径。"""
        return self.get(scope, unit_ids, access=access, **kwargs)

    def requested_shards(self, extensions: dict[str, Any] | None) -> frozenset[str] | None:
        """解析 ``extensions["shards"]``；未指定返回 ``None``。

        存储层拥有这个 key 的语义：检索层只透传扩展参数，不解析存储内部字段。
        默认实现只做形状判定（``[]`` / ``None`` / 非法类型报 ``ValidationError``）；
        启用分片的实现额外校验分片名是否已配置。
        """
        from jiuwen_memory.storage.shard_search import parse_shards

        selected = parse_shards(extensions)
        return frozenset(selected) if selected is not None else None

    def get_in_shards(
        self,
        scope: Scope,
        unit_ids: list[str],
        shards: frozenset[str],
        *,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> ShardedGetResult:
        """按 id 点读并区分「找到 / 缺失 / 不在选中分片」（F09 D3）。

        未启用分片的实现返回「不支持」错误；调用方（层级展开器）在请求带
        ``shards`` 时改调本方法，缺失与排除分别记 ``missing_child`` /
        ``shard_excluded``。本方法不因单个 id 缺失抛 ``NotFoundError``。
        """
        raise UnsupportedStorageCapabilityError(
            f"{type(self).__name__} does not support shard-scoped reads"
        )

    @abstractmethod
    def list(
        self,
        scope: Scope,
        *,
        offset: int = 0,
        limit: int = 100,
        memory_types: list[str] | None = None,
        filters: FilterExpr | None = None,
        extensions: dict[str, str] | None = None,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> MemoryListResult:
        ...

    @abstractmethod
    def recall(
        self,
        scope: Scope,
        query: ParsedQuery,
        *,
        channels: list[RecallChannel] | None,
        recall_limit: int,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> RecallResult[ScoredUnit]:
        ...

    @abstractmethod
    def recall_and_get(
        self,
        scope: Scope,
        query: ParsedQuery,
        *,
        channels: list[RecallChannel] | None,
        recall_limit: int,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> RecallResult[ScoredMemoryUnit]:
        ...

    @abstractmethod
    def retrieve(
        self,
        scope: Scope,
        query: ParsedQuery,
        fuser: CandidateFuser,
        *,
        channels: list[RecallChannel] | None,
        recall_limit: int,
        rank_limit: int,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> RankedStorageResult:
        ...

    @abstractmethod
    def read_md_file(
        self,
        scope: Scope,
        md_basename: str,
        *,
        project: str = "",
        line_range: tuple[int, int] | None = None,
        body_contains: str | None = None,
        access: StorageAccessContext | None = None,
        team: str = "",
        collective_path: str = "",
    ) -> list[MemoryUnit]:
        """按 md 文件 basename + project + 行范围读 md 原文，返回命中的 MemoryUnit 列表（F08）。

        内部 ``body_contains`` 仅匹配单个完整块的正文，不与 ``line_range`` 同用；
        ``collective_path`` 是上层授权后的精确文档路径，不由公开读取参数直接透传。

        文档模式专用接口：经 ``MarkdownStore.read_content`` 读 md 切片 → 按块算
        ``content_hash`` → ``shadow_index.find_unit_ids_by_content_hash`` 反查 →
        ``get_units`` 取完整 MemoryUnit。非文档模式（``should_write_document()=False``）
        抛 ``ValidationError``（无 md 文件）。``project`` 显式参数（Context 不下沉存储层，
        由 Engine 层 ``_project_from_context`` 从 ``context.extensions`` 拆出）。
        """

    @abstractmethod
    def edit_md_file(
        self,
        scope: Scope,
        md_basename: str,
        old_text: str,
        new_text: str,
        *,
        project: str = "",
        access: StorageAccessContext | None = None,
        team: str = "",
    ) -> list[MemoryUnit]:
        """按 md 文件 basename + old_text 做唯一替换，返回受影响的新 MemoryUnit 列表（F08）。

        文档模式专用接口：写窗保护下经 ``MarkdownStore.edit_content`` 原子替换 md →
        ``_supersede_shadow_for_md`` 同步 shadow（继承式 SUPERSEDE：旧版标记 SUPERSEDED +
        新版 deepcopy 旧 unit 继承元数据 + D4.1 跨块对齐/退化兜底）→ 用新 content_hash 反查
        新 unit_id 返回。非文档模式抛 ``ValidationError``。
        """

    @abstractmethod
    def delete_md_file(
        self,
        scope: Scope,
        md_basename: str,
        old_text: str = "",
        item_id: str = "",
        *,
        project: str = "",
        access: StorageAccessContext | None = None,
        team: str = "",
        collective_path: str = "",
        profile_scopes: list[Scope] | None = None,
    ) -> list[str]:
        """按 md 文件 basename 删除一个记忆块，返回被删除的 active unit_id（F08）。

        文档模式专用接口：写窗保护下按 ``old_text``（须唯一命中一块）或 ``item_id``
        定位块 → ``MarkdownStore.remove_content`` 删 md 块（标题随块删除）→ 删除 shadow
        中承载该块正文行的 active unit，shadow 失败时回写旧全文补偿。删除不保留继任
        版本。``profile_scopes`` 是经 API 层授权的共享画像 scope 集合（仅 ``USER.md``）。
        非文档模式抛 ``ValidationError``。
        """

    def edit_shared_profile(
        self,
        scope: Scope,
        old_text: str,
        new_text: str,
        *,
        profile_scopes: list[Scope],
        access: StorageAccessContext | None = None,
    ) -> list[MemoryUnit]:
        """Optionally edit USER.md across explicitly authorized agent scopes.

        Implementations must validate the shared user boundary and update all
        old copies atomically. Ordinary edit_md_file plugins remain compatible.
        """
        raise UnsupportedStorageCapabilityError("Shared profile editing is not supported")

    @abstractmethod
    def health(self) -> None:
        ...
