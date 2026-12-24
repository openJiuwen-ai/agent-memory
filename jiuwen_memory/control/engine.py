# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MemoryEngine — 记忆引擎（接口层 §9 各语义的编排中枢）。

记忆接口层 ``jiuwen_memory/api`` 是本引擎的薄封装：只做参数装配后逐方法委托到
这里，跨层编排全部在引擎内完成。**引擎数据操作为异步协程**（能力查询、无 I/O 参数校验除外；数据面与
管理面均触及 IO——存储、向量库、LLM/embedding），事件循环形态（HTTP/
MCP）可直接 await 非阻塞调用，CLI/脚本等同步形态由接口层 ``jiuwen_memory/api``
自行桥接（如 ``asyncio.run``）：
- write：权限校验 → Ingestor 准入与规约（RawPayload → MemoryUnit，不提交本体）
  → 构建层落盘 + hot 轻量索引 → Scheduler 提交 background 重演进，
  返回插入的记忆单元；
- recall：scope/权限校验 → Retriever 完整检索链路；
- list：按 scope 枚举已建索引的 `/memory/` 真源记忆，支持分页与记忆类型过滤；
- get / update / delete：存储层点读 + 非破坏式修正/遗忘（记血缘）；
- evolve：委托 Scheduler 双通道调度；admin_*：委托 PolicyManager。

Ingestor / 构建层算子 / Retriever / 其余控制算子 / Store 由装配注入。
"""

from __future__ import annotations

from abc import abstractmethod
from datetime import datetime

from jiuwen_memory.common.errors import (
    AgentMemoryError,
    NotFoundError,
    UnsupportedCapabilityError,
    ValidationError,
)
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.normalizer.base import LocalMediaPreflight
from jiuwen_memory.common.type_def import (
    CandidateSource,
    Context,
    FilterExpr,
    MemoryUnit,
    MetadataValueType,
    Modality,
    Scope,
)
from jiuwen_memory.construction import EvolveMode
from jiuwen_memory.construction.index_builder import IndexBuilder
from jiuwen_memory.construction.source_update import SourceUpdatePlan
from jiuwen_memory.control.ingest_job import DialogueForgetSelector
from jiuwen_memory.control.policy import PolicyManager
from jiuwen_memory.control.types import (
    BackgroundJobAdmission,
    BackgroundJobStartResult,
    BatchWriteOutcome,
    MemoryConsolidationOperation,
)
from jiuwen_memory.retrieval import RetrievalQuery, RetrievalResult
from jiuwen_memory.storage.domain_store import DomainStore
from jiuwen_memory.storage.kv import KVStore
from jiuwen_memory.storage.types import IndexWriteMode

from .base import ControlOperator
from .pipeline import MemoryPipeline
from .types import (
    BatchWriteItem,
    BatchWriteResult,
    Channel,
    DeleteSelector,
    EvolveTaskOptions,
    MemoryListResult,
    MemoryPatch,
    PermissionContext,
    SweepResult,
    UpdateSelector,
)


class EngineProducer(Factory):
    """MemoryEngine 的注册式工厂（与契约同处接口层，消费方只依赖接口即可取实例）。

    ``name`` 即实现名。各实现在 ``engine_impl`` 下以 ``@EngineProducer.register("<名>")`` 自注册——
    注册发生在 import 实现模块时，由 :func:`control.bootstrap.register_controllers` 统一触发。
    """

    TOP_NAME = "engine"


class MemoryEngine(ControlOperator):
    """编排接口层各语义；本身不实现具体能力，驱动各层算子完成。"""

    def audio_write_binding(self):

        service = self.audio_ingest
        pipeline = self.pipeline
        binding = pipeline.explicit_write_binding({"pipeline": "audio"}) if pipeline else None
        invalid_request = (
            service is None or binding is None or binding.name != "audio"
            or Modality.AUDIO not in binding.evolver.structured_modalities()
            or binding.evolver.audio_ingest_index() is not binding.index_builder
            or Modality.AUDIO not in self._ingestor.structured_modalities()
        )
        if invalid_request:
            raise UnsupportedCapabilityError("write_pipeline", "audio", type(self).__name__)
        if binding.index_builder.audio_projection() is not service.projection:
            raise ValidationError("audio ingest and index must share the same projection instance")
        return binding

    @property
    def audio_ingest(self):
        """Optional original-audio preparation service, configured by the engine."""
        return None

    supports_default_memory_consolidation = False

    def supports_atomic_forget(self) -> bool:
        """能否按完整快照原子提交一批对话遗忘目标。"""
        return False

    async def forget_if_unchanged(self, selector: DialogueForgetSelector) -> list[str]:
        raise UnsupportedCapabilityError("dialogue_forget", "atomic_batch", type(self).__name__)

    def refresh_consolidated_units(self, units: list[MemoryUnit]) -> None:
        """Refresh retrieval projections after an atomic default-store consolidation."""
        for unit in units:
            self._index_for_unit(unit).update([unit], mode=IndexWriteMode.RETRIEVAL_ONLY)

    def _index_for_unit(self, unit: MemoryUnit) -> IndexBuilder:
        raise UnsupportedCapabilityError("memory_consolidation", "index", type(self).__name__)

    @property
    def document_store(self) -> DomainStore | None:
        return None

    def configure_retention(self, guard) -> None:
        raise UnsupportedCapabilityError(
            "retention", "configure_retention", type(self).__name__,
            "engine does not expose retention coordination",
        )

    @property
    def supports_exact_metadata_lookup(self) -> bool:
        """Whether list metadata equality reads committed truth without index lag."""
        return False


    @property
    @abstractmethod
    def kv(self) -> KVStore:
        """真源 KV 端口（装配注入 Engine 的同一实例）。

        供 API 层 dreaming 编排读注册表（注册表与真源同 KV 才有恢复语义）；
        只读用途，不作为写入通道。
        """

    @property
    @abstractmethod
    def pipeline(self) -> MemoryPipeline | None:
        """流水线路由（装配注入；未启用流水线的部署为 ``None``）。

        供 API 层校验空间绑定 profile 的可达性（mem2.0 §2.3）：``search`` 的
        目标空间按空间策略绑定 profile，绑定的取值没有对应 profile 时返回
        参数错误，而不是静默回落默认 profile。只读用途。
        """

    def video_ingest_preflight(self) -> LocalMediaPreflight | None:
        """Return local-file admission for the explicit video write route, when available."""
        return None

    @property
    def image_projection(self):
        """Optional trusted whole-image read/recall port."""
        return None

    def candidate_scopes(self) -> list[Scope]:
        """返回演进候选数据面中已有记忆的作用域。"""
        return self.kv.scopes()

    def candidate_scopes_for_mode(self, mode: EvolveMode) -> list[Scope]:
        """返回该 mode 候选真源的作用域；旧实现默认沿用原枚举端口。"""
        return self.candidate_scopes()

    def validate_evolve_mode(
        self, mode: EvolveMode, candidate: CandidateSource | dict | None = None,
    ) -> None:
        """预检模式配置，执行入口继续校验旧插件支持的模式。"""

    @abstractmethod
    async def write(
        self,
        content: str,
        scope: Scope,
        source: Modality = Modality.TEXT,
        *,
        assets: list[str] | None = None,
        tags: list[str] | None = None,
        system_metadata: dict[str, MetadataValueType] | None = None,
        user_metadata: dict[str, MetadataValueType] | None = None,
        occurred_at: datetime | None = None,
        event_time: datetime | None = None,
        source_ref: str = "",
    ) -> list[MemoryUnit]:
        """异步（协程）写入：hot path 完成（真源落盘 + 轻量索引）后返回
        本次插入的全部记忆单元（规约/切分可产生多条）；重的抽取/升华
        提交 background 通道异步执行，不在本调用内等待。接口层的同步
        write 由其自行桥接本协程。
        """

    def retrieval_pipeline_names(self) -> tuple[str, ...]:
        """可选检索 pipeline 公开名；旧插件默认不声明选择能力。"""
        return ()

    def validate_retrieval_pipeline(self, name: str | None) -> None:
        """纯校验，在 API 扇出前和直接 recall 入口共用；不触发检索。"""
        if name is None:
            return
        if not isinstance(name, str) or not name.strip():
            raise ValidationError("retrieval_pipeline must be a non-empty string or None")
        names = self.retrieval_pipeline_names()
        if name not in names:
            raise ValidationError(
                f"unknown retrieval_pipeline {name!r}; available: {', '.join(names)}"
            )

    def retrieval_pipeline_filter(self, name: str | None) -> FilterExpr | None:
        """具名流程的固定类型边界；API 在鉴权和扇出前读取。"""
        self.validate_retrieval_pipeline(name)
        return None

    def prepare_retrieval_query(self, query: RetrievalQuery) -> RetrievalQuery:
        """按配置收窄查询，保留调用方输入。"""
        self.validate_retrieval_pipeline(query.pipeline)
        return query

    async def get_for_recall(self, scope: Scope, unit_ids: list[str]) -> list[MemoryUnit]:
        """按召回同口径批量回读记忆单元（缺失静默跳过）；默认逐条委托 ``get``。"""
        units: list[MemoryUnit] = []
        for unit_id in dict.fromkeys(unit_ids):
            try:
                units.append(await self.get(unit_id, scope))
            except NotFoundError:
                continue
        return units

    @abstractmethod
    async def recall(self, scope: Scope, query: RetrievalQuery) -> RetrievalResult:
        """混合检索召回：scope/权限校验后委托 ``Retriever.retrieve(scope, query)``
        执行完整链路。scope 作为显式参数传入（不随 query 携带）。
        """

    @abstractmethod
    async def list(
        self,
        scope: Scope,
        *,
        offset: int = 0,
        limit: int = 100,
        memory_types: list[str] | None = None,
        extensions: dict[str, str] | None = None,
        filters: FilterExpr | None = None,
    ) -> MemoryListResult:
        """列出 ``scope`` 下已建索引的记忆单元。

        只返回真源中 ``/memory/`` 前缀的 MemoryUnit，不包含 ``/messages/`` 下的
        infer 原文缓存。``offset``/``limit`` 语义参考 mem1.0 的 list_memories；
        ``memory_types`` 为空或 ``None`` 时不过滤。
        """

    @abstractmethod
    async def batch_write(
        self,
        items: list[BatchWriteItem],
        *,
        continue_on_error: bool = True,
    ) -> BatchWriteResult:
        """按输入顺序执行已通过 API 前置校验的批量写入。"""

    def supports_grouped_write(self, items: list[BatchWriteItem]) -> bool:
        """是否能对本批执行分组编排（F10 决策 5）。

        只表示「能否分组」，不要求 IndexBuilder / Evolver 具备批量能力：构建器未声明
        ``grouped_build`` 时直写段内逐条 build，Evolver 未声明 ``grouped_extract`` 时
        infer 段内逐条抽取，组间并发不受影响。默认 ``False``：不假定仓库外的引擎实现
        具备分组能力（S09 不变量 1、6、14）。内置三个引擎按本次实际生效的组件覆盖本方法
        ——只有组件解析不出（带 pipeline 且拿不到 profile）时才返回 ``False``。
        """
        return False

    def grouped_write_blocker(self, items: list[BatchWriteItem]) -> str | None:
        """说明本批为什么不能走分组编排；能走时返回 ``None``（F10 决策 8）。

        返回值是降级事件名。组件级能力缺失（``extract_unsupported`` / ``build_unsupported``）
        只在对应段内降级并记录，不再把整批推到逐条；内置引擎只在本批组件解析不出时返回
        ``"engine_degraded"``。默认按 :meth:`supports_grouped_write` 推导，未覆盖本方法的
        实现只会报 ``"engine_degraded"``，不谎报具体组件。
        """
        return None if self.supports_grouped_write(items) else "engine_degraded"

    async def write_group(
        self,
        items: list[BatchWriteItem],
        *,
        merge_extract: bool,
    ) -> list[BatchWriteOutcome]:
        """批量写入原语：返回与 ``items`` 逐条对齐的结果。

        默认实现退化为逐条 ``write``——语义与 ``batch_write`` 一致，供未声明
        ``supports_grouped_write`` 的实现使用。内置引擎覆盖为合并抽取版本。
        """
        outcomes: list[BatchWriteOutcome] = []
        for index, item in enumerate(items):
            try:
                units = await self.write(
                    item.content,
                    item.scope,
                    item.source or Modality.TEXT,
                    assets=item.assets,
                    tags=item.tags,
                    system_metadata=item.system_metadata,
                    user_metadata=item.user_metadata,
                    occurred_at=item.occurred_at,
                    event_time=item.event_time,
                    source_ref=item.source_ref,
                )
                outcomes.append(BatchWriteOutcome(index=index, item=item, units=units))
            except Exception as exc:  # noqa: BLE001 —— 逐条归集，与 batch_write 同语义
                domain_error = isinstance(exc, AgentMemoryError)
                outcomes.append(
                    BatchWriteOutcome(
                        index=index,
                        item=item,
                        error=str(exc) if domain_error else "unexpected write failure",
                        error_type=type(exc).__name__ if domain_error else "InternalError",
                    )
                )
        return outcomes

    @abstractmethod
    async def permission_context_for_unit(
        self, unit_id: str, scope: Scope
    ) -> PermissionContext:
        """读取已有记忆的权限判断上下文。

        只返回鉴权需要的元数据（memory_type/tags/metadata 等），不返回 content/assets。
        API 层用于 get/update/delete 等只有 unit_id 的入口在正式数据操作前做类型化鉴权。
        """

    @abstractmethod
    async def list_with_permission_contexts(
        self,
        scope: Scope,
        *,
        offset: int = 0,
        limit: int = 100,
        memory_types: list[str] | None = None,
        extensions: dict[str, str] | None = None,
        filters: FilterExpr | None = None,
    ) -> tuple[MemoryListResult, list[PermissionContext]]:
        """一次读取 list 当前分页及其逐项权限上下文，供 API 鉴权后返回。"""

    @abstractmethod
    async def permission_contexts_for_delete(
        self, selector: DeleteSelector
    ) -> list[PermissionContext]:
        """解析 delete selector 会命中的候选 unit 权限上下文。

        Engine 负责按 selector 扫描候选，但只暴露鉴权元数据；API 层据返回结果逐条
        调用 PermissionManager.check，全部通过后才执行 delete。
        """

    @abstractmethod
    async def permission_contexts_for_update(
        self, selector: UpdateSelector
    ) -> list[PermissionContext]:
        """解析 batch_update selector 会命中的候选 unit 权限上下文。"""

    @abstractmethod
    async def get(
        self, unit_id: str, scope: Scope, as_of: datetime | None = None
    ) -> MemoryUnit:
        """按 id 点读记忆单元；``scope`` 为已鉴权的目标范围（鉴权在 API 层
        完成，本层信任）。``as_of`` 为空返回该 id 那一条，非空则沿
        ``supersedes`` 版本链返回 valid 区间含 ``as_of`` 的那一版（双时间
        模型）。不存在时抛 :class:`~common.errors.NotFoundError`。
        """

    def requires_update_preparation(self, unit: MemoryUnit, patch: MemoryPatch) -> bool:
        """Check an already-loaded target without I/O; ordinary engines retain their update path."""
        return False

    async def prepare_update(
        self, unit_id: str, scope: Scope, patch: MemoryPatch
    ) -> SourceUpdatePlan | None:
        """Internal preparation for derived-write authorization; no business writes."""
        return None

    async def commit_update(self, plan: SourceUpdatePlan) -> MemoryUnit:
        """Commit a prepared and authorized update, using its frozen candidates."""
        raise NotImplementedError("This engine does not support prepared updates")

    @abstractmethod
    async def update(self, unit_id: str, scope: Scope, patch: MemoryPatch) -> MemoryUnit:
        """按 ``patch.mode`` 修正：``SUPERSEDE``（默认、非破坏式）生成新 id
        版本、旧版标记 superseded、新版 ``supersedes`` 记版本链；``OVERWRITE``
        原地覆写沿用同 id（旧内容仅留审计）。``scope`` 为已鉴权的目标范围；
        返回结果记忆单元。
        """

    @abstractmethod
    async def delete(self, selector: DeleteSelector) -> list[str]:
        """按选择器遗忘/归档/降权（非破坏式、可审计），返回命中的记忆单元 id。"""

    @abstractmethod
    async def sweep_expired(self) -> SweepResult:
        """编排到期清扫（C-03 语义）：``LifecycleManager.sweep()`` 纯计算
        transition，按 (scope, 目标态) 分组执行——FORGOTTEN 组**先**
        ``IndexBuilder.remove(mode=SOFT)`` 移出检索索引、成功后回写真源
        lifecycle；ARCHIVED 组只回写（``include_archived`` 召回与 ``as_of``
        回溯仍需检索索引，不删）。

        顺序不变量（先删索引、后回写真源）保证失败可重试：remove 失败时
        单元保持 ACTIVE，下轮 sweep 重新发现；反序会留下真源已 FORGOTTEN
        但索引未清、且永不再被 sweep 选中的脏条目。任一步失败的组计入
        ``SweepResult.failed``，不静默当成功。
        """

    @abstractmethod
    async def purge_space(self, org: str, space: str) -> list[str]:
        """物理删除指定 space 及其全部子 scope 的记忆真源和派生索引。"""

    @abstractmethod
    async def evolve(
        self,
        scope: Scope,
        mode: EvolveMode,
        channel: Channel = Channel.BACKGROUND,
        *,
        candidate: CandidateSource | dict | None = None,
        buckets: list[Scope] | None = None,
        denied_scopes: list[str] | None = None,
        consolidate_memory: MemoryConsolidationOperation | None = None,
    ) -> str | None:
        """触发一次演进执行：委托 Scheduler 提交一次性 EvolveJob，返回任务 id。

        本方法是**纯执行件**——不做鉴权（PEP 边界：入口鉴权与持续授权都在
        API 层，S03）。``candidate`` 可选指定候选源（谓词/点名/召回/枚举），
        None=谓词全量源。``buckets`` / ``denied_scopes`` 仅供 fan-out 候选源：
        API 层逐桶鉴权后传入获准桶列表（None = 内核直调路径，resolver 自行
        枚举全部命中桶）；``denied_scopes`` 为 API 层鉴权拒绝的桶标签，随
        JobInfo 回显。``consolidate_memory`` 是普通记忆巩固任务必需的授权操作，由上层
        完成身份与来源鉴权后注入。dreaming 的注册/注销/恢复编排不在此层（API 层
        DreamingCoordinator）。
        """

    async def evolve_v2(self, scope: Scope, options: EvolveTaskOptions) -> str:
        """一次性显式建树；普通 evolve 的候选源与 dreaming 执行契约保持。"""
        raise NotImplementedError("当前 Engine 未实现显式树构建")

    async def start_background_jobs(
        self, scope: Scope, policy: PolicyManager,
        *, admission: BackgroundJobAdmission | None = None,
    ) -> BackgroundJobStartResult:
        """注册后台任务并透传 API 准入回调；控制层不实现判权。"""
        raise NotImplementedError("当前 Engine 未实现自动建树")

    @abstractmethod
    async def admin_get(self, key: str) -> str:
        """读取一项运行时策略（委托 PolicyManager）。"""

    @abstractmethod
    async def admin_set(self, key: str, value: str) -> None:
        """调整一项运行时策略（委托 PolicyManager；不可变配置报错拒绝）。"""

    @abstractmethod
    async def admin_all(self) -> dict[str, str]:
        """列出全部运行时策略及当前值。"""

    @abstractmethod
    async def read_md_file(
        self,
        context: Context,
        md_filename: str,
        *,
        line_range: tuple[int, int] | None = None,
        body_contains: str | None = None,
    ) -> list[MemoryUnit]:
        """异步协程：按 md 文件 basename + 行范围读 md 原文，返回命中的 MemoryUnit（F08）。

        内部 ``body_contains`` 原样下推领域存储按实际完整块筛选，不能与行范围同用。

        文档模式专用接口（``CloudEngine`` / ``AgentEngine``）。入参形态与 :meth:`recall`
        一致——用 ``context: Context``：``context.scope`` 为鉴权轴（与 get/list 同一段鉴权），
        ``context.extensions["coords"]["project"]`` 为路径解析依据（与 search 中 coords 作
        窄化谓词同派别，不参与鉴权）。Engine 层经 :func:`_project_from_context` 从 context
        拆出 project 标量，显式传给 DomainStore（Context 不下沉存储层）。

        非文档模式（``InMemoryEngine``）抛 ``ValidationError``（非文档模式无 md 文件）。
        """

    @abstractmethod
    async def edit_md_file(
        self,
        context: Context,
        md_filename: str,
        old_text: str,
        new_text: str,
    ) -> list[MemoryUnit]:
        """异步协程：按 md 文件 basename + old_text 做唯一替换，返回受影响的新 MemoryUnit（F08）。

        入参形态与 :meth:`read_md_file` 一致（``context: Context``，project 走
        ``context.extensions["coords"]["project"]``）。经 Engine 窗口到
        ``DomainStore.edit_md_file``（``asyncio.to_thread`` 委托），DomainStore 内部完成
        写窗保护 + edit_content 原子替换 + 继承式 SUPERSEDE 同步 shadow。

        非文档模式（``InMemoryEngine``）抛 ``ValidationError``。
        """

    @abstractmethod
    async def delete_md_file(
        self,
        context: Context,
        md_filename: str,
        old_text: str = "",
        item_id: str = "",
    ) -> list[str]:
        """异步协程：按 md 文件 basename 删除一个记忆块，返回被删除的 active unit_id（F08）。

        入参形态与 :meth:`read_md_file` 一致（``context: Context``）。``old_text`` 须唯一
        命中一块，或以 ``item_id`` 指定承载该块的 unit。经
        ``DomainStore.delete_md_file``（``asyncio.to_thread`` 委托）在写窗保护下删除 md
        块并同步 shadow。非文档模式（``InMemoryEngine``）抛 ``ValidationError``。
        """
