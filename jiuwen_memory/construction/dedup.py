# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Dedup — 去重召回（架构 §8 演进去重的召回侧）。

Evolver 的 EXTRACT/CONSOLIDATE 模式需判定候选是否与已有记忆重复/可合并/可替代。
召回链（向量化/分词 → Store.search → 加载 unit → 过滤聚合）本属「用哪个索引」的选择，
故抽象成本接口，由装配按 ``vector_enabled`` 选实现：

- 向量开 → :class:`~construction.dedup_impl.vector_dedup.VectorDedup`
  （Embedder → VectorStore.search / search_batch，cosine/ip 计分）
- 只倒排 → :class:`~construction.dedup_impl.keyword_dedup.KeywordDedup`
  （FulltextStore.search，词重叠率计分，与 cosine/归一化 ip 同为 0~1 量纲）

判定（中/高阈值 + LLM 语义判定）仍留在 Evolver——本接口只产出
``list[(MemoryUnit, score)]``（已加载、已滤自身、已按 ``min_similarity`` 过滤、
已按 unit 聚合取 max）。
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from jiuwen_memory.common.errors import UnsupportedCapabilityError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import (
    ISOLATED_MEMORY_TYPES,
    MEMORY_CLASS_KEY,
    MEMORY_TYPE_FILTER_FIELD,
    SYSTEM_T_VALID_KEY,
    FilterClause,
    FilterOp,
    MemoryUnit,
    Scope,
)
from jiuwen_memory.common.type_def.memory_filter import normalize_is_credential_value
from jiuwen_memory.construction.common import VectorProjectionSpec
from jiuwen_memory.construction.message_role import message_role_of
from jiuwen_memory.storage.kv import KVStore, load_units

from .base import ConstructionOperator

logger = get_logger(__name__)


class DedupProducer(Factory):
    """Dedup 的注册式工厂（与契约同处接口层，消费方只依赖接口即可取实例）。

    ``name`` 即实现名（如 vector / keyword）。各实现在 ``dedup_impl`` 下以
    ``@DedupProducer.register("<名>")`` 自注册——由
    :func:`construction.bootstrap.register_constructors` 统一触发。
    """

    TOP_NAME = "dedup"


class DedupBatchContext(ABC):
    """批量去重上下文契约：携带初次批量召回结果及可选的内存同批 peer 复核能力。

    具体上下文实现位于 ``dedup_impl/``；调用方只依赖本抽象接口。
    """

    @property
    @abstractmethod
    def initial_hits(self) -> list[list[tuple[MemoryUnit, float]]]:
        """与输入 ``candidates`` 等长、同序的初次全库召回结果。"""

    @property
    @abstractmethod
    def top_k(self) -> int:
        """同批复核归并时返回的最多命中数。"""

    @property
    def supports_peer_recheck(self) -> bool:
        """是否支持免远端 RPC 的同批内存 peer 复核；默认 ``False``。"""
        return False

    def recall_peers(
        self,
        candidate: MemoryUnit,
        peers: Sequence[MemoryUnit],
    ) -> list[tuple[MemoryUnit, float]]:
        """在内存中比对同批 peers；不支持内存复核时抛 ``UnsupportedCapabilityError``。"""
        _ = (candidate, peers)
        if not self.supports_peer_recheck:
            raise UnsupportedCapabilityError(
                "peer_recheck",
                type(self).__name__,
                "DedupBatchContext",
                f"{type(self).__name__} does not support in-memory peer recheck",
            )
        if self.supports_peer_recheck:
            raise NotImplementedError(
                f"{type(self).__name__} declares supports_peer_recheck=True "
                "but does not implement recall_peers"
            )
        return []


class Dedup(ConstructionOperator):
    """去重召回路：对一条候选召回已有相似记忆。

    实现负责：组装底层 Store 的检索查询 → 召回 top-k → 加载 unit → 过滤自身与
    非 ACTIVE → 按 unit 聚合取 max score → 按 ``min_similarity`` 过滤低分项。
    返回结果按 score 降序（向量=cosine/ip，倒排=词重叠率；cosine 与单位归一化向量的 ip
    与词重叠率共享 `[0, 1]` 常规高分优先量纲，未归一化原始 ip 分数随向量范数缩放），
    供 Evolver 做统一的阈值 + LLM 判定。
    """

    def __init__(
        self,
        kv: KVStore,
        *,
        min_similarity: float = 0.5,
        top_k: int = 5,
        tier_filter: bool = False,
        scope_filter: bool = True,
    ) -> None:
        self._kv = kv
        self._min_similarity = min_similarity
        self._top_k = top_k
        self._tier_filter = tier_filter
        self._scope_filter = scope_filter

    @abstractmethod
    def recall(self, candidate: MemoryUnit) -> list[tuple[MemoryUnit, float]]:
        """对候选召回已有相似记忆，返回 (unit, score) 列表（按 score 降序）。

        已完成：加载 unit、过滤候选自身、过滤非 ACTIVE、按 unit 聚合取 max、
        按 ``min_similarity`` 过滤低分。空列表表示无相似记忆（Evolver 判 ADD）。
        实现内部任何异常都应吞掉并返回空列表——去重是尽力而为，不可阻断演进。
        """

    def supports_batch_recall(self) -> bool:
        """是否支持批量去重召回（``recall_batch`` / ``begin_batch``）；默认 ``False``。

        遵循 S09 §6 可选能力声明约定：未声明支持时调用方回退逐条 :meth:`recall`。
        """
        _ = self
        return False

    def vector_projection(self) -> VectorProjectionSpec | None:
        """公开向量投影契约：返回同批内存 peer 复核使用的向量投影依赖；非向量路返回 None。"""
        _ = self
        return None

    def recall_batch(
        self, candidates: Sequence[MemoryUnit]
    ) -> list[list[tuple[MemoryUnit, float]]]:
        """对一批候选执行批量去重召回；未声明支持时抛 ``UnsupportedCapabilityError``。"""
        _ = candidates
        if not self.supports_batch_recall():
            raise UnsupportedCapabilityError(
                "batch_recall",
                type(self).__name__,
                "Dedup",
                f"{type(self).__name__} does not support batch recall",
            )
        if self.supports_batch_recall():
            raise NotImplementedError(
                f"{type(self).__name__} declares supports_batch_recall()=True "
                "but does not implement recall_batch"
            )
        return []

    def begin_batch(self, candidates: Sequence[MemoryUnit]) -> DedupBatchContext:
        """执行批量初次召回并返回批复核上下文；未声明支持时抛 ``UnsupportedCapabilityError``。"""
        _ = candidates
        if not self.supports_batch_recall():
            raise UnsupportedCapabilityError(
                "batch_recall",
                type(self).__name__,
                "Dedup",
                f"{type(self).__name__} does not support batch recall",
            )
        raise NotImplementedError(
            f"{type(self).__name__} declared batch_recall without implementing begin_batch"
        )

    # -- 共享：从真源按 unit_id 加载 MemoryUnit（跨 scope 回退） ---------------- #
    def _load_unit(self, unit_id: str, scope: Scope) -> MemoryUnit | None:
        """从 KV 真源点读 MemoryUnit；缺失时跨作用域回退。"""
        try:
            units = load_units(self._kv, scope, [unit_id])
            if units:
                return units[0]
            for candidate_scope in self._kv.scopes():
                units = load_units(self._kv, candidate_scope, [unit_id])
                if units:
                    return units[0]
            return None
        except Exception:
            logger.warning("Dedup._load_unit: failed to load unit %s", unit_id)
            return None


def same_scope(a, b) -> bool:
    """比较两个 Scope 的 org + space + user 是否相同（跨 session/agent 的去重粒度）。

    VectorDedup / KeywordDedup 共用的 scope 过滤辅助——去重召回时按 org+space+user
    聚合（同租户同用户跨 session/agent 视为同 scope），与检索层 scope 隔离粒度对齐。
    """
    return (
        getattr(a, "org", "") == getattr(b, "org", "")
        and getattr(a, "space", "") == getattr(b, "space", "")
        and getattr(a, "user", "") == getattr(b, "user", "")
    )


def memory_type_filter_clauses(candidate: MemoryUnit) -> list[FilterClause]:
    """类型隔离的去重召回谓词（mem2.0 §2.3「去重按类型隔离」）。

    按候选的 ``memory_type`` 加过滤：隔离值取等值、其余取 ``NOT_IN``——对话记忆
    与经验不互判为重复，不会把一条对话记忆记成经验的一次复现（复现作者记录、
    复现要求都建立在去重能把同类认作同一条之上，跨类型的误判会污染计数）。
    ``NOT_IN`` 的字段缺失命中（不带 ``memory_type`` 的对话条目不被排除）由
    存储层的 metadata 形态语义保证。谓词供消费 ``filters`` 的后端下推（防经验
    条目占满 top_k 名额）；不消费的后端由 :func:`memory_type_matches` 在加载
    unit 后兜底。
    """
    value = str(candidate.system_metadata.get("memory_type", "")).strip()
    if value in ISOLATED_MEMORY_TYPES:
        return [FilterClause(MEMORY_TYPE_FILTER_FIELD, FilterOp.EQ, value)]
    return [
        FilterClause(
            MEMORY_TYPE_FILTER_FIELD, FilterOp.NOT_IN, sorted(ISOLATED_MEMORY_TYPES)
        )
    ]


def memory_type_matches(candidate: MemoryUnit, unit: MemoryUnit) -> bool:
    """:func:`memory_type_filter_clauses` 的加载后判定形态（两个 Dedup 实现都在
    加载 unit 后调用——倒排路的 ``TextQuery`` filters 与向量路的 ``VectorQuery``
    filters 均不被内存后端消费，谓词下推只对 milvus/pgvector 等后端生效，内存
    后端靠这一层兜底）。候选是隔离类型时只认同类；否则排除两类隔离条目。
    """
    candidate_type = str(candidate.system_metadata.get("memory_type", "")).strip()
    unit_type = str(unit.system_metadata.get("memory_type", "")).strip()
    if candidate_type in ISOLATED_MEMORY_TYPES:
        return unit_type == candidate_type
    return unit_type not in ISOLATED_MEMORY_TYPES


def is_credential_unit(unit: MemoryUnit) -> bool:
    """判断记忆单元是否标记为凭据（兼容布尔 True 与大小写不敏感字符串 'true'）。"""
    return (
        normalize_is_credential_value((unit.system_metadata or {}).get("is_credential"))
        == "true"
    )


def credential_filter_clause(candidate: MemoryUnit) -> FilterClause:
    """凭据隔离的去重召回谓词：凭据只与凭据比对，普通记忆排除凭据。"""
    return FilterClause(
        "system_metadata.is_credential",
        FilterOp.EQ if is_credential_unit(candidate) else FilterOp.NE,
        "true",
    )


_SINGLE_AGENT_DEDUP_CLASSES = frozenset({"user_profile", "long_term_memory", "daily_memory"})


def is_dedup_isolated(candidate: MemoryUnit, existing: MemoryUnit) -> bool:
    """Return whether credentials or memory classes prevent deduplication."""
    return (
        is_credential_dedup_isolated(candidate, existing)
        or is_memory_class_dedup_isolated(candidate, existing)
    )


def is_credential_dedup_isolated(candidate: MemoryUnit, existing: MemoryUnit) -> bool:
    """凭据与非凭据、或凭据与 user_profile/daily_memory 之间禁止合并/互替/NOOP 吞并。"""
    cand_cred = is_credential_unit(candidate)
    existing_cred = is_credential_unit(existing)
    if cand_cred != existing_cred:
        return True
    if not cand_cred:
        return False
    cand_class = str((candidate.system_metadata or {}).get(MEMORY_CLASS_KEY, "")).strip()
    existing_class = str((existing.system_metadata or {}).get(MEMORY_CLASS_KEY, "")).strip()
    return (
        cand_class in {"user_profile", "daily_memory"}
        or existing_class in {"user_profile", "daily_memory"}
    )


def is_memory_class_dedup_isolated(candidate: MemoryUnit, existing: MemoryUnit) -> bool:
    """单 Agent 三类记忆（user_profile / long_term_memory / daily_memory）互不跨类去重。

    两侧均未声明 ``memory_class`` 时返回 False（兼容非文档与通用单测）；任一侧属于单 Agent
    三类时，仅在非集体条目下把缺省空值对齐到 ``long_term_memory``，隔离跨类吞并与污染。
    """
    cand_meta = candidate.system_metadata or {}
    existing_meta = existing.system_metadata or {}
    cand_dest = str(cand_meta.get("collective_destination", "")).strip()
    existing_dest = str(existing_meta.get("collective_destination", "")).strip()
    cand_class = str(cand_meta.get(MEMORY_CLASS_KEY, "")).strip()
    existing_class = str(existing_meta.get(MEMORY_CLASS_KEY, "")).strip()
    if not cand_class and not existing_class:
        return False
    cand_norm = cand_class or ("" if cand_dest else "long_term_memory")
    existing_norm = existing_class or ("" if existing_dest else "long_term_memory")
    if cand_norm == "daily_memory" and existing_norm == "daily_memory":
        return cand_dest != existing_dest
    if cand_norm in _SINGLE_AGENT_DEDUP_CLASSES and existing_norm in _SINGLE_AGENT_DEDUP_CLASSES:
        return cand_norm != existing_norm
    if cand_norm in _SINGLE_AGENT_DEDUP_CLASSES or existing_norm in _SINGLE_AGENT_DEDUP_CLASSES:
        other_class = existing_norm if cand_norm in _SINGLE_AGENT_DEDUP_CLASSES else cand_norm
        other_dest = existing_dest if cand_norm in _SINGLE_AGENT_DEDUP_CLASSES else cand_dest
        return bool(other_class or other_dest)
    return False


_EXACT_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}"
)
_EXACT_URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'*+,;=%]+")


def _normalize_exact_url(raw: str) -> str | None:
    """剥离句尾标点并过滤退化占位符（如 'https://...'），返回规范 URL 或 None。"""
    url = raw.rstrip(".,;:!?'\")]}/").lower()
    if "://" not in url:
        return None
    _, rest = url.split("://", 1)
    host = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if not host or not any(ch.isalnum() for ch in host):
        return None
    return url


def extract_exact_identifiers(text: str) -> frozenset[str]:
    """提取高辨识度精确标识（邮箱与 HTTP(S) URL），用于召回命中前置与低分 LLM 复核兜底。"""
    if not text:
        return frozenset()
    emails = {match.lower() for match in _EXACT_EMAIL_RE.findall(text)}
    urls: set[str] = set()
    for match in _EXACT_URL_RE.findall(text):
        normalized = _normalize_exact_url(match)
        if normalized is not None:
            urls.add(normalized)
    return frozenset(emails | urls)


def shares_exact_identifier(
    candidate: MemoryUnit,
    hits: Sequence[tuple[MemoryUnit, float]],
) -> bool:
    """候选与已召回命中的任一记忆是否共享同一精确标识（邮箱/URL）。"""
    candidate_ids = extract_exact_identifiers(candidate.content or "")
    if not candidate_ids:
        return False
    return any(
        bool(candidate_ids & extract_exact_identifiers(unit.content or ""))
        for unit, _ in hits
    )


def prioritize_exact_identifier_hits(
    candidate: MemoryUnit,
    hits: Sequence[tuple[MemoryUnit, float]],
) -> list[tuple[MemoryUnit, float]]:
    """将与候选共享精确标识的命中优先前置，确保落入 LLM 截断与目标校验窗口。"""
    candidate_ids = extract_exact_identifiers(candidate.content or "")
    if not candidate_ids:
        return list(hits)
    matched: list[tuple[MemoryUnit, float]] = []
    others: list[tuple[MemoryUnit, float]] = []
    for item in hits:
        if candidate_ids & extract_exact_identifiers(item[0].content or ""):
            matched.append(item)
        else:
            others.append(item)
    return [*matched, *others] if matched else list(hits)


def _dt_sort_key(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.utcoffset() is not None:
        return value.astimezone(UTC).isoformat()
    return value.isoformat()


def _rendered_t_valid_sort_key(unit: MemoryUnit) -> str:
    """与 time_context 一致的 t_valid 断平键：省略系统默认时钟，仅保留显式业务起点。"""
    t_valid = unit.temporal.t_valid
    if t_valid is None:
        return ""
    if t_valid.utcoffset() is not None:
        valid_utc = t_valid.astimezone(UTC)
        t_ingest = unit.temporal.t_ingest
        ingest_utc = (
            t_ingest.astimezone(UTC)
            if t_ingest is not None and t_ingest.utcoffset() is not None
            else None
        )
        if (unit.system_metadata or {}).get(SYSTEM_T_VALID_KEY) == "true" or (
            ingest_utc is not None and valid_utc == ingest_utc
        ):
            return ""
        return valid_utc.isoformat()
    return t_valid.isoformat()


@dataclass(frozen=True, order=True)
class _DedupTieBreakKey:
    """去重召回同分断平键（按 prompt 渲染字段确定性排序，不依赖随机 UUID）。"""

    neg_score: float
    content: str
    tier: str
    message_role: str
    t_message: str
    t_event: str
    t_valid: str
    t_invalid: str


def _dedup_tie_break_key(item: tuple[MemoryUnit, float]) -> _DedupTieBreakKey:
    unit, score = item
    return _DedupTieBreakKey(
        neg_score=-score,
        content=unit.content,
        tier=unit.tier.value,
        message_role=message_role_of(unit),
        t_message=_dt_sort_key(unit.temporal.t_message),
        t_event=_dt_sort_key(unit.temporal.t_event),
        t_valid=_rendered_t_valid_sort_key(unit),
        t_invalid=_dt_sort_key(unit.temporal.t_invalid),
    )


def sort_dedup_hits(
    hits: Iterable[tuple[MemoryUnit, float]],
) -> list[tuple[MemoryUnit, float]]:
    """按相似度降序排列去重召回结果，同分时用全部 prompt 渲染字段稳定断平（不依赖随机 UUID）。"""
    return sorted(hits, key=_dedup_tie_break_key)
