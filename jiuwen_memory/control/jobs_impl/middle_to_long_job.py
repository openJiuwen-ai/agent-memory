# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MiddleToLongJob——中期转长期任务。

Job 内完成：list 候选 → 连续性检测切批 → 串行/并发调
``evolver.evolve(batch, EXTRACT)`` → 归档原文。evolver 不做任何修改。

- ``interval>0`` 作为定时任务声明，submit 时注册到 per scope TimerWheel，
  Timer 协程周期生成实例入队，每个实例跑一次 ``run()`` 即返回；
- 退出：``run()`` 扫到无候选时返回 ``is_done="true"``，Scheduler 标记
  parent entry ``is_done``，entries 全 ``is_done`` 时 Timer 协程退出；
- 非破坏式归档：原文走 ``lifecycle.transition(ARCHIVED)`` + 派生索引退出检索。
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.llm.base import LLM, LlmProducer
from jiuwen_memory.common.lock import LockProducer, LockProvider, LockTimeoutError
from jiuwen_memory.common.log import get_logger, scope_for_log
from jiuwen_memory.common.type_def import (
    LifecycleState,
    MemoryTier,
    MemoryUnit,
    Scope,
)
from jiuwen_memory.common.type_def.chat import ChatMessage
from jiuwen_memory.construction import EvolveMode, Evolver
from jiuwen_memory.construction.index_builder import IndexBuilder
from jiuwen_memory.construction.message_role import (
    filter_effective_units,
    format_role_line,
    ingest_sort_key,
)
from jiuwen_memory.construction.prompt_guard import (
    CONTENT_MAX_UNIT_CHARS,
    truncate_unit_content,
)
from jiuwen_memory.control.jobs import (
    Job,
    JobCancelledError,
    JobFactory,
    JobFactoryProducer,
    JobType,
)
from jiuwen_memory.control.lifecycle import LifecycleManager, LifecycleProducer
from jiuwen_memory.control.types import JobInfo, JobStatus
from jiuwen_memory.storage.kv import KVStore, list_units
from jiuwen_memory.storage.store_manager import StoreManagerProducer, resolve_name
from jiuwen_memory.storage.types import IndexRemoveMode

logger = get_logger(__name__)


# ---- 连续性检测 prompt ---------------------------------------------------- #

_CONTINUITY_SYSTEM_PROMPT = """Role
你是对话边界检测专家，严格判定历史对话与新对话的语义连续性，仅按规则输出指定格式纯 JSON 字符串。

Definitions
判断规则：
- 话题高度相关、上下文承接、语义有关联或没有历史对话 → 判定连续，返回 true
- 完全切换全新话题、无语义关联、场景彻底割裂、无上下文承接 → 判定不连续，返回 false
- 弱关联延伸、同主题拓展追问、同领域衍生提问 → 统一判定连续，返回 true
- 无关闲聊插入、跨领域无衔接跳转、无任何逻辑语义关联 → 强制判定不连续，返回 false

Input Data
历史对话
{old_conversation}
新对话
{new_conversation}

Output Data
仅输出无空格、无换行、无解释、无 Markdown 的纯紧凑 JSON 字符串，
固定格式：{{"results":["true"]}} 或 {{"results":["false"]}}。
/no_think
"""

_MAX_RETRIES = 3

#: scope 级锁键末段——同 scope 任意时刻只有一个实例跑 MiddleToLongJob.run。
#: 锁键最终形如 ``am:lock:v1:v2/:{scope 五段}:middle_to_long``。
_LOCK_NAME = "middle_to_long"


class MiddleToLongJob(Job):
    """中期转长期任务。"""

    @property
    def trace_type(self) -> str:
        return "middle_to_long"

    def __init__(
        self,
        scope: Scope,
        kv: KVStore,
        evolver: Evolver,
        lifecycle: LifecycleManager,
        index: IndexBuilder,
        llm: LLM,
        max_fetch: int = 100,
        batch_size: int = 10,
        concurrency: int = 4,
        interval: int = 50,
        *,
        lock: LockProvider | None = None,
    ) -> None:
        super().__init__(scope=scope, interval=interval)
        self._kv = kv
        self._evolver = evolver
        self._lifecycle = lifecycle
        self._index = index
        self._llm = llm
        self._max_fetch = max_fetch
        self._batch_size = batch_size
        self._concurrency = max(1, concurrency)
        self._lock = lock

    # ---- 连续性检测 ----

    @staticmethod
    def _format_for_continuity(unit: MemoryUnit) -> str:
        """取 unit 第一段 content（限长）并按需附带角色前缀，作为连续性检测输入。"""
        raw = unit.segments[0].content if unit.segments else ""
        return format_role_line(unit, truncate_unit_content(raw, limit=CONTENT_MAX_UNIT_CHARS))

    # ---- 入口 ----

    async def run(self) -> JobInfo:
        """执行任务。

        若装配期注入了 :class:`LockProvider`，以 scope 级锁围栏临界区——多实例同
        scope 同时触发中期记忆时，只有一个实例进入 ``_run_inner``，其余实例在
        ``LockTimeoutError`` 路径上跳过本次 tick（返回 ``SUCCEEDED`` + ``skipped_due_to_lock``，
        不标 ``is_done``，下个 tick 继续重试）。

        ``wait_timeout_ms=0``：只试一次不等待，避免 drain 协程空等挤占 scheduler。
        Timer 节拍本身有抖动，下一 tick 自然串行。

        ``LockProvider`` 未注入（单实例 / 本地开发）时直接走原路径，无锁开销。
        """
        if self._lock is None:
            return await self._run_inner()
        try:
            async with self._lock.guard(
                self.scope, _LOCK_NAME,
                wait_timeout_ms=0,
            ) as handle:
                if handle.lost.is_set():
                    logger.warning(
                        "MiddleToLongJob: lock lost at start, skip tick, scope=%s",
                        scope_for_log(self.scope),
                    )
                    return JobInfo(
                        scope=self.scope,
                        status=JobStatus.SUCCEEDED,
                        detail={"skipped_due_to_lock": "true"},
                    )
                return await self._run_inner()
        except LockTimeoutError:
            logger.info(
                "MiddleToLongJob: lock held elsewhere, skip tick, scope=%s",
                scope_for_log(self.scope),
            )
            return JobInfo(
                scope=self.scope,
                status=JobStatus.SUCCEEDED,
                detail={"skipped_due_to_lock": "true"},
            )

    async def _run_inner(self) -> JobInfo:
        """临界区主体：list 候选 → 连续性检测切批 → evolve 抽取 → 归档原文。"""
        self.check_cancelled()
        candidates = await self._list_working_units()
        self.check_cancelled()
        if not candidates:
            # 候选转完——通知 Scheduler 停止下一轮触发
            logger.info(
                "MiddleToLongJob: no middle candidates, scope=%s, exit",
                scope_for_log(self.scope),
            )
            return JobInfo(
                scope=self.scope,
                status=JobStatus.SUCCEEDED,
                detail={"is_done": "true", "reason": "no candidates"},
            )

        logger.info(
            "MiddleToLongJob: processing %d candidates (max_fetch=%d), scope=%s",
            len(candidates),
            self._max_fetch,
            scope_for_log(self.scope),
        )

        effective = filter_effective_units(candidates, procedural=False)
        effective_ids = {id(unit) for unit in effective}
        skipped_units = [unit for unit in candidates if id(unit) not in effective_ids]

        batches = await self._split_by_continuity(effective) if effective else []
        self.check_cancelled()

        created_ids: list[str] = []
        # 被跳过的内置指令角色（system/developer）零 LLM 直接纳入归档，避免下轮反复拉取。
        processed_units: list[MemoryUnit] = list(skipped_units)

        if self._concurrency <= 1:
            # 串行：失败批次隔离（不收集 unit），原文保留 ACTIVE+WORKING 下轮重试
            for batch in batches:
                if self.cancellation_signal.is_set():
                    break
                try:
                    r = await asyncio.to_thread(
                        self._call_if_active, self._evolver.evolve, batch, EvolveMode.EXTRACT
                    )
                    created_ids.extend(r.created_ids)
                    processed_units.extend(batch)
                except JobCancelledError:
                    break
                except Exception as e:
                    logger.warning("middle batch failed, originals preserved: %s", e)
        elif batches:
            results = await self._gather_batches(batches)
            for batch, r in zip(batches, results):
                if isinstance(r, JobCancelledError):
                    continue
                if isinstance(r, Exception):
                    logger.warning("middle batch failed, originals preserved: %s", r)
                    continue
                created_ids.extend(r.created_ids)
                processed_units.extend(batch)

        # 归档转换成功的原文（非破坏式：真源留 ARCHIVED，仅退出检索）
        if processed_units:
            await self._archive_originals(processed_units)

        result = JobInfo(
            scope=self.scope,
            status=JobStatus.SUCCEEDED,
            detail={
                "created_ids": ",".join(created_ids),
                "candidates": str(len(candidates)),
                "batches": str(len(batches)),
                "processed": str(len(processed_units)),
                "mode": EvolveMode.EXTRACT.value,
            },
        )
        if self.cancellation_signal.is_set():
            raise JobCancelledError(
                "middle conversion cancelled after completed batches were archived",
                detail=result.detail,
            )
        return result

    def _call_if_active(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """在线程实际执行前复核取消；已成功抽取的批次仍完成归档收尾。"""
        self.check_cancelled()
        return func(*args, **kwargs)

    async def _check_continuity(self, prev: MemoryUnit, cur: MemoryUnit) -> str:
        """单次连续性检测：返回 'true' / 'false'。3 次重试，失败默认 'true'（合并）。

        ``LLM.chat`` 是同步方法，网络 IO 可能阻塞事件循环——用 ``to_thread``
        推到独立线程跑（连续性检测是串行依赖，无法 gather 并发）。

        小模型可能返回单引号、无引号 key 或带 Markdown 包装的伪 JSON，
        ``json.loads`` 失败时用正则 fallback 提取首个 true/false。
        """
        prompt = _CONTINUITY_SYSTEM_PROMPT.replace(
            "{old_conversation}", self._format_for_continuity(prev)
        ).replace(
            "{new_conversation}", self._format_for_continuity(cur)
        )

        for attempt in range(_MAX_RETRIES):
            self.check_cancelled()
            resp = None
            try:
                resp = await asyncio.to_thread(
                    self._call_if_active,
                    self._llm.chat,
                    [ChatMessage(role="user", content=prompt)],
                    temperature=0,
                    max_tokens=32,
                )
                try:
                    result = json.loads(resp)
                    # LLM 偶尔返回 {"results":[true]}（bool）而非字符串——强制 str
                    # 归一化，否则后续 `cont == "true"` 比较会错误切批。
                    return str(result["results"][0]).lower()
                except (json.JSONDecodeError, KeyError, IndexError, TypeError):
                    m = re.search(r"\b(true|false)\b", resp.lower())
                    if m:
                        return m.group(1)
                    raise
            except (json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
                if attempt < _MAX_RETRIES - 1:
                    continue
                logger.warning(
                    "continuity check failed after %d retries, default true: %s "
                    "(resp=%r)",
                    _MAX_RETRIES,
                    e,
                    resp,
                )
                return "true"
        return "true"

    async def _split_by_continuity(
        self, candidates: list[MemoryUnit]
    ) -> list[list[MemoryUnit]]:
        """串行连续性检测 + 批次切分。

        ``_list_working_units`` 已按 ``t_ingest`` 升序取最老 max_fetch 条；
        遍历，连续（true）且当前批未达 ``batch_size`` → 留在当前批，否则切批。
        """
        if not candidates:
            return []
        batches: list[list[MemoryUnit]] = [[candidates[0]]]
        prev = candidates[0]
        for cur in candidates[1:]:
            cont = await self._check_continuity(prev, cur)
            if cont == "true" and len(batches[-1]) < self._batch_size:
                batches[-1].append(cur)
            else:
                batches.append([cur])
            prev = cur
        return batches

    # ---- 候选拉取 ----

    async def _list_working_units(self) -> list[MemoryUnit]:
        """filter tier=WORKING + lifecycle=ACTIVE + system_metadata["middle"]="true"
        → 按 t_ingest 升序取最老 max_fetch 条。

        文档候选从写入时绑定的数据面读取，不能从空的 KV 推断已全部转换。
        两种列表查询均在线程中执行，避免阻塞事件循环。
        """
        domain = self._index.read_domain_store()
        should_write = getattr(domain, "should_write_document", None)
        if should_write is not None and should_write():
            page = await asyncio.to_thread(domain.list, self.scope, limit=1_000_000)
            units = page.items
        else:
            units, _ = await asyncio.to_thread(
                list_units, self._kv, self.scope, limit=1_000_000
            )
        candidates = []
        for u in units:
            if u.tier != MemoryTier.WORKING:
                continue
            if u.lifecycle != LifecycleState.ACTIVE:
                continue
            if u.system_metadata.get("middle") != "true":
                continue
            candidates.append(u)
        candidates.sort(key=ingest_sort_key)
        return candidates[: self._max_fetch]

    # ---- 并发执行批 ----

    async def _gather_batches(self, batches):
        """并发跑所有批，``Semaphore`` 限流，``return_exceptions`` 收集失败。"""
        sem = asyncio.Semaphore(self._concurrency)

        async def _run_one(batch):
            async with sem:
                return await asyncio.to_thread(
                    self._call_if_active, self._evolver.evolve, batch, EvolveMode.EXTRACT
                )

        return await asyncio.gather(
            *(_run_one(b) for b in batches), return_exceptions=True
        )

    # ---- 原文归档 ----

    async def _archive_originals(self, units: list[MemoryUnit]) -> None:
        """转换成功的原文走 ARCHIVED + 退出检索——可审计可恢复。

        ``lifecycle.transition`` + 索引移除都是同步阻塞 IO，推到独立
        线程跑避免阻塞事件循环。两者顺序依赖，不能并行。
        """
        unit_ids = [u.id for u in units]
        await asyncio.to_thread(
            self._lifecycle.transition, self.scope, unit_ids, LifecycleState.ARCHIVED
        )
        # 非破坏式：真源留 ARCHIVED 供审计，仅退出检索。
        await asyncio.to_thread(self._remove_from_search, units)
        logger.info("MiddleToLongJob: %d originals archived", len(units))

    def _remove_from_search(self, units: list[MemoryUnit]) -> None:
        """``asyncio.to_thread`` 只接 callable + args，关键字参数抽成同步方法包装。"""
        self._index.remove(units, mode=IndexRemoveMode.SOFT)


# -- Spec + builder + Producer 注册 ---------------------------------------- #


@dataclass
class MiddleToLongJobSpec:
    """MiddleToLongJob 装配期固化的部分——不含 scope（write 时补）。

    依赖、业务参数与定时周期 interval 经 :class:`JobFactoryProducer` 装配期
    固化。运行时 :meth:`with_scope` 补 scope 生成完整 Job 实例。

    ``index`` / ``evolver`` 不在装配期解析（E-06）：索引 Builder 与 Evolver
    由 Engine 经 ``get_job`` 运行时注入写入用的同一套组件，保证 Job 归档
    ``index.remove`` 调对 Builder；缺失时 :meth:`with_scope` 显式报错，
    不回退默认实现。
    """

    kv: KVStore
    lifecycle: LifecycleManager
    llm: LLM
    index: IndexBuilder | None = None
    evolver: Evolver | None = None
    max_fetch: int = 100
    batch_size: int = 10
    concurrency: int = 4
    interval: int = 50
    #: 多实例部署时注入，scope 级锁围栏临界区；None（未配 ``lock`` 段）走原路径不加锁。
    lock: LockProvider | None = None

    def with_scope(self, scope: Scope, **kwargs) -> MiddleToLongJob:
        """生成完整 Job 实例——``kwargs`` 透传运行时参数（``evolver`` / ``index`` / ``interval``）。

        ``evolver`` / ``index`` 必须由 Engine 注入（E-06）——多 profile 适配时
        是 binding 选中的，保证 Job 归档原文时 ``index.remove`` 调对写入用的
        index；缺失即装配错误，显式抛错不猜默认。``interval`` 经 write metadata
        透传，覆盖 Spec 装配期默认。
        """
        evolver = kwargs.pop("evolver", None) or self.evolver
        index = kwargs.pop("index", None) or self.index
        interval = int(kwargs.pop("interval", None) or self.interval)
        if evolver is None:
            raise ValidationError(
                "MiddleToLongJob requires an Evolver (由 Engine 经 get_job "
                "运行时注入，Spec 不自行解析)"
            )
        if index is None:
            raise ValidationError(
                "MiddleToLongJob requires an IndexBuilder (由 Engine 经 get_job "
                "运行时注入，Spec 不自行解析)"
            )
        return MiddleToLongJob(
            scope=scope,
            kv=self.kv,
            evolver=evolver,
            lifecycle=self.lifecycle,
            index=index,
            llm=self.llm,
            max_fetch=self.max_fetch,
            batch_size=self.batch_size,
            concurrency=self.concurrency,
            interval=interval,
            lock=self.lock,
            **kwargs,
        )


def _build_middle_to_long_job_spec(config) -> MiddleToLongJobSpec:
    """装配期固化 MiddleToLongJob 的依赖与业务参数——返回 Spec dataclass。

    E-06：index/evolver 不在此解析——Engine 写入时经 ``get_job`` 注入当前
    profile 的同一套组件，Job 不得按 ``vector_enabled`` 自行推导默认 Builder。
    """
    # lock 段未配置时不调 dep、不报错——LockProducer 不设默认实现，缺配置直接 dep 会
    # 抛 ValidationError。这里探测后再装配，让单实例 / 本地开发无需配 lock 段。
    # 多实例部署显式配 lock 段才生效，符合 F06「避免静默退化为单机锁」精神。
    lock = None
    if config.params.get("lock") is not None:
        lock = LockProducer.dep(config)
    return MiddleToLongJobSpec(
        kv=StoreManagerProducer.resolve(config).kv(resolve_name(config, "kv_store")),
        lifecycle=LifecycleProducer.dep(config, default="kv"),
        llm=LlmProducer.dep(config, default="echo"),
        max_fetch=int(config.get("middle_max_fetch", 100)),
        batch_size=int(config.get("middle_batch_size", 10)),
        concurrency=int(config.get("middle_concurrency", 4)),
        interval=int(config.get("middle_interval", 50)),
        lock=lock,
    )


@JobFactoryProducer.register("default")
def _build_job_factory(config):
    """装配 JobFactory 并注册各 Job 类型的 Spec。"""
    from threading import Lock

    from jiuwen_memory.control.jobs_impl.evolve_job import _build_evolve_job_spec
    from jiuwen_memory.control.jobs_impl.hierarchy_derive_job import build_derive_spec
    from jiuwen_memory.control.jobs_impl.hierarchy_job import build_spec

    factory = JobFactory()
    factory.register(
        JobType.MIDDLE_TO_LONG,
        _build_middle_to_long_job_spec(config).with_scope,
    )
    factory.register(
        JobType.EVOLVE,
        _build_evolve_job_spec(config).with_scope,
    )
    factory.register(JobType.HIERARCHY, build_spec(config).with_scope)
    # 自动任务首次注册时才解析周期/回看参数，避免未启用功能的无效配置阻断普通装配。
    # 锁保护首次构造及 with_scope 的状态共享；同一 home 的故障状态不随重新注册清零。
    derive_spec = None
    derive_lock = Lock()

    def derive_job(scope, **kwargs):
        nonlocal derive_spec
        with derive_lock:
            if derive_spec is None:
                derive_spec = build_derive_spec(config)
            return derive_spec.with_scope(scope, **kwargs)

    factory.register(JobType.HIERARCHY_DERIVE, derive_job)
    return factory
