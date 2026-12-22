"""Shared deterministic fixtures for agent-memory tests."""

from __future__ import annotations

import ast
import functools
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import pytest

from jiuwen_memory.common.chunker.chunker_impl.fixed_window_chunker import FixedWindowChunker
from jiuwen_memory.common.embedder.embedder_impl.hashing_embedder import HashingEmbedder
from jiuwen_memory.common.feature_extractor.feature_extractor_impl.keyword_feature_extractor import (  # noqa: E501
    KeywordFeatureExtractor,
)
from jiuwen_memory.common.reranker.reranker_impl.overlap_reranker import OverlapReranker
from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import WhitespaceTokenizer
from jiuwen_memory.common.type_def import RetrievalPipeline
from jiuwen_memory.common.type_def.memory import (
    LifecycleState,
    MemoryTier,
    MemoryUnit,
    Modality,
    Segment,
    Temporal,
)
from jiuwen_memory.common.type_def.scope import Scope
from jiuwen_memory.construction.index_builder_impl.hybrid_index_builder import HybridIndexBuilder
from jiuwen_memory.retrieval.discloser_impl.truncating_discloser import TruncatingDiscloser
from jiuwen_memory.retrieval.fuser_impl.rrf_fuser import RRFFuser
from jiuwen_memory.retrieval.query_parser_impl.simple_query_parser import SimpleQueryParser
from jiuwen_memory.retrieval.retriever_impl.pipeline_retriever import PipelineRetriever
from jiuwen_memory.retrieval.retriever_impl.unit_reader import UnitReader
from jiuwen_memory.storage.domain_store_impl import CompositeDomainStore
from jiuwen_memory.storage.domain_store_impl.keyword_recaller import KeywordRecaller
from jiuwen_memory.storage.domain_store_impl.vector_recaller import VectorRecaller
from jiuwen_memory.storage.fulltext_impl.in_memory_fulltext_store import InMemoryFulltextStore
from jiuwen_memory.storage.graph import GraphStore
from jiuwen_memory.storage.kv import KVStore
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.store_manager_impl import CompositeStoreManager
from jiuwen_memory.storage.vector import VectorStore
from jiuwen_memory.storage.vector_impl.in_memory_vector_store import InMemoryVectorStore

# -- CPython gh-106905：``ast.parse`` 不是线程安全的 --------------------------- #
# AST 构造期的递归深度计数是**解释器级全局量**，且错误路径漏掉了回退（CPython
# gh-106905，3.11/3.12 未修，仅在 3.13 及之后的补丁版本修好）。于是只要进程里
# 有两个线程同时解析源码，计数就会互相污染，让某个**与解析内容无关**的调用
# 抛出::
#
#     SystemError: AST constructor recursion depth mismatch (before=123, after=37)
#
# 本仓库多处在测试期解析源码（test_import_isolation、test_access_api_boundary、
# test_legacy_contract_coverage …），同时还有 HTTP 服务线程（test_http_*）与并发
# 用例在跑；CI 上已真实命中一次——``test_legacy_routes_are_fully_classified``
# 解析 handler.py 时被别的线程打断而误报红（同一提交在四处环境本地全绿）。
#
# 这里给进程内的 ``ast.parse`` 加锁并重试：锁把并发窗口关掉，重试兜住已进入竞态
# 的那一次。只对上述已知报文重试；SyntaxError 与其他 SystemError 原样上抛，
# 不掩盖真实错误；重试用尽后同样上抛。锁只在 ``ast.parse`` 内部持有，而解析过程
# 不会等待其他线程，因此不会引入新的死锁面。
_AST_RACE_MESSAGE = "AST constructor recursion depth mismatch"
_AST_PARSE_ATTEMPTS = 4
_AST_PARSE_LOCK = threading.RLock()


def _guard_ast_parse(parse: Callable[..., Any]) -> Callable[..., Any]:
    """把 ``ast.parse`` 换成「串行 + 重试」版本，原因见上方 gh-106905 说明。"""

    @functools.wraps(parse)
    def guarded(source: Any, *args: Any, **kwargs: Any) -> Any:
        for attempt in range(_AST_PARSE_ATTEMPTS):
            try:
                with _AST_PARSE_LOCK:
                    return parse(source, *args, **kwargs)
            except SystemError as exc:
                if _AST_RACE_MESSAGE not in str(exc) or attempt == _AST_PARSE_ATTEMPTS - 1:
                    raise
                time.sleep(0.01 * (attempt + 1))  # 让竞争线程先跑完再重试
        raise AssertionError("unreachable")  # pragma: no cover

    return guarded


@pytest.fixture(scope="session", autouse=True)
def _serialize_source_parsing() -> Any:
    """会话内加固 ``ast.parse``（CPython gh-106905，见上方说明）。"""
    original = ast.parse
    ast.parse = _guard_ast_parse(original)
    try:
        yield
    finally:
        ast.parse = original


@pytest.fixture
def built_component():
    """Look up a component assembled through the factory during this test."""
    from jiuwen_memory.common.factory.factory import Factory

    components = []

    def lookup(kind):
        return next(instance for instance in reversed(components) if isinstance(instance, kind))

    with Factory.observe_builds(components.append):
        yield lookup


@pytest.fixture
def managed_models():
    from jiuwen_memory.common.factory.factory import Factory
    from jiuwen_memory.config.model_runtime import ManagedLLM

    models = []

    def record(instance):
        if isinstance(instance, ManagedLLM):
            models.append(instance)

    with Factory.observe_builds(record):
        yield models


@pytest.fixture(autouse=True)
def _isolate_sdk_logging_configuration() -> Iterator[None]:
    with isolated_sdk_logging_configuration():
        yield


@contextmanager
def isolated_sdk_logging_configuration(*, keep_existing_router: bool = False) -> Iterator[None]:
    """隔离并恢复日志配置；共存测试可保留已安装的路由接收记录。"""
    from jiuwen_memory.common.log import base as log_base

    previous_state = log_base._LOGGING_STATE  # pylint: disable=protected-access
    roots = [logging.getLogger(name) for name in ("agent_memory", "jiuwen_memory")]
    snapshots = [
        {
            "logger": logger,
            "level": logger.level,
            "propagate": logger.propagate,
            "router_index": (
                logger.handlers.index(previous_state.router)
                if previous_state is not None
                and previous_state.router in logger.handlers
                else None
            ),
        }
        for logger in roots
    ]
    if previous_state is not None and not keep_existing_router:
        for logger in roots:
            logger.removeHandler(previous_state.router)
    for logger in roots:
        logger.setLevel(logging.NOTSET)
        logger.propagate = True
    log_base._LOGGING_STATE = None  # pylint: disable=protected-access

    try:
        yield
    finally:
        test_state = log_base._LOGGING_STATE  # pylint: disable=protected-access
        if test_state is not None and test_state is not previous_state:
            for logger in roots:
                logger.removeHandler(test_state.router)
            for handler in test_state.owned_handlers:
                handler.close()

        log_base._LOGGING_STATE = previous_state  # pylint: disable=protected-access
        for snapshot in snapshots:
            logger = snapshot["logger"]
            logger.setLevel(snapshot["level"])
            logger.propagate = snapshot["propagate"]
            router_index = snapshot["router_index"]
            if previous_state is not None and router_index is not None:
                logger.removeHandler(previous_state.router)
                logger.handlers.insert(
                    min(router_index, len(logger.handlers)), previous_state.router
                )


DEFAULT_SCOPE = Scope(org="acme", user="u1", agent="a1", session="s1")


def make_storage(
    *,
    kv: KVStore | None = None,
    vector: VectorStore | None = None,
    fulltext: InMemoryFulltextStore | None = None,
    graph: GraphStore | None = None,
    security: Any = None,
    pipeline: RetrievalPipeline = RetrievalPipeline.RECALL_GET_RANK,
) -> CompositeStoreManager:
    """CompositeStoreManager + 已绑定 default 数据面（Store拆分 F07 双面结构）。

    端口消费者直接持返回的 manager；数据面消费者经 ``manager.domain_store()``
    取 DomainStore。recallers 不在此装配——需召回的测试自建
    ``CompositeDomainStore`` 后 ``bind_recallers`` + ``bind_domain_store``。
    """
    manager = CompositeStoreManager(
        kv=kv, vector=vector, fulltext=fulltext, graph=graph, security=security
    )
    manager.bind_domain_store(
        CompositeDomainStore(manager=manager, preferred_pipeline=pipeline)
    )
    return manager


@dataclass
class RetrievalWorld:
    """A deterministic retrieval stack assembled from real in-memory components."""

    tokenizer: WhitespaceTokenizer
    embedder: HashingEmbedder
    kv: InMemoryKVStore
    vector: InMemoryVectorStore
    fulltext: InMemoryFulltextStore
    parser: SimpleQueryParser
    keyword: KeywordRecaller
    vector_recaller: VectorRecaller
    discloser: TruncatingDiscloser
    unit_reader: UnitReader
    retriever: PipelineRetriever


def make_world(rerank: bool = False) -> RetrievalWorld:
    tokenizer = WhitespaceTokenizer()
    embedder = HashingEmbedder(tokenizer)
    features = KeywordFeatureExtractor(tokenizer)
    kv = InMemoryKVStore()
    vector = InMemoryVectorStore()
    fulltext = InMemoryFulltextStore(tokenizer)
    storage = CompositeStoreManager(kv=kv, vector=vector, fulltext=fulltext)
    domain_store = CompositeDomainStore(
        manager=storage, preferred_pipeline=RetrievalPipeline.RECALL_GET_RANK
    )
    keyword = KeywordRecaller(storage)
    vector_recaller = VectorRecaller(storage)
    domain_store.bind_recallers([keyword, vector_recaller])
    storage.bind_domain_store(domain_store)
    parser = SimpleQueryParser(tokenizer, embedder, feature_extractor=features)
    discloser = TruncatingDiscloser()
    unit_reader = UnitReader(kv)
    reranker = OverlapReranker(tokenizer) if rerank else None
    retriever = PipelineRetriever(
        parser,
        RRFFuser(),
        discloser,
        unit_reader,
        reranker,
        domain_store=domain_store,
    )
    return RetrievalWorld(
        tokenizer,
        embedder,
        kv,
        vector,
        fulltext,
        parser,
        keyword,
        vector_recaller,
        discloser,
        unit_reader,
        retriever,
    )


def make_unit(
    uid: str,
    content: str,
    *,
    scope: Scope = DEFAULT_SCOPE,
    lifecycle: LifecycleState = LifecycleState.ACTIVE,
    t_event: datetime | None = None,
    t_valid: datetime | None = None,
    t_invalid: datetime | None = None,
    t_message: datetime | None = None,
    supersedes: str = "",
    tags: list[str] | None = None,
) -> MemoryUnit:
    return MemoryUnit(
        id=uid,
        scope=scope,
        tier=MemoryTier.SEMANTIC,
        segments=[Segment(content=content, source=Modality.TEXT)],
        temporal=Temporal(
            t_event=t_event, t_valid=t_valid, t_invalid=t_invalid, t_message=t_message
        ),
        supersedes=supersedes,
        tags=list(tags or []),
        lifecycle=lifecycle,
    )


def index_unit(world: RetrievalWorld, unit: MemoryUnit) -> None:
    """通过正式索引管线写入记忆，保持过滤元数据与真源一致。"""
    storage = CompositeStoreManager(kv=world.kv, vector=world.vector, fulltext=world.fulltext)
    builder = HybridIndexBuilder(
        storage, FixedWindowChunker(), world.embedder, layers_enabled=False,
    )
    builder.build([unit])


@pytest.fixture
def scope() -> Scope:
    return DEFAULT_SCOPE


@pytest.fixture
def world() -> RetrievalWorld:
    return make_world()


@pytest.fixture
def unit_factory() -> Callable[..., MemoryUnit]:
    return make_unit


@pytest.fixture
def index_unit_fn() -> Callable[[RetrievalWorld, MemoryUnit], None]:
    return index_unit



@pytest.fixture
def privacy_crypto():
    from jiuwen_memory.common.security.storage_sec.cryptography.cryptography_impl import (
        local_envelope,
    )

    return local_envelope.LocalEnvelopeCryptographyProvider(
        local_envelope.LocalKeyProvider(key_hex="11" * 32)
    )


@pytest.fixture
def privacy_factory(tmp_path, privacy_crypto):
    """Construct/reopen test-owned providers through their public configuration."""
    from jiuwen_memory.common.security.basic_sec.privacy.privacy_impl.regex import RegexPrivacy

    providers = []

    def create(**params):
        provider = RegexPrivacy(privacy_crypto, str(tmp_path / "private.sqlite"), **params)
        providers.append(provider)
        return provider

    yield create
    for provider in reversed(providers):
        provider.close()


@pytest.fixture
def privacy(privacy_factory):
    return privacy_factory()


@pytest.fixture
def privacy_state(tmp_path):
    from tests.support.privacy import PrivacyState

    state = PrivacyState(tmp_path / "private.sqlite")
    yield state
    state.close()
