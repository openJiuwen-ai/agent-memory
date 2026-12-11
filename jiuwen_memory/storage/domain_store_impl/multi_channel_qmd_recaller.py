# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""multi-channel QMD：平库 BM25 常驻，按需树共识与内部名次 RRF。

Multi-channel QMD: always-on flat BM25, on-demand tree consensus, and
rank-based RRF between flat and tree sub-routes.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, field
from typing import Any

from jiuwen_memory.common.errors import NotFoundError, ValidationError
from jiuwen_memory.common.log import get_logger, scope_for_log
from jiuwen_memory.common.multi_channel_selection import (
    MULTI_CHANNEL_ROUTE_LIMIT_EXTENSION,
    MULTI_CHANNEL_RRF_K,
)
from jiuwen_memory.common.type_def import (
    MemoryUnit,
    ParsedQuery,
    RecallChannel,
    Scope,
    ScoredUnit,
)
from jiuwen_memory.common.type_def.memory import memory_key
from jiuwen_memory.storage.fulltext import FulltextStore
from jiuwen_memory.storage.kv import KVStore, load_memory_unit
from jiuwen_memory.storage.multi_channel_request_text import (
    BM25RequestIndex,
    ProjectionDocuments,
    RequestUnitIndex,
    RouteHit,
    VisibleFinalLeaves,
    deduplicate_parents,
    lexical_tokens,
    materialize_parents,
    projection_document,
)
from jiuwen_memory.storage.store_manager import StoreManager, StoreManagerProducer, resolve_name
from jiuwen_memory.storage.types import ScoredID, TextQuery

from .recaller import Recaller, RecallerProducer
from .unit_aggregation import aggregate_to_units

logger = get_logger(__name__)

_ROOTS_LIMIT = 8
_BRIDGE_ROOTS_LIMIT = 4
_BRIDGE_TERMS_LIMIT = 6
_BRIDGE_NORMALIZE = 0.5
_QMD_MGET_CHUNK = 128


def _load_qmd_units_chunk(
    kv: KVStore, scope: Scope, unit_ids: list[str]
) -> list[MemoryUnit]:
    """Read one QMD ID chunk, splitting only when it contains missing keys.

    ``KVStore.mget`` is all-or-nothing on missing keys. Recursive splitting keeps
    the common no-missing path at one round trip per chunk while preserving the
    caller's input order and duplicates. These IDs come from query hits or
    reachable hierarchy edges; this helper never enumerates a scope.
    """
    if not unit_ids:
        return []
    keys = [memory_key(unit_id) for unit_id in unit_ids]
    try:
        raw_values = kv.mget(scope, keys)
    except NotFoundError:
        if len(unit_ids) == 1:
            return []
        middle = len(unit_ids) // 2
        return [
            *_load_qmd_units_chunk(kv, scope, unit_ids[:middle]),
            *_load_qmd_units_chunk(kv, scope, unit_ids[middle:]),
        ]
    units: list[MemoryUnit] = []
    for key, raw in zip(keys, raw_values, strict=True):
        unit = load_memory_unit(raw, scope=scope, key=key)
        if unit is not None:
            units.append(unit)
    return units


def _load_qmd_units(kv: KVStore, scope: Scope, unit_ids: list[str]) -> list[MemoryUnit]:
    """QMD-private batched point reads; missing IDs are omitted, not reordered."""
    if not unit_ids:
        return []
    units: list[MemoryUnit] = []
    for start in range(0, len(unit_ids), _QMD_MGET_CHUNK):
        units.extend(
            _load_qmd_units_chunk(
                kv, scope, unit_ids[start:start + _QMD_MGET_CHUNK]
            )
        )
    return units


@dataclass
class _BridgeCache:
    """保存本次 roots 的局部 IDF 与叶 BM25 分。
    Hold request-local IDF and leaf BM25 scores for the selected roots."""

    idf: dict[str, float] = field(default_factory=dict)
    leaf_scores: dict[str, float] = field(default_factory=dict)


def _select_roots(index: RequestUnitIndex, seeds: list[ScoredUnit], limit: int) -> list[ScoredID]:
    """按 BM25 顺序选可读 roots，孤儿只跳过且不改变有效种子顺序。
    Select readable roots in BM25 order, skipping missing records without reordering."""
    roots = []
    for hit in seeds:
        if len(roots) >= limit:
            break
        if hit.unit_id in index.units:
            roots.append(ScoredID(hit.unit_id, hit.score))
    return roots


def _has_reachable_tree(index: RequestUnitIndex, roots: list[ScoredID]) -> bool:
    """只检查选中 roots 的直接有效父子边，不枚举完整 Scope。
    Check only direct valid parent-child edges of selected roots without a Scope scan."""
    parent_ids: set[str] = set()
    for root in roots:
        unit = index.units.get(root.id)
        if unit is None:
            continue
        if unit.hierarchy.child_ids or not unit.hierarchy.parent_id:
            continue
        parent_ids.add(unit.hierarchy.parent_id)
    if parent_ids:
        index.preload(parent_ids)
    for root in roots:
        unit = index.units.get(root.id)
        if unit is None:
            continue
        if unit.hierarchy.child_ids:
            return True
        if not unit.hierarchy.parent_id:
            continue
        parent = index.units.get(unit.hierarchy.parent_id)
        if parent is not None and root.id in parent.hierarchy.child_ids:
            return True
    return False


def _flat_candidates(seeds: list[ScoredUnit], limit: int) -> list[ScoredUnit]:
    """平库 BM25 改挂 QMD，保留正分、原顺序和 root 自身。
    Re-label flat BM25 as QMD while preserving positive scores, order, and self roots."""
    return [
        ScoredUnit(
            unit_id=hit.unit_id, score=hit.score, channel=RecallChannel.QMD,
            route_roots=(hit.unit_id,),
        ) for hit in seeds[:limit] if hit.score > 0.0
    ]


def _merge_flat_and_tree(
    flat: list[ScoredUnit], tree: list[ScoredUnit], limit: int,
) -> list[ScoredUnit]:
    """平库与树路线分别排名后等权 RRF，并合并同 ID 的 roots。
    Rank flat and tree routes independently, fuse with equal-weight RRF, and merge roots."""
    votes: dict[str, float] = {}
    roots: dict[str, list[str]] = {}
    for route in (flat, tree):
        seen: set[str] = set()
        rank = 0
        for hit in route:
            if hit.unit_id in seen:
                continue
            seen.add(hit.unit_id)
            rank += 1
            votes[hit.unit_id] = votes.get(hit.unit_id, 0.0) + 1 / (
                MULTI_CHANNEL_RRF_K + rank
            )
            merged = roots.setdefault(hit.unit_id, [])
            for root_id in hit.route_roots or (hit.unit_id,):
                if root_id not in merged:
                    merged.append(root_id)
    result = [
        ScoredUnit(
            unit_id=unit_id, score=votes[unit_id], channel=RecallChannel.QMD,
            route_roots=tuple(roots.get(unit_id, ())),
        ) for unit_id in votes
    ]
    result.sort(key=lambda hit: (-hit.score, hit.unit_id))
    return result[:limit]


class MultiChannelQmdRecaller(Recaller):
    """显式启用的 multi-channel QMD 数据面 recaller。

    Explicitly enabled multi-channel QMD data-plane recaller.
    """

    def __init__(
        self, storage: StoreManager, *, fulltext_name: str = "default",
        kv_name: str = "default", route_limit: int | None = None,
        tree_novel_limit: int | None = 40, tree_root_limit: int = _ROOTS_LIMIT,
    ) -> None:
        if tree_novel_limit is not None:
            if (isinstance(tree_novel_limit, bool) or not isinstance(tree_novel_limit, int)
                    or tree_novel_limit <= 0):
                raise ValidationError(
                    "multi_channel_qmd tree_novel_limit must be a positive integer or null"
                )
        if (isinstance(tree_root_limit, bool) or not isinstance(tree_root_limit, int)
                or tree_root_limit <= 0):
            raise ValidationError("multi_channel_qmd tree_root_limit must be a positive integer")
        if route_limit is not None:
            if (isinstance(route_limit, bool) or not isinstance(route_limit, int)
                    or route_limit <= 0):
                raise ValidationError(
                    "multi_channel_qmd route_limit must be a positive integer or null"
                )
        self._fulltext = (
            storage.fulltext(fulltext_name) if storage.has_fulltext(fulltext_name) else None
        )
        self._kv = storage.kv(kv_name) if storage.has_kv(kv_name) else None
        self._route_limit = route_limit
        self._tree_novel_limit = tree_novel_limit
        self._tree_root_limit = tree_root_limit

    def health(self) -> None:
        return None

    def channel(self) -> RecallChannel:
        return RecallChannel.QMD

    def supports_shards(self) -> bool:
        return False

    def recall(self, scope: Scope, query: ParsedQuery, top_k: int) -> list[ScoredUnit]:
        if self._fulltext is None:
            return []
        seed_limit = max(1, int(top_k))
        output_limit = min(seed_limit, self._route_limit) if self._route_limit else seed_limit
        request_route_limit = query.extensions.get(MULTI_CHANNEL_ROUTE_LIMIT_EXTENSION)
        if request_route_limit is not None:
            if (isinstance(request_route_limit, bool)
                    or not isinstance(request_route_limit, int) or request_route_limit <= 0):
                raise ValidationError(
                    "multi-channel request route limit must be a positive integer"
                )
            output_limit = min(output_limit, request_route_limit)
        backend_extensions = {
            key: value for key, value in query.extensions.items()
            if key != MULTI_CHANNEL_ROUTE_LIMIT_EXTENSION
        }
        text_query = TextQuery(
            text=query.rewritten or query.raw, top_k=seed_limit,
            # 树模式先召回再由最终叶 recheck，不能把叶级谓词压到 parent roots。
            # Tree mode rechecks final leaves later; leaf predicates must not be
            # pushed to parent roots.
            filters=query.scalar_filters if query.hierarchy_policy_enabled is False else None,
            extensions=backend_extensions,
        )
        hits = self._fulltext.search(scope, text_query)
        if not hits:
            return []
        records = self._fulltext.get(scope, [hit.id for hit in hits])
        seeds = aggregate_to_units(hits, records, RecallChannel.KEYWORD)
        if not seeds:
            return []
        flat = _flat_candidates(seeds, output_limit)
        if query.hierarchy_policy_enabled is False or self._kv is None:
            return flat

        kv = self._kv
        index = RequestUnitIndex(
            lambda ids: _load_qmd_units(kv, scope, ids),
        )
        index.preload(hit.unit_id for hit in seeds)
        roots = _select_roots(index, seeds, self._tree_root_limit)
        if not roots or not _has_reachable_tree(index, roots):
            return flat

        bridge_cache = _BridgeCache()
        secondary_parents, bridge_count = self._bridge_parents(
            index, scope, query, roots, seed_limit, bridge_cache,
        )
        documents = ProjectionDocuments(index)
        visible = VisibleFinalLeaves(index, query)
        descendants_cache = {}
        tree_missing_counts: dict[str, int] = {
            "missing_root_count": 0,
            "missing_child_count": 0,
        }
        tree = self._tree_qmd(
            roots, documents, visible, bridge_cache, secondary_parents,
            output_limit, descendants_cache, tree_missing_counts,
        )
        raw_count = len(tree)
        if self._tree_novel_limit is not None:
            seed_ids = {hit.unit_id for hit in seeds}
            tree = [hit for hit in tree if hit.unit_id not in seed_ids][:self._tree_novel_limit]
        logger.info(
            "MultiChannelQmdRecaller: scope=%s seeds=%d roots=%d bridge_queries=%d "
            "tree_raw=%d tree_novel=%d flat=%d returned=%d missing_roots=%d "
            "missing_children=%d",
            scope_for_log(scope), len(seeds), len(roots), bridge_count, raw_count,
            len(tree), len(flat), min(output_limit, len(tree) + len(flat)),
            tree_missing_counts["missing_root_count"],
            tree_missing_counts["missing_child_count"],
        )
        return _merge_flat_and_tree(flat, tree, output_limit)

    def _bridge_parents(
        self, index: RequestUnitIndex, scope: Scope, query: ParsedQuery,
        roots: list[ScoredID], seed_limit: int, cache: _BridgeCache,
    ) -> tuple[list[ScoredID], int]:
        """并行执行有界 bridge 查询，并把命中限制在本次请求缓存。
        Run bounded bridge searches in parallel and retain hits only in the request cache."""
        if self._fulltext is None:
            return [], 0
        query_text = query.rewritten or query.raw
        query_terms = set(lexical_tokens(query_text))
        pool = {
            uid: projection_document(unit).enriched_text
            for uid, unit in index.units.items() if unit.content
        }
        lexical = BM25RequestIndex(pool) if pool else None
        cache.idf = lexical.idf if lexical is not None else {}
        cache.leaf_scores = {}
        if lexical is not None:
            scores = lexical.scores_for(query_text, list(pool), include_zero=True)
            cache.leaf_scores = {
                uid: score for uid, score in scores.items()
                if not index.get(uid).hierarchy.child_ids
            }
        backend_extensions = {
            key: value for key, value in query.extensions.items()
            if key != MULTI_CHANNEL_ROUTE_LIMIT_EXTENSION
        }
        plans: list[tuple[ScoredID, TextQuery]] = []
        for root in roots[:_BRIDGE_ROOTS_LIMIT]:
            text = self._bridge_query_text(
                projection_document(index.get(root.id)), query_terms, cache.idf,
            )
            if not text:
                continue
            plans.append((root, TextQuery(
                text=text, top_k=seed_limit, filters=None,
                extensions=backend_extensions,
            )))
        if not plans:
            return [], 0
        with ThreadPoolExecutor(
            max_workers=min(_BRIDGE_ROOTS_LIMIT, len(plans)),
            thread_name_prefix="multi-channel-qmd",
        ) as executor:
            futures = [
                executor.submit(copy_context().run, self._fulltext.search, scope, text_query)
                for _root, text_query in plans
            ]
            groups = [future.result() for future in futures]
        record_ids = list(dict.fromkeys(hit.id for hits in groups for hit in hits))
        records = self._fulltext.get(scope, record_ids) if record_ids else []
        proposals: list[ScoredID] = []
        for (_root, text_query), hits in zip(plans, groups, strict=True):
            ranked = [
                hit for hit in aggregate_to_units(hits, records, RecallChannel.KEYWORD)
                if hit.unit_id != _root.id and hit.score > 0
            ]
            index.preload(hit.unit_id for hit in ranked)
            ranked = [hit for hit in ranked if hit.unit_id in index.units]
            maximum = max((hit.score for hit in ranked), default=0.0)
            if maximum:
                proposals.extend(
                    ScoredID(hit.unit_id, _BRIDGE_NORMALIZE * hit.score / maximum)
                    for hit in ranked
                )
        return deduplicate_parents(proposals), len(plans)

    def _tree_qmd(
        self, roots: list[ScoredID],
        documents: ProjectionDocuments, visible: VisibleFinalLeaves,
        cache: _BridgeCache, secondary_parents: list[ScoredID], output_limit: int,
        descendants_cache: dict[str, list[tuple[str, int]]],
        missing_counts: dict[str, int] | None = None,
    ) -> list[ScoredUnit]:
        """执行 anchor、sibling/scoped、secondary/bridge 与 primary 保留。
        Run anchor, sibling/scoped, secondary/bridge, and primary preservation."""
        anchor = materialize_parents(
            documents, visible, cache.leaf_scores, roots, limit=None,
            descendants_cache=descendants_cache,
        )
        internal = {
            hit.unit_id: 1.5 / (MULTI_CHANNEL_RRF_K + rank)
            for rank, hit in enumerate(anchor.hits, start=1)
        }
        primary_order = sorted(internal, key=lambda uid: (-internal[uid], uid))
        primary_max = max(internal.values(), default=0.0)
        candidate_scores = {
            uid: internal[uid] / primary_max if primary_max else 0.0 for uid in primary_order
        }
        candidate_roots: dict[str, list[str]] = {}
        self._merge_roots(candidate_roots, anchor.hits)

        scoped_parents: list[ScoredID] = []
        for root in roots:
            document = documents[root.id]
            if not document.parent_id or document.parent_id not in documents:
                continue
            parent = documents[document.parent_id]
            siblings = sorted(
                (child for child in parent.child_ids if child != root.id),
                key=lambda uid: (-cache.leaf_scores.get(uid, 0.0), uid),
            )
            scoped_parents.extend(ScoredID(uid, root.score * 0.7) for uid in siblings)
        scoped = materialize_parents(
            documents, visible, cache.leaf_scores,
            deduplicate_parents(scoped_parents), limit=None,
            descendants_cache=descendants_cache,
        )
        secondary = materialize_parents(
            documents, visible, cache.leaf_scores, secondary_parents, limit=None,
            descendants_cache=descendants_cache,
        )
        if missing_counts is not None:
            for route in (anchor, scoped, secondary):
                missing_counts["missing_root_count"] = missing_counts.get(
                    "missing_root_count", 0,
                ) + route.diagnostics.get("missing_root_count", 0)
                missing_counts["missing_child_count"] = missing_counts.get(
                    "missing_child_count", 0,
                ) + route.diagnostics.get("missing_child_count", 0)
        for route, weight in ((scoped, 0.85), (secondary, 0.65)):
            maximum = max((hit.score for hit in route.hits), default=0.0)
            self._merge_roots(candidate_roots, route.hits)
            for hit in route.hits:
                score = weight * hit.score / maximum if maximum else 0.0
                candidate_scores[hit.unit_id] = max(
                    candidate_scores.get(hit.unit_id, 0.0), score,
                )
        preserved = primary_order[:12]
        preserved_set = set(preserved)
        remainder = sorted(
            (uid for uid in candidate_scores if uid not in preserved_set),
            key=lambda uid: (-candidate_scores[uid], -cache.leaf_scores.get(uid, 0.0), uid),
        )
        ordered = [*preserved, *remainder][:output_limit]
        return [
            ScoredUnit(
                unit_id=uid, score=candidate_scores[uid], channel=RecallChannel.QMD,
                route_roots=tuple(candidate_roots.get(uid, (uid,))[:4]),
            ) for uid in ordered
        ]

    @staticmethod
    def _bridge_query_text(
        document: Any, query_terms: set[str], idf: dict[str, float],
    ) -> str:
        """按固定 metadata→高 IDF 顺序重建至多六个 bridge 词。
        Reconstruct at most six bridge terms in fixed metadata-then-high-IDF order."""
        metadata: list[str] = []
        for value in document.metadata_terms:
            for term in lexical_tokens(value):
                if len(term) < 3 or term.isdigit():
                    continue
                metadata.append(term)
        root_terms = set(lexical_tokens(document.enriched_text))
        high_idf = sorted(
            (term for term in root_terms - query_terms
             if len(term) >= 3 and not term.isdigit()),
            key=lambda term: (-idf.get(term, 0.0), term),
        )
        terms = list(dict.fromkeys([*metadata, *high_idf]))[:_BRIDGE_TERMS_LIMIT]
        return " ".join(terms)

    @staticmethod
    def _merge_roots(target: dict[str, list[str]], hits: list[RouteHit]) -> None:
        for hit in hits:
            merged = target.setdefault(hit.unit_id, [])
            for root_id in hit.roots:
                if root_id not in merged and len(merged) < 4:
                    merged.append(root_id)


@RecallerProducer.register("multi_channel_qmd")
def _build(config: Any) -> MultiChannelQmdRecaller:
    manager = StoreManagerProducer.resolve(config)
    return MultiChannelQmdRecaller(
        manager,
        fulltext_name=resolve_name(config, "fulltext_store"),
        kv_name=resolve_name(config, "kv_store"),
        route_limit=config.get("route_limit", None),
        tree_novel_limit=config.get("tree_novel_limit", 40),
        tree_root_limit=config.get("tree_root_limit", _ROOTS_LIMIT),
    )
