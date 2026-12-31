# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ExperienceSelector — 经验条目的选取（mem2.0 §2.4）。

经验检索在相关性过滤与截断之间多一个选取阶段，四件事（伪代码见 §2.4）：

1. **复现状态**：可执行条目返回是否已达到复现作者数，不据此排除候选。
2. **排序分** = 相关性^α × 质量分^β（α=2、β=1；相关性 =
   检索分 ÷ 本次候选最高检索分；质量分 = 0.7 × 有效性 + 0.3 × 新鲜度。
   公式与取值都在 ``common/experience``，本模块只组合）。
3. **探索名额**：从归因样本数（``covered``）不足阈值的条目中，
   优先选取排序分最高的一条，引用值 ``0.e``。
4. **按能力分组**：类别与能力名相同的条目一组，每组先取排序分最高的一条；
   余下名额按排序分从高到低补满。

选取返回带引用值和复现状态的条目副本，保留原检索分，质量分只在排序时用。
周期整理（Curator）聚合并写入统计记录与类别基线。冷启动时有效性取中性基线
:data:`DEFAULT_BASELINE`，见 F09 决策。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.experience import (
    DEFAULT_BASELINE,
    EXPLORATION_THRESHOLD,
    RANK_ALPHA,
    RANK_BETA,
    REPRO_AUTHOR_LIMIT,
    StatsRecord,
    UtilityStore,
    encode_usage_ref,
    freshness,
    quality_score,
    validity,
)
from jiuwen_memory.common.type_def import ScoredMemoryUnit
from jiuwen_memory.retrieval.base import RetrievalOperatorType
from jiuwen_memory.retrieval.selector import Selector, SelectorProducer
from jiuwen_memory.retrieval.types import RetrievalQuery
from jiuwen_memory.storage.kv import KVStore
from jiuwen_memory.storage.store_manager import StoreManagerProducer, resolve_name


class ExperienceSelector(Selector):
    """经验条目的选取算子（mem2.0 §2.4）：复现标记、排序分、探索名额、按能力分组。"""

    def __init__(
        self, kv: KVStore, *, now_fn: Callable[[], datetime] | None = None
    ) -> None:
        self._store = UtilityStore(kv)
        # 时钟注入点：单测用它固定「现在」，新鲜度才有确定性边界。
        self._now_fn = now_fn or (lambda: datetime.now(UTC))

    def operator_type(self) -> RetrievalOperatorType:
        return RetrievalOperatorType.SELECTOR

    def health(self) -> None:
        return None

    def select(
        self, survivors: list[ScoredMemoryUnit], query: RetrievalQuery
    ) -> list[ScoredMemoryUnit]:
        if not survivors:
            return []
        # 效用记录都在经验空间 scope 下；一次检索的候选同属一个空间（scope 是
        # 召回前置谓词），取首个候选的 scope 即可，接口因此不必带 scope 参数。
        scope = survivors[0].unit.scope
        now = self._now_fn()
        stats = {c.unit.id: self._store.load_stats(scope, c.unit.id) for c in survivors}
        baseline = self._store.load_baseline(scope)

        ranks = self._rank_scores(survivors, stats, baseline, now)
        preferred = query.extensions.get("preferred_experience_category")
        if isinstance(preferred, str) and preferred:
            for candidate in survivors:
                if candidate.unit.system_metadata.get("category") == preferred:
                    ranks[candidate.unit.id] *= 1.15

        # 探索名额只决定谁优先返回，不限制其他新经验参与分组和补满。
        exploration_candidates = (
            c for c in survivors if self._covered(stats[c.unit.id]) < EXPLORATION_THRESHOLD
        )
        explore_pick = max(exploration_candidates, key=lambda c: ranks[c.unit.id], default=None)
        active = [c for c in survivors if c is not explore_pick]
        active.sort(key=lambda c: ranks[c.unit.id], reverse=True)
        seen_groups: set[tuple[str, str]] = set()
        grouped: list[ScoredMemoryUnit] = []
        fill: list[ScoredMemoryUnit] = []
        for candidate in active:
            group = _group_key(candidate)
            if group not in seen_groups:
                seen_groups.add(group)
                grouped.append(candidate)  # 该组排序分最高的一条
            else:
                fill.append(candidate)

        # 补满——分组余下与各组内部第二名之后都按排序分降序排在尾部。
        ordered = ([] if explore_pick is None else [explore_pick]) + grouped + fill
        return [
            self._copy_with_ref(
                candidate, explore=candidate is explore_pick,
                reproduction_verified=(
                    self._reproduction_ok(scope, candidate, stats[candidate.unit.id])
                    if candidate.unit.system_metadata.get("executable") is True else None
                ),
            )
            for candidate in ordered
        ]

    # -- 各步的实现 ------------------------------------------------------- #

    def _reproduction_ok(
        self, scope, candidate: ScoredMemoryUnit, stats: StatsRecord | None
    ) -> bool:
        """复现要求：可执行条目以 ≥2 个复现作者标记复现已验证（统计记录优先，回退即时记录）。

        统计记录是周期聚合的结果，``authors`` 已满 2 时不读复现作者记录；没有
        统计记录（冷启动）或未满时读沉淀时增量维护的复现作者记录——第二个
        用户的轨迹复现后随即更新验证状态，不等周期聚合（§2.4「风险控制」）。
        """
        meta = candidate.unit.system_metadata
        if meta.get("executable") is not True:
            return True
        if stats is not None and len(stats.authors) >= REPRO_AUTHOR_LIMIT:
            return True
        authors = self._store.load_repro_authors(scope, candidate.unit.id)
        return len(authors) >= REPRO_AUTHOR_LIMIT

    @staticmethod
    def _covered(stats: StatsRecord | None) -> int:
        return stats.covered if stats is not None else 0

    def _rank_scores(
        self,
        eligible: list[ScoredMemoryUnit],
        stats: dict[str, StatsRecord | None],
        baseline: dict[str, float],
        now: datetime,
    ) -> dict[str, float]:
        """逐候选算排序分：相关性^α × 质量分^β。

        相关性按本次参与排序的候选的最高检索分归一；最高分
        不大于 0（全零分）时相关性取 1——排序退化为按质量分。质量分与有效性、
        新鲜度的公式在 ``common/experience``。
        """
        max_score = max(c.score for c in eligible)
        ranks: dict[str, float] = {}
        for candidate in eligible:
            relevance = 1.0 if max_score <= 0.0 else candidate.score / max_score
            record = stats[candidate.unit.id] or StatsRecord()
            base = baseline.get(
                str(candidate.unit.system_metadata.get("category", "")), DEFAULT_BASELINE
            )
            entry_validity = validity(record, base)
            # 新鲜度无最近正向时刻时回落落盘时间；t_ingest 是 datetime，转 ISO 进公式。
            t_ingest = candidate.unit.temporal.t_ingest
            entry_freshness = freshness(
                record.last_positive_at,
                fallback_at=t_ingest.isoformat() if t_ingest is not None else "",
                now=now,
            )
            ranks[candidate.unit.id] = (
                relevance**RANK_ALPHA * quality_score(entry_validity, entry_freshness) ** RANK_BETA
            )
        return ranks

    @staticmethod
    def _copy_with_ref(
        candidate: ScoredMemoryUnit, *, explore: bool, reproduction_verified: bool | None,
    ) -> ScoredMemoryUnit:
        """用副本附加引用和复现标记，保留原检索分。"""
        meta = _stripped_metadata(candidate)
        meta["usage_ref"] = encode_usage_ref(explore=explore)
        if reproduction_verified is not None:
            meta["reproduction_verified"] = reproduction_verified
        unit = replace(candidate.unit, system_metadata=meta)
        return replace(candidate, unit=unit)


def _group_key(candidate: ScoredMemoryUnit) -> tuple[str, str]:
    """按能力分组的组键：(类别, 能力名)。

    环境事实不带能力名，capability 取空串——同类别下自成一组（§2.4「名额」：
    有环境事实通过过滤时至少返回 1 条的保证即来自此）。
    """
    meta = candidate.unit.system_metadata
    return (str(meta.get("category", "")), str(meta.get("capability", "")))


def _stripped_metadata(candidate: ScoredMemoryUnit) -> dict[str, object]:
    """条目副本的 ``system_metadata``：只留类别与三段（§2.4「返回的内容」）。

    写入侧落盘的 memory_type / pipeline / 抽取策略 / 作者标记 / 可执行标记等
    内部元数据不外发；三段（condition / capability / action）只有条件动作带。
    """
    source = candidate.unit.system_metadata
    meta: dict[str, object] = {}
    if "category" in source:
        meta["category"] = source["category"]
    for key in ("condition", "capability", "action"):
        if key in source:
            meta[key] = source[key]
    return meta


# -- 注册到 SelectorProducer（实现自注册，新增无需改 producer/装配入口） -------- #


@SelectorProducer.register("experience")
def _build(config):
    # 效用记录与条目真源共用经验空间的 KV：统计记录、类别基线与复现作者记录
    # 都键点读自这里（§3.2），与索引/构建侧同实例。
    manager = StoreManagerProducer.resolve(config)
    kv_name = resolve_name(config, "kv_store")
    if not manager.has_kv(kv_name):
        raise ValidationError(
            "experience selector 需要 kv_store 读取效用记录（统计/基线/复现作者），"
            "请检查该 retriever 组件的 kv_store 配置"
        )
    return ExperienceSelector(manager.kv(kv_name))
