# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""最小实现：:class:`~storage.fulltext.FulltextStore` 的纯内存全文存储。

按 scope 原生隔离（scope 折成命名空间键），用词重叠计分模拟 BM25 的 top-k
召回。分词复用注入的 :class:`~common.tokenizer.base.Tokenizer`，与构建侧同一
实例即同词表。无外部依赖。
"""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from threading import Lock

from jiuwen_memory.common.errors import ConflictError, NotFoundError
from jiuwen_memory.common.tokenizer import Tokenizer
from jiuwen_memory.common.tokenizer.base import TokenizerProducer
from jiuwen_memory.common.type_def import (
    Scope,
    evaluate,
    filter_field_metadata_key,
    matches_filter_value,
)
from jiuwen_memory.storage.base import StoreType
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.fulltext import FulltextProducer, FulltextStore
from jiuwen_memory.storage.types import Document, ScoredID, TextQuery

_ScopeKey = tuple[str, str, str, str, str]


def _skey(scope: Scope) -> _ScopeKey:
    """把 scope 折成可哈希的命名空间键（隔离单位）。"""
    return (scope.org, scope.space, scope.user, scope.agent, scope.session)


class InMemoryFulltextStore(FulltextStore):
    """纯内存全文存储：按 scope 隔离，词重叠计分模拟 BM25 的 top-k 召回。"""

    def __init__(self, tokenizer: Tokenizer) -> None:
        self._tokenizer = tokenizer
        self._docs: dict[_ScopeKey, dict[str, Document]] = defaultdict(dict)
        self._tokens: dict[_ScopeKey, dict[str, list[str]]] = defaultdict(dict)
        self._lock = Lock()

    def _snapshot(self, scope: Scope) -> list[tuple[Document, list[str]]]:
        # Documents and tokens must come from the same index revision.
        with self._lock:
            key = _skey(scope)
            tokens = self._tokens.get(key, {})
            return [(doc, tokens[doc_id]) for doc_id, doc in self._docs.get(key, {}).items()]

    def store_type(self) -> StoreType:
        return StoreType.FULLTEXT

    def health(self) -> None:
        return None

    def capabilities(self) -> frozenset[StoreCapability]:
        # 内存后端在 top-k 截断前逐条求值 filters，可作共享索引的前置过滤内层。
        return frozenset(
            {StoreCapability.SHARD_PREFILTER, StoreCapability.UNIT_RECORD_LOOKUP}
        )

    def insert(self, scope: Scope, docs: list[Document]) -> None:
        key = _skey(scope)
        for doc in docs:
            owned = deepcopy(doc)
            tokens = list(self._tokenizer.tokenize(owned.text))
            with self._lock:
                bucket = self._docs[key]
                if owned.id in bucket:
                    raise ConflictError("document", owned.id)
                bucket[owned.id] = owned
                self._tokens[key][owned.id] = tokens

    def update(self, scope: Scope, docs: list[Document]) -> None:
        key = _skey(scope)
        for doc in docs:
            owned = deepcopy(doc)
            tokens = list(self._tokenizer.tokenize(owned.text))
            with self._lock:
                bucket = self._docs[key]
                if owned.id not in bucket:
                    raise NotFoundError("document", owned.id)
                bucket[owned.id] = owned
                self._tokens[key][owned.id] = tokens

    def delete(self, scope: Scope, ids: list[str]) -> None:
        key = _skey(scope)
        with self._lock:
            for doc_id in ids:
                self._docs[key].pop(doc_id, None)
                self._tokens[key].pop(doc_id, None)

    def get(self, scope: Scope, ids: list[str]) -> list[Document]:
        with self._lock:
            bucket = self._docs.get(_skey(scope), {})
            return [deepcopy(bucket[i]) for i in ids if i in bucket]

    def record_ids_for_units(
        self, scope: Scope, unit_ids: list[str]
    ) -> dict[str, list[str]]:
        """按 ``metadata.unit_id`` 找出该记忆的全部记录 id（F09 D16）。"""
        wanted = set(unit_ids)
        out: dict[str, list[str]] = {}
        for doc, _ in self._snapshot(scope):
            unit_id = doc.metadata.get("unit_id")
            if isinstance(unit_id, str) and unit_id in wanted:
                out.setdefault(unit_id, []).append(doc.id)
        return out

    def search(self, scope: Scope, query: TextQuery) -> list[ScoredID]:
        q_tokens = self._tokenizer.tokenize(query.text)
        if not q_tokens:
            return []
        q_set = set(q_tokens)
        scored: list[ScoredID] = []
        for doc, tokens in self._snapshot(scope):
            if not tokens:
                continue
            metadata = doc.metadata
            if not evaluate(query.filters, lambda clause: matches_filter_value(
                metadata.get(filter_field_metadata_key(clause.field)), clause
            )):
                continue
            hits = sum(1 for t in tokens if t in q_set)
            if hits:
                scored.append(
                    ScoredID(id=doc.id, score=hits / len(tokens), scope=scope)
                )
        scored.sort(key=lambda s: s.score, reverse=True)
        return scored[: query.top_k]


# -- 注册到 FulltextProducer（实现自注册，新增无需改 producer/build_kernel） -------- #



@FulltextProducer.register(
    "memory", config_inspectors={"at_rest_locations": lambda config: {}}
)
def _build(config):
    # Tokenizer 经 TokenizerProducer 自取（缺省 whitespace），与索引/查询侧共享同一实例。
    return InMemoryFulltextStore(TokenizerProducer.dep(config, default="whitespace"))
