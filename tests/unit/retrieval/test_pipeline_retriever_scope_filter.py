"""PipelineRetriever 透传输入 Scope 与 get_for_recall 物化契约单测。"""

from __future__ import annotations

import pytest

from jiuwen_memory.common.type_def import (
    ParsedQuery,
    RecallResult,
    RetrievalPipeline,
    Scope,
)
from jiuwen_memory.retrieval.retriever_impl.pipeline_retriever import PipelineRetriever
from jiuwen_memory.retrieval.types import RecallChannel, RetrievalQuery

pytestmark = pytest.mark.unit

FULL_SCOPE = Scope(org="local", space="proj-a", user="u1", agent="a1", session="s1")
SPACE_SCOPE = Scope(org="local", space="proj-a")


class _ScopeRecordingStorage:
    """记录召回入口收到的 scope，其余返回空。"""

    def __init__(self, pipeline: RetrievalPipeline = RetrievalPipeline.RECALL_AND_GET_RANK) -> None:
        self._pipeline = pipeline
        self.received_scopes: list[Scope] = []

    def preferred_retrieval_pipeline(self) -> RetrievalPipeline:
        return self._pipeline

    def recall(self, scope, query, *, channels, recall_limit):
        _ = (query, channels, recall_limit)
        self.received_scopes.append(scope)
        return RecallResult(batches=[])

    def recall_and_get(self, scope, query, *, channels, recall_limit):
        _ = (query, channels, recall_limit)
        self.received_scopes.append(scope)
        return RecallResult(batches=[])

    @staticmethod
    def get(scope, unit_ids):
        _ = (scope, unit_ids)
        return []

    @staticmethod
    def get_for_recall(scope, unit_ids):
        _ = (scope, unit_ids)
        return []


class _SimpleParser:
    @staticmethod
    def parse(query) -> ParsedQuery:
        return ParsedQuery(raw=query.text, channels=[RecallChannel.DOCUMENT])


class _EmptyFuser:
    @staticmethod
    def fuse(query, candidates):
        _ = (query, candidates)
        return []


class _EmptyDiscloser:
    @staticmethod
    def disclose(query, candidates, units, level, max_tokens=None):
        _ = (query, candidates, units, level, max_tokens)
        return []


def _build_retriever(storage: _ScopeRecordingStorage) -> PipelineRetriever:
    return PipelineRetriever(
        parser=_SimpleParser(),
        fuser=_EmptyFuser(),
        discloser=_EmptyDiscloser(),
        unit_reader=None,
        domain_store=storage,
        doc_mode=True,
    )


def test_default_pipeline_preserves_input_scope_without_rewriting() -> None:
    storage = _ScopeRecordingStorage()
    retriever = _build_retriever(storage)

    retriever.retrieve(FULL_SCOPE, RetrievalQuery(text="hello"))
    retriever.retrieve(SPACE_SCOPE, RetrievalQuery(text="hello"))

    assert storage.received_scopes == [FULL_SCOPE, SPACE_SCOPE]


def test_real_composite_domain_store_materializes_cross_principal_in_recall_get_rank_and_reader(
    tmp_path,
) -> None:
    """真实 CompositeDomainStore 下 RECALL_GET_RANK 与 SchemaTemporalReader 均走 get_for_recall。"""
    from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import (
        WhitespaceTokenizer,
    )
    from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.retrieval.discloser_impl.truncating_discloser import TruncatingDiscloser
    from jiuwen_memory.retrieval.fuser_impl.rrf_fuser import RRFFuser
    from jiuwen_memory.retrieval.schema_temporal.reader import SchemaTemporalReader
    from jiuwen_memory.storage.domain_store_impl.composite_domain_store import (
        CompositeDomainStore,
    )
    from jiuwen_memory.storage.domain_store_impl.shadow_recaller import ShadowRecaller
    from jiuwen_memory.storage.markdown_impl.local_markdown_store import LocalMarkdownStore
    from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex
    from jiuwen_memory.storage.store_manager_impl.composite_store_manager import (
        CompositeStoreManager,
    )

    tokenizer = WhitespaceTokenizer()
    shadow = SqliteDocumentShadowIndex(
        db_path=str(tmp_path / "shadow.db"),
        tokenizer=tokenizer,
    )
    markdown = LocalMarkdownStore(root=str(tmp_path / "docs"))
    manager = CompositeStoreManager(
        markdown=markdown,
        shadow_index=shadow,
    )
    try:
        domain = CompositeDomainStore(
            manager=manager,
            preferred_pipeline=RetrievalPipeline.RECALL_GET_RANK,
            write_document=True,
        )
        domain.bind_recallers([ShadowRecaller(manager)])
        ordinary = Scope(
            org="local", space="proj-a", user="alice", agent="main_agent", session="s1",
        )
        project = Scope(org="local", space="proj-a")
        domain.add(
            ordinary,
            [
                MemoryUnit(
                    id="doc-u1",
                    scope=ordinary,
                    tier=MemoryTier.SEMANTIC,
                    segments=[Segment(content="release checklist milestone alpha")],
                    system_metadata={"memory_class": "long_term_memory", "project": "proj-a"},
                ),
            ],
        )

        # 1. RECALL_GET_RANK 路径必须用 get_for_recall 物化纯空间 Scope 的跨主体命中
        class _TokenParser:
            @staticmethod
            def parse(query) -> ParsedQuery:
                return ParsedQuery(
                    raw=query.text,
                    tokens=query.text.split(),
                    scalar_filters=query.filters,
                    channels=[RecallChannel.DOCUMENT],
                )

        retriever = PipelineRetriever(
            parser=_TokenParser(),
            fuser=RRFFuser(),
            discloser=TruncatingDiscloser(),
            unit_reader=None,
            domain_store=domain,
            doc_mode=True,
        )
        res = retriever.retrieve(
            project,
            RetrievalQuery(
                text="release checklist",
                filters={"system_metadata.project": {"in": ["", "proj-a"]}},
            ),
        )
        assert not res.errors, f"RECALL_GET_RANK 不应出现 MissingMemoryUnit: {res.errors}"
        assert [item.unit_id for item in res.items] == ["doc-u1"]

        # 2. SchemaTemporalReader.load_units 在纯空间 Scope 下同样走 get_for_recall
        reader = SchemaTemporalReader(domain_store=domain)
        loaded = reader.load_units(project, ["doc-u1"])
        assert list(loaded) == ["doc-u1"]
        # 对照：普通点读 domain.get 仍保持严格 5 维隔离
        assert domain.get(project, ["doc-u1"]) == []
    finally:
        shadow.close()


def test_routing_domain_store_forwards_get_for_recall_to_active_domain() -> None:
    """RoutingDomainStore 必须转发 get_for_recall 到当前 active DomainStore，不退化为 get。"""
    from jiuwen_memory.config.routing import ActiveRouter, RoutingDomainStore

    class _NullConfigSource:
        @staticmethod
        def fetch(_key: str):
            return None

    class _ActiveDomain:
        def __init__(self) -> None:
            self.recall_calls: list[tuple[Scope, list[str]]] = []
            self.get_calls: list[tuple[Scope, list[str]]] = []

        def get(self, scope, unit_ids, **_kwargs):
            self.get_calls.append((scope, list(unit_ids)))
            return []

        def get_for_recall(self, scope, unit_ids, **_kwargs):
            self.recall_calls.append((scope, list(unit_ids)))
            return []

    class _ActiveManager:
        def __init__(self, domain) -> None:
            self._domain = domain

        def domain_store(self, _name: str = "default"):
            return self._domain

    active_domain = _ActiveDomain()
    router = ActiveRouter(
        namespace="store_manager",
        instances={"a": _ActiveManager(active_domain)},
        config_source=_NullConfigSource(),  # type: ignore[arg-type]
        default_name="a",
    )
    routed = RoutingDomainStore(router)

    target = Scope(org="local", space="proj-a")
    routed.get_for_recall(target, ["u1", "u2"])

    assert active_domain.recall_calls == [(target, ["u1", "u2"])]
    assert active_domain.get_calls == []
