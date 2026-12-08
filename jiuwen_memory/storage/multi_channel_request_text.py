# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""multi-channel 请求局部文本统计、按需树点读和 parent→leaf 物化。

Request-local text statistics, lazy tree reads, and parent-to-leaf
materialization for multi-channel retrieval. No full-scope lexical snapshot.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.multi_channel_selection import MultiChannelPrecutFeatures
from jiuwen_memory.common.type_def import MemoryUnit, ParsedQuery
from jiuwen_memory.common.type_def.retrieval_filter import is_retrieval_candidate
from jiuwen_memory.storage.types import ScoredID

TOKEN_RE = re.compile(r"[a-z0-9]+(?:['’-][a-z0-9]+)*|[㐀-鿿]", re.IGNORECASE)
WORD_RE = re.compile(r"[a-z0-9]+")
LEXICAL_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "but", "by",
    "can", "could", "did", "do", "does", "doing", "for", "from", "had", "has",
    "have", "having", "he", "her", "here", "hers", "him", "his", "how", "i",
    "if", "in", "into", "is", "it", "its", "me", "might", "must", "my", "no",
    "not", "of", "on", "or", "our", "ours", "shall", "she", "should", "so",
    "than", "that", "the", "their", "theirs", "them", "then", "there", "these",
    "they", "this", "those", "to", "was", "we", "were", "what", "when", "where",
    "which", "while", "who", "whom", "whose", "why", "will", "with", "would",
    "you", "your", "yours",
})
_FEEDBACK_MARKERS = frozenset({
    "between", "both", "compare", "compared", "comparison", "each", "either", "or",
    "respective", "respectively", "share", "shared", "sharing", "together",
})
_FEEDBACK_STOPWORDS = frozenset({
    "any", "another", "assistant", "fact", "just", "last", "many", "new", "one",
    "other", "query", "target", "thing", "user", "way",
})
_FEEDBACK_KEYS = ("feedback_leaf_bm25", "feedback_leaf_tfidf", "feedback_leaf_coverage")
_BRIDGE_METADATA_KEYS = ("speaker", "observation_date")
_MAX_DEPTH = 64
_MAX_NODES = 10_000
LexicalAnalysisCache = dict[str, tuple[list[str], Counter[str]]]


def _raw_tokens(text: str) -> list[str]:
    return [match.group(0).lower() for match in TOKEN_RE.finditer(text)]


def _normalize_english_token(token: str) -> str:
    """固定保守词尾折叠，不做词干还原或同义词扩展。
    Apply fixed conservative suffix folding without stemming or synonyms."""
    for suffix in ("'s", "’s"):
        if len(token) > len(suffix) + 1 and token.endswith(suffix):
            token = token[:-len(suffix)]
            break
    if len(token) > 5 and token.endswith("ies"):
        token = f"{token[:-3]}y"
    elif len(token) > 5 and token.endswith("ing"):
        token = token[:-3]
    elif len(token) > 4 and token.endswith("ed"):
        token = token[:-2]
    elif len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        token = token[:-1]
    if len(token) > 3 and token[-1] == token[-2] and token[-1] in "bcdfglmnprst":
        token = token[:-1]
    if len(token) >= 4 and token.endswith("e"):
        token = token[:-1]
    return token


def lexical_tokens(text: str) -> list[str]:
    """查询与文档共用停用词和词尾规则。 / Apply shared stopword and suffix rules to queries and documents."""
    tokens: list[str] = []
    for token in _raw_tokens(text):
        if token in LEXICAL_STOPWORDS:
            continue
        normalized = _normalize_english_token(token)
        if normalized:
            tokens.append(normalized)
    return tokens


def lexical_query_tokens(text: str, *, raw_if_empty: bool = False) -> list[str]:
    """仅历史评分调用点允许空归一结果回退原始词。 / Allow raw-token fallback only at historical scoring call sites."""
    terms = lexical_tokens(text)
    if raw_if_empty and not terms:
        return _raw_tokens(text)
    return terms


def _lexical_analysis(
    text: str, cache: LexicalAnalysisCache | None,
) -> tuple[list[str], Counter[str]]:
    analysis = cache.get(text) if cache is not None else None
    if analysis is None:
        tokens = lexical_tokens(text)
        analysis = (tokens, Counter(tokens))
        if cache is not None:
            cache[text] = analysis
    return analysis


def _finite(value: float, feature: str) -> float:
    if not math.isfinite(value):
        raise ValidationError(f"multi-channel feature {feature} is not finite")
    return value


class BM25RequestIndex:
    """仅由本次传入的有界文档集合构造 BM25/TF-IDF 局部统计。

    Build BM25/TF-IDF statistics only from the bounded request document set.
    """

    def __init__(
        self, documents: Mapping[str, str], *,
        analysis_cache: LexicalAnalysisCache | None = None,
    ) -> None:
        self._texts = dict(documents)
        self._tokens: dict[str, list[str]] = {}
        self._counts: dict[str, Counter[str]] = {}
        self._lengths: dict[str, int] = {}
        for doc_id, text in self._texts.items():
            tokens, counts = _lexical_analysis(text, analysis_cache)
            self._tokens[doc_id] = tokens
            self._counts[doc_id] = counts
            self._lengths[doc_id] = len(tokens)
        document_frequency: Counter[str] = Counter()
        for counts in self._counts.values():
            document_frequency.update(counts.keys())
        count = len(self._texts)
        self.average_length = sum(self._lengths.values()) / count if count else 0.0
        self.idf = {
            term: math.log(1 + (count - frequency + 0.5) / (frequency + 0.5))
            for term, frequency in document_frequency.items()
        }
        self._postings: dict[str, dict[str, int]] = defaultdict(dict)
        for doc_id, counts in self._counts.items():
            for term, frequency in counts.items():
                self._postings[term][doc_id] = frequency

    def __contains__(self, doc_id: object) -> bool:
        return doc_id in self._texts

    def require(self, doc_ids: Sequence[str]) -> frozenset[str]:
        requested = frozenset(doc_ids)
        missing = requested - self._texts.keys()
        if missing:
            raise ValidationError(f"request lexical index lacks document {min(missing)}")
        return requested

    def length(self, doc_id: str) -> int:
        self.require([doc_id])
        return self._lengths[doc_id]

    def term_frequencies(self, doc_id: str) -> Mapping[str, int]:
        self.require([doc_id])
        return MappingProxyType(dict(self._counts[doc_id]))

    def tfidf_vectors(self, doc_ids: Sequence[str]) -> dict[str, dict[str, float]]:
        requested = self.require(doc_ids)
        return {
            doc_id: {term: frequency * self.idf.get(term, 0.0)
                     for term, frequency in self._counts[doc_id].items()}
            for doc_id in sorted(requested)
        }

    def scores_for(
        self, query: str, doc_ids: Sequence[str], *, include_zero: bool = False,
    ) -> dict[str, float]:
        requested = self.require(doc_ids)
        terms = lexical_query_tokens(query, raw_if_empty=True)
        if not terms:
            return {}
        result = {}
        for doc_id in sorted(requested):
            counts = self._counts[doc_id]
            length = self._lengths[doc_id]
            length_norm = 0.25 + 0.75 * length / self.average_length if self.average_length else 1.0
            score = 0.0
            for term in terms:
                frequency = counts.get(term, 0)
                if frequency:
                    score += (
                        self.idf.get(term, 0.0) * frequency * 2.5
                        / (frequency + 1.5 * length_norm)
                    )
            if include_zero or score > 0:
                result[doc_id] = _finite(score, "bm25")
        return result

    def rank(self, query: str) -> list[ScoredID]:
        terms = set(lexical_query_tokens(query, raw_if_empty=True))
        ids = {doc_id for term in terms for doc_id in self._postings.get(term, {})}
        scores = self.scores_for(query, sorted(ids))
        return [ScoredID(doc_id, scores[doc_id])
                for doc_id in sorted(scores, key=lambda uid: (-scores[uid], uid))]

    def tfidf_cosine_for(self, query: str, doc_ids: Sequence[str]) -> dict[str, float]:
        requested = self.require(doc_ids)
        query_counts = Counter(lexical_tokens(query))
        query_weights = {term: count * self.idf.get(term, 0.0)
                         for term, count in query_counts.items()}
        query_norm = math.sqrt(sum(value * value for value in query_weights.values()))
        result = {}
        for doc_id in sorted(requested):
            numerator = 0.0
            document_norm = 0.0
            for term, count in self._counts[doc_id].items():
                weight = count * self.idf.get(term, 0.0)
                document_norm += weight * weight
                numerator += weight * query_weights.get(term, 0.0)
            denominator = query_norm * math.sqrt(document_norm)
            result[doc_id] = _finite(numerator / denominator if denominator else 0.0, "tfidf")
        return result


class NGramRequestIndex:
    """请求局部字符 3–5 gram 或词 2–3 gram 的 sublinear TF-IDF。

    Request-local character 3–5 gram or word 2–3 gram sublinear TF-IDF.
    """

    def __init__(self, documents: Mapping[str, str], *, kind: str) -> None:
        if kind not in {"char", "word"}:
            raise ValueError(f"unknown n-gram kind: {kind}")
        self._kind = kind
        counts_by_doc = {doc_id: self._terms(text) for doc_id, text in documents.items()}
        document_frequency: Counter[str] = Counter()
        for counts in counts_by_doc.values():
            document_frequency.update(counts.keys())
        count = len(documents)
        self.idf = {
            term: math.log((1 + count) / (1 + frequency)) + 1
            for term, frequency in document_frequency.items()
        }
        self._vectors = {
            doc_id: {term: (1 + math.log(frequency)) * self.idf[term]
                     for term, frequency in counts.items()}
            for doc_id, counts in counts_by_doc.items()
        }
        self._norms = {
            doc_id: math.sqrt(sum(value * value for value in vector.values()))
            for doc_id, vector in self._vectors.items()
        }
        self._postings: dict[str, dict[str, float]] = defaultdict(dict)
        for doc_id, vector in self._vectors.items():
            for term, value in vector.items():
                self._postings[term][doc_id] = value

    def _terms(self, text: str) -> Counter[str]:
        words = WORD_RE.findall(text.lower())
        counts: Counter[str] = Counter()
        if self._kind == "char":
            for word in words:
                padded = f"^{word}$"
                for size in (3, 4, 5):
                    for index in range(len(padded) - size + 1):
                        counts[padded[index:index + size]] += 1
        else:
            for size in (2, 3):
                for index in range(len(words) - size + 1):
                    counts["\x1f".join(words[index:index + size])] += 1
        return counts

    def scores(self, query: str, doc_ids: Sequence[str]) -> dict[str, float]:
        requested = frozenset(doc_ids)
        if requested - self._vectors.keys():
            raise ValidationError("n-gram request index lacks a candidate document")
        query_counts = self._terms(query)
        query_vector = {
            term: (1 + math.log(count)) * self.idf[term]
            for term, count in query_counts.items() if term in self.idf
        }
        query_norm = math.sqrt(sum(value * value for value in query_vector.values()))
        if not query_norm:
            return dict.fromkeys(sorted(requested), 0.0)
        numerators: dict[str, float] = {}
        for term, value in query_vector.items():
            for doc_id, document_value in self._postings.get(term, {}).items():
                if doc_id in requested:
                    numerators[doc_id] = numerators.get(doc_id, 0.0) + value * document_value
        return {
            doc_id: _finite(
                numerators.get(doc_id, 0.0) / (query_norm * self._norms[doc_id])
                if self._norms[doc_id] else 0.0, f"{self._kind}_ngram",
            ) for doc_id in sorted(requested)
        }


def _position_combinations(positions: Mapping[str, list[int]]) -> list[list[int]]:
    combinations = [[]]
    for term in sorted(positions):
        next_combinations = []
        for prefix in combinations:
            for value in positions[term][:16]:
                next_combinations.append([*prefix, value])
        combinations = sorted(
            next_combinations, key=lambda row: max(row) - min(row),
        )[:64]
    return combinations


def traditional_text_features(
    query: str, text: str, *, bm25: float, tfidf: float,
    query_terms: Sequence[str] | None = None,
    analysis_cache: LexicalAnalysisCache | None = None,
) -> dict[str, float]:
    """计算 coverage、proximity、position 和长度特征。

    Compute coverage, proximity, position, and length features.
    """
    if query_terms is None:
        query_terms = lexical_query_tokens(query, raw_if_empty=True)
    query_set = set(query_terms)
    positions: dict[str, list[int]] = defaultdict(list)
    terms, _ = _lexical_analysis(text, analysis_cache)
    for index, term in enumerate(terms):
        if term in query_set:
            positions[term].append(index)
    coverage = len(positions) / len(query_set) if query_set else 0.0
    first = min((values[0] for values in positions.values()), default=None)
    proximity = 0.0
    if len(positions) > 1:
        best = min((max(row) - min(row) for row in _position_combinations(positions)), default=None)
        proximity = 1 / (1 + best) if best is not None else 0.0
    elif positions:
        proximity = 0.5
    return {
        "bm25": _finite(bm25, "bm25"), "tfidf": _finite(tfidf, "tfidf"),
        "coverage": _finite(coverage, "coverage"), "proximity": _finite(proximity, "proximity"),
        "position": _finite(1 / (1 + first) if first is not None else 0.0, "position"),
        "length": _finite(1 / (1 + math.log1p(len(terms))), "length"),
    }


def enriched_body(unit: MemoryUnit, markdown_title: str = "") -> str:
    """按需拼接 title、正文、标签和已审核 metadata 字段。

    Build enriched text on demand from title, content, tags, and reviewed metadata.
    """
    metadata = unit.system_metadata
    tags = [tag for tag in unit.tags
             if isinstance(tag, str) and tag != "extracted" and not tag.startswith("session_")]
    fields = [markdown_title, unit.content, *tags]
    for key in (
        "speaker", "observation_date", "target", "evidence", "dedup_temporal_reason",
        "dedup_time_basis", "trigger",
    ):
        value = metadata.get(key)
        if isinstance(value, str) and value:
            fields.append(value)
        elif isinstance(value, list):
            fields.extend(item for item in value if isinstance(item, str))
    for value in (unit.hierarchy.span_start, unit.hierarchy.span_end):
        if value is not None:
            fields.append(value.isoformat())
    return "\n".join(dict.fromkeys(part for part in fields if part))


@dataclass(frozen=True, slots=True)
class ProjectionDocument:
    """MemoryUnit 的请求局部文本/树投影，不是存储记录。

    Request-local text/tree projection of a MemoryUnit, not a stored record.
    """

    id: str
    text: str
    enriched_body: str
    enriched_text: str
    metadata_terms: tuple[str, ...]
    final_leaf: bool
    parent_id: str
    child_ids: tuple[str, ...]


def projection_document(unit: MemoryUnit) -> ProjectionDocument:
    """生成单个临时投影，不写索引或存储。 / Create one transient projection without writing an index or storage."""
    title_value = unit.system_metadata.get("md_title")
    title = title_value if isinstance(title_value, str) else ""
    return ProjectionDocument(
        id=unit.id, text=unit.content, enriched_body=enriched_body(unit),
        enriched_text=enriched_body(unit, title),
        metadata_terms=tuple(
            unit.system_metadata[key] for key in _BRIDGE_METADATA_KEYS
            if isinstance(unit.system_metadata.get(key), str)
        ),
        final_leaf=not unit.hierarchy.child_ids,
        parent_id=unit.hierarchy.parent_id or "",
        child_ids=tuple(unit.hierarchy.child_ids),
    )


class RequestUnitIndex:
    """使用有界 ID loader 的请求局部 MemoryUnit 缓存。

    Request-local MemoryUnit cache backed by a bounded-ID loader.
    """

    def __init__(self, loader: Callable[[list[str]], list[MemoryUnit]]) -> None:
        self._loader = loader
        self._units: dict[str, MemoryUnit] = {}
        self._missing: set[str] = set()

    def adopt(self, units: Iterable[MemoryUnit]) -> None:
        for unit in units:
            self._units.setdefault(unit.id, unit)

    def preload(self, unit_ids: Iterable[str]) -> None:
        fresh = [uid for uid in dict.fromkeys(unit_ids)
                 if uid not in self._units and uid not in self._missing]
        if not fresh:
            return
        loaded = self._loader(fresh)
        self.adopt(loaded)
        loaded_ids = {unit.id for unit in loaded}
        self._missing.update(uid for uid in fresh if uid not in loaded_ids)

    def find(self, unit_id: str) -> MemoryUnit | None:
        unit = self._units.get(unit_id)
        if unit is None and unit_id not in self._missing:
            self.preload([unit_id])
        return self._units.get(unit_id)

    def get(self, unit_id: str) -> MemoryUnit:
        unit = self.find(unit_id)
        if unit is None:
            raise ValidationError(f"multi-channel hierarchy node {unit_id} is missing")
        return unit

    @property
    def units(self) -> dict[str, MemoryUnit]:
        return self._units


class ProjectionDocuments(Mapping[str, ProjectionDocument]):
    """沿 child_ids 懒加载的投影 Mapping；不枚举 Scope。

    Projection mapping lazily loaded along child_ids without enumerating Scope.
    """

    def __init__(self, index: RequestUnitIndex) -> None:
        self._index = index
        self._cache: dict[str, ProjectionDocument] = {}

    def _find_with_children(self, unit_id: str) -> MemoryUnit | None:
        unit = self._index.find(unit_id)
        if unit is not None and unit.hierarchy.child_ids:
            self._index.preload(unit.hierarchy.child_ids)
        return unit

    def __contains__(self, unit_id: object) -> bool:
        return isinstance(unit_id, str) and self._find_with_children(unit_id) is not None

    def __getitem__(self, unit_id: str) -> ProjectionDocument:
        if unit_id not in self._cache:
            unit = self._find_with_children(unit_id)
            if unit is None:
                raise KeyError(unit_id)
            self._cache[unit_id] = projection_document(unit)
        return self._cache[unit_id]

    def __iter__(self):
        return iter(self._index.units)

    def __len__(self) -> int:
        return len(self._index.units)


class VisibleFinalLeaves(Mapping[str, MemoryUnit]):
    """无 children 且通过完整真源复核的最终叶视图。

    Final-leaf view without children and passing full source rechecks.
    """

    def __init__(self, index: RequestUnitIndex, query: ParsedQuery) -> None:
        self._index = index
        self._query = query
        self._cache: dict[str, MemoryUnit | None] = {}

    def _visible(self, unit_id: str) -> MemoryUnit | None:
        if unit_id not in self._cache:
            unit = self._index.find(unit_id)
            visible = None
            if (
                unit is not None
                and not unit.hierarchy.child_ids
                and is_retrieval_candidate(
                    unit, self._query, filters=self._query.recheck_filters,
                )
            ):
                visible = unit
            self._cache[unit_id] = visible
        return self._cache[unit_id]

    def __contains__(self, unit_id: object) -> bool:
        return isinstance(unit_id, str) and self._visible(unit_id) is not None

    def __getitem__(self, unit_id: str) -> MemoryUnit:
        unit = self._visible(unit_id)
        if unit is None:
            raise KeyError(unit_id)
        return unit

    def __iter__(self):
        for unit_id in tuple(self._index.units):
            if self._visible(unit_id) is not None:
                yield unit_id

    def __len__(self) -> int:
        return sum(1 for _ in self)


@dataclass
class RouteHit:
    """parent 物化后的叶候选及其全部 root 来源。 / Materialized leaf candidate and all originating route roots."""

    unit_id: str
    score: float
    roots: tuple[str, ...]
    parent_key: str
    evidence_key: str
    session_key: str = ""


@dataclass
class MaterializedRoute:
    """一条 parent 路线的叶命中和诊断。 / Leaf hits and diagnostics for one parent route."""

    hits: list[RouteHit] = field(default_factory=list)
    diagnostics: dict[str, int] = field(default_factory=dict)


def deduplicate_parents(parent_hits: Sequence[ScoredID]) -> list[ScoredID]:
    """同 root 保留最高分，再按分数和 ID 稳定排序。

    Keep the best score per root and sort deterministically by score and ID.
    """
    best: dict[str, ScoredID] = {}
    for hit in parent_hits:
        if hit.id not in best or hit.score > best[hit.id].score:
            best[hit.id] = hit
    return sorted(best.values(), key=lambda hit: (-hit.score, hit.id))


def descendants(
    documents: ProjectionDocuments, root_id: str,
    cache: dict[str, list[tuple[str, int]]] | None = None,
    *, diagnostics: dict[str, int] | None = None,
) -> list[tuple[str, int]]:
    """沿原生边展开最终叶；缺失 root/child 局部跳过并计数。

    Expand final leaves along native edges. Missing roots and children are
    skipped and counted; cycles, excessive depth, and excessive nodes still raise.
    """
    if cache is not None and root_id in cache:
        return cache[root_id]
    if root_id not in documents:
        if diagnostics is not None:
            diagnostics["missing_root_count"] = (
                diagnostics.get("missing_root_count", 0) + 1
            )
        if cache is not None:
            cache[root_id] = []
        return []
    result: list[tuple[str, int]] = []
    visited: set[str] = set()
    active: set[str] = set()

    def walk(unit_id: str, depth: int) -> None:
        if depth > _MAX_DEPTH:
            raise ValidationError("hierarchy exceeds maximum navigation depth")
        if len(visited) >= _MAX_NODES and unit_id not in visited:
            raise ValidationError("hierarchy exceeds maximum navigation nodes")
        if unit_id in active:
            raise ValidationError("hierarchy contains a navigation cycle")
        document = documents[unit_id]
        if unit_id not in visited:
            visited.add(unit_id)
        if document.final_leaf:
            result.append((unit_id, depth))
            return
        active.add(unit_id)
        for child_id in document.child_ids:
            if child_id not in documents:
                if diagnostics is not None:
                    diagnostics["missing_child_count"] = (
                        diagnostics.get("missing_child_count", 0) + 1
                    )
                continue
            walk(child_id, depth + 1)
        active.remove(unit_id)

    walk(root_id, 0)
    if cache is not None:
        cache[root_id] = result
    return result


def materialize_parents(
    documents: ProjectionDocuments, visible: VisibleFinalLeaves,
    leaf_scores: Mapping[str, float], parent_hits: Sequence[ScoredID], *,
    limit: int | None, descendants_cache: dict[str, list[tuple[str, int]]] | None = None,
) -> MaterializedRoute:
    """可见性先于叶上限，保留 parent diversity 与 evidence/session penalty。

    Apply visibility before leaf limits, retaining parent diversity and
    evidence/session penalties.
    """
    max_parent = max((hit.score for hit in parent_hits), default=0.0)
    max_leaf = max(leaf_scores.values(), default=0.0)
    candidates: dict[str, RouteHit] = {}
    roots: dict[str, list[str]] = defaultdict(list)
    choices: dict[str, tuple[str, str, str]] = {}
    missing_counts: dict[str, int] = {}
    expanded = 0
    for hit in parent_hits:
        found = descendants(
            documents, hit.id, descendants_cache, diagnostics=missing_counts,
        )
        expanded += len(found)
        for leaf_id, depth in found:
            parent_component = hit.score / max_parent * 0.65 ** depth if max_parent > 0 else 0.0
            leaf_component = (
                0.35 * leaf_scores.get(leaf_id, 0.0) / max_leaf
                if max_leaf > 0 else 0.0
            )
            score = parent_component + leaf_component
            choice = (hit.id, hit.id, "")
            current = candidates.get(leaf_id)
            if current is None:
                should_replace = True
            elif score > current.score:
                should_replace = True
            elif score == current.score and choice < choices[leaf_id]:
                should_replace = True
            else:
                should_replace = False
            if should_replace:
                candidates[leaf_id] = RouteHit(leaf_id, score, (), hit.id, hit.id)
                choices[leaf_id] = choice
            if hit.id not in roots[leaf_id] and len(roots[leaf_id]) < 4:
                roots[leaf_id].append(hit.id)
    hits = [
        RouteHit(uid, value.score, tuple(roots[uid]), value.parent_key,
                 value.evidence_key, value.session_key)
        for uid, value in candidates.items() if uid in visible
    ]
    hits.sort(key=lambda hit: (-hit.score, hit.unit_id))
    candidate_count = len(hits)
    reserved_count = 0
    if limit is not None and len(hits) > limit:
        best_by_parent: dict[str, str] = {}
        for hit in hits:
            best_by_parent.setdefault(hit.parent_key, hit.unit_id)
        by_id = {hit.unit_id: hit for hit in hits}
        reserved = sorted(best_by_parent.values(),
                          key=lambda uid: (-by_id[uid].score, uid))[:limit]
        reserved_count = len(reserved)
        selected = list(reserved)
        remaining = set(by_id) - set(selected)
        evidence_counts = Counter(by_id[uid].evidence_key for uid in selected)
        session_counts = Counter(by_id[uid].session_key for uid in selected)
        while remaining and len(selected) < limit:
            def adjusted_key(uid: str) -> tuple[float, float, str]:
                hit = by_id[uid]
                penalty = (
                    1
                    + 0.15 * evidence_counts[hit.evidence_key]
                    + 0.05 * session_counts[hit.session_key]
                )
                return (-hit.score / penalty, -hit.score, uid)

            chosen = min(remaining, key=adjusted_key)
            selected.append(chosen)
            remaining.remove(chosen)
            evidence_counts[by_id[chosen].evidence_key] += 1
            session_counts[by_id[chosen].session_key] += 1
        chosen_set = set(selected)
        hits = [hit for hit in hits if hit.unit_id in chosen_set]
    if limit is not None:
        hits = hits[:limit]
    return MaterializedRoute(hits, {
        "parent_hit_count": len(parent_hits), "expanded_lineage_rows": expanded,
        "unique_leaf_candidates": candidate_count, "leaf_count_after_limit": len(hits),
        "diversity_reserved_count": reserved_count,
        "missing_root_count": missing_counts.get("missing_root_count", 0),
        "missing_child_count": missing_counts.get("missing_child_count", 0),
    })


def speaker(unit: MemoryUnit) -> str:
    value = unit.system_metadata.get("speaker")
    return value if isinstance(value, str) else ""


def ordered_query_speakers(query: str, units: Mapping[str, MemoryUnit]) -> tuple[str, ...]:
    mentioned = []
    for name in {speaker(unit) for unit in units.values() if len(speaker(unit)) >= 2}:
        match = re.search(rf"(?<!\w){re.escape(name)}(?!\w)", query, re.IGNORECASE)
        if match:
            mentioned.append((match.start(), name))
    return tuple(name for _, name in sorted(mentioned))


def speaker_scope(query: str, units: Mapping[str, MemoryUnit]) -> str | None:
    names = ordered_query_speakers(query, units)
    if not names:
        return None
    terms = {term.lower() for term in re.findall(r"\b\w+\b", query)}
    if len(names) > 1 and terms & _FEEDBACK_MARKERS:
        return None
    return names[0]


class RequestTextAnalysis:
    """一组已读可见叶上的 bare/enriched BM25 与 n-gram 局部索引。

    Bare/enriched BM25 and n-gram indexes over a set of read visible leaves.
    """

    def __init__(
        self, units: Mapping[str, MemoryUnit], *,
        analysis_cache: LexicalAnalysisCache | None = None,
    ) -> None:
        self.units = dict(units)
        self.cache = analysis_cache if analysis_cache is not None else {}
        self.bare = BM25RequestIndex({uid: unit.content for uid, unit in self.units.items()},
                                     analysis_cache=self.cache)
        self.enriched = BM25RequestIndex(
            {uid: enriched_body(unit, _title(unit)) for uid, unit in self.units.items()},
            analysis_cache=self.cache,
        )
        texts = {uid: enriched_body(unit, _title(unit)) for uid, unit in self.units.items()}
        self.char = NGramRequestIndex(texts, kind="char")
        self.word = NGramRequestIndex(texts, kind="word")

    def traditional(self, query: str, unit_ids: Sequence[str]) -> dict[str, dict[str, float]]:
        ids = list(dict.fromkeys(unit_ids))
        bm25 = self.bare.scores_for(query, ids, include_zero=True)
        tfidf = self.bare.tfidf_cosine_for(query, ids)
        return {
            uid: traditional_text_features(
                query, self.units[uid].content, bm25=bm25.get(uid, 0.0),
                tfidf=tfidf[uid], analysis_cache=self.cache,
            ) for uid in ids
        }

    def compute_precut_features(
        self, query: str, candidate_ids: Sequence[str],
    ) -> MultiChannelPrecutFeatures:
        """用独立 enriched 叶反馈种子计算 precut 特征，不使用 gold。

        Compute precut features from independent enriched-leaf feedback seeds without gold.
        """
        ids = list(dict.fromkeys(candidate_ids))
        ranked = self.enriched.rank(query)
        visible_ranked = [(hit.id, hit.score) for hit in ranked if hit.id in self.units]
        tail_documents = self._diverse_documents(query, visible_ranked)
        head_documents = visible_ranked[:8]
        tail_feedback, tail_terms = self._feedback(query, ids, tail_documents)
        head_feedback, head_terms = self._feedback(query, ids, head_documents)
        diverse_query, diverse_terms = self._expanded_query(query, tail_documents)
        mentioned = set(ordered_query_speakers(query, self.units))
        return MultiChannelPrecutFeatures(
            speaker_match={
                uid: float(bool(mentioned) and speaker(self.units[uid]) in mentioned)
                for uid in ids
            },
            tail_feedback=tail_feedback, head_feedback=head_feedback,
            leaf_char=self.char.scores(query, ids),
            diverse_leaf_word=self.word.scores(diverse_query, ids),
            diagnostics={
                "tail_feedback_document_count": len(tail_documents),
                "head_feedback_document_count": len(head_documents),
                "tail_feedback_term_count": tail_terms,
                "head_feedback_term_count": head_terms,
                "diverse_feedback_term_count": len(diverse_terms),
                "query_speaker_count": len(mentioned),
            },
        )

    def _diverse_documents(
        self, query: str, ranked: Sequence[tuple[str, float]],
    ) -> list[tuple[str, float]]:
        remaining = list(ranked)
        scope = speaker_scope(query, self.units)
        if scope is not None:
            scoped = [row for row in remaining if speaker(self.units[row[0]]) == scope]
            if scoped:
                remaining = scoped
        vectors = self.enriched.tfidf_vectors([uid for uid, _ in remaining])
        norms = {uid: math.sqrt(sum(value * value for value in vector.values()))
                 for uid, vector in vectors.items()}

        def cosine(left: str, right: str) -> float:
            if not norms[left] or not norms[right]:
                return 0.0
            common = vectors[left].keys() & vectors[right].keys()
            numerator = sum(vectors[left][term] * vectors[right][term] for term in common)
            return numerator / (norms[left] * norms[right])

        selected = []
        while remaining and len(selected) < 8:
            def key(item: tuple[str, float]) -> tuple[float, float, str]:
                uid, score = item
                similarity = max((cosine(uid, chosen) for chosen, _ in selected), default=0.0)
                adjusted = score / (1 + 1.5 * similarity)
                return (-adjusted, -score, uid)

            chosen = min(remaining, key=key)
            selected.append(chosen)
            remaining.remove(chosen)
        return selected

    def _expanded_query(
        self, query: str, documents: Sequence[tuple[str, float]],
    ) -> tuple[str, tuple[str, ...]]:
        original_terms = lexical_query_tokens(query, raw_if_empty=True)
        original = set(original_terms)
        maximum = max((score for _, score in documents), default=0.0)
        weights: Counter[str] = Counter()
        if maximum > 0:
            for rank, (uid, score) in enumerate(documents, start=1):
                length = max(self.enriched.length(uid), 1)
                for term, frequency in self.enriched.term_frequencies(uid).items():
                    if term in original:
                        continue
                    if term in _FEEDBACK_STOPWORDS:
                        continue
                    if len(term) < 3:
                        continue
                    if any(char.isdigit() for char in term):
                        continue
                    weights[term] += (
                        score / maximum / rank * math.sqrt(frequency / length)
                        * self.enriched.idf.get(term, 0.0)
                    )
        selected = tuple(sorted(
            weights, key=lambda term: (-weights[term], -self.enriched.idf.get(term, 0.0), term),
        )[:10])
        if not selected:
            return query, ()
        return " ".join([*original_terms, *original_terms, *selected]), selected

    def _feedback(
        self, query: str, candidate_ids: Sequence[str],
        seeds: Sequence[tuple[str, float]],
    ) -> tuple[dict[str, dict[str, float]], int]:
        expanded, terms = self._expanded_query(query, seeds)
        result = {uid: dict.fromkeys(_FEEDBACK_KEYS, 0.0) for uid in candidate_ids}
        if not terms:
            return result, 0
        bm25 = self.enriched.scores_for(expanded, candidate_ids, include_zero=True)
        tfidf = self.enriched.tfidf_cosine_for(expanded, candidate_ids)
        query_terms = lexical_query_tokens(expanded, raw_if_empty=True)
        for uid in candidate_ids:
            features = traditional_text_features(
                expanded, enriched_body(self.units[uid], _title(self.units[uid])),
                bm25=bm25.get(uid, 0.0), tfidf=tfidf[uid], query_terms=query_terms,
                analysis_cache=self.cache,
            )
            result[uid] = {
                "feedback_leaf_bm25": features["bm25"],
                "feedback_leaf_tfidf": features["tfidf"],
                "feedback_leaf_coverage": features["coverage"],
            }
        return result, len(terms)


def _title(unit: MemoryUnit) -> str:
    value = unit.system_metadata.get("md_title")
    return value if isinstance(value, str) else ""


def parent_features(
    query: str, leaf_roots: Mapping[str, Sequence[str]], index: RequestUnitIndex,
    *, analysis_cache: LexicalAnalysisCache | None = None,
) -> dict[str, dict[str, float]]:
    """在本次已读 root 池上计算 parent BM25/coverage/proximity/rank 最大值。

    Compute maximum parent BM25/coverage/proximity/rank over the read root pool.
    """
    root_ids = list(dict.fromkeys(root for roots in leaf_roots.values() for root in roots))
    index.preload(root_ids)
    roots: dict[str, MemoryUnit] = {}
    for uid in root_ids:
        unit = index.find(uid)
        if unit is not None:
            roots[uid] = unit
    if not roots:
        return {uid: _zero_parent() for uid in leaf_roots}
    cache = analysis_cache if analysis_cache is not None else {}
    texts = {uid: enriched_body(unit, _title(unit)) for uid, unit in roots.items()}
    readable_ids = list(texts)
    bm25_index = BM25RequestIndex(texts, analysis_cache=cache)
    ranked_rows: dict[str, dict[str, float]] = {}
    for rank, hit in enumerate(bm25_index.rank(query), start=1):
        features = traditional_text_features(
            query, texts[hit.id], bm25=hit.score, tfidf=0.0, analysis_cache=cache,
        )
        ranked_rows[hit.id] = {
            "parent_bm25": features["bm25"], "parent_coverage": features["coverage"],
            "parent_proximity": features["proximity"], "parent_rank": 1.0 / rank,
        }
    result = {}
    for leaf_id, parents in leaf_roots.items():
        rows = [ranked_rows[root_id] for root_id in parents if root_id in ranked_rows]
        result[leaf_id] = {
            name: max((row[name] for row in rows), default=0.0)
            for name in ("parent_bm25", "parent_coverage", "parent_proximity", "parent_rank")
        }
    return result


def _zero_parent() -> dict[str, float]:
    return {
        "parent_bm25": 0.0,
        "parent_coverage": 0.0,
        "parent_proximity": 0.0,
        "parent_rank": 0.0,
    }
