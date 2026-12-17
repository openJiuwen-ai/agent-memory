# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""评测对内核的兼容适配。仅访问本轮运行时，所有临时方法在退出时还原。"""

import logging
from contextlib import ExitStack, contextmanager
from functools import partial
from inspect import signature
from time import perf_counter
from typing import Any

from jiuwen_memory.common.type_def.retrieval import RecallChannel, RetrievalPipeline
from jiuwen_memory.retrieval.query_parser_impl.simple_query_parser import SimpleQueryParser

from .artifacts import to_jsonable
from .no_source import (
    SourceObservationError,
    assert_no_source,
    no_source_extraction,
    replace_method,
)
from .types import DegradedRetrievalError


def _parse_with_vector(parse, query):
    # SimpleQueryParser 会吞掉 embed_query 异常并撤掉向量通道，不会填充 result.errors。
    parsed = parse(query)
    if parsed.rewrite_status != "no_intent" and RecallChannel.VECTOR not in parsed.channels:
        raise DegradedRetrievalError({RecallChannel.VECTOR.value})
    return parsed


class EvaluationObserver:
    def __init__(self, api: Any) -> None:
        engine = getattr(api, "_engine", None)
        self._retriever = getattr(engine, "_retriever", None)
        self.evolver = getattr(engine, "_evolver", None)
        pipeline = getattr(engine, "_pipeline", None)
        if pipeline is not None:
            # LongMemEval 不指定 memory_type，其他动态路由无法提前确定写入实例。
            default = getattr(pipeline, "default_write_binding", None)
            if not callable(default) or getattr(pipeline, "route_key", None) != "memory_type":
                raise SourceObservationError("no-source 无法确定动态写入管线的原文存储")
            binding = default()
            if binding is None:
                raise SourceObservationError("no-source 无法确定当前写入管线的演进器")
            self.evolver = binding.evolver
            retriever = getattr(binding, "retriever", None)
            if retriever is not None:
                self._retriever = retriever
        # 必须观测本次写入使用的原文存储，正排 KV 不一定与它共用实例。
        self.message_store = getattr(self.evolver, "message_store", None)
        if self.message_store is None:
            self.message_store = getattr(self.evolver, "_message_store", None)
        if not callable(getattr(self.message_store, "scan", None)):
            raise SourceObservationError("no-source 需要演进器提供可扫描的原文 message_store")

    def extraction(self):
        return no_source_extraction(self.evolver)

    def check_query_embedding(self, stack: ExitStack) -> None:
        """仅适配本轮内置解析器，保留自定义解析和主动关闭向量检索的语义。"""
        get_parsers = getattr(self._retriever, "query_parsers", None)
        parsers = get_parsers() if callable(get_parsers) else None
        for parser in parsers or ():
            if getattr(parser.parse, "__func__", None) is not SimpleQueryParser.parse:
                continue
            if getattr(parser, "_embedder", None) is not None:
                checked = partial(_parse_with_vector, parser.parse)
                stack.enter_context(replace_method(parser, "parse", checked))

    def check_source(self, scope, units, direct_ids: set[str]) -> None:
        assert_no_source(self.message_store, scope, units, direct_ids)

    def install_pre_dedup_capture(self, stack: ExitStack, records: list[dict]) -> bool:
        """Observe extractor output before Evolver dedup without changing it."""
        extractor = getattr(self.evolver, "_extractor", None)
        original_build_units = getattr(extractor, "_build_units", None)
        try:
            signature(original_build_units).bind([], [])
        except (TypeError, ValueError):
            return False

        def captured_build_units(candidates, source_units):
            memory_units = original_build_units(candidates, source_units)
            records.append(
                {
                    "call_index": len(records),
                    "candidates": to_jsonable(candidates),
                    "source_units": to_jsonable(source_units),
                    "memory_units": to_jsonable(memory_units),
                }
            )
            return memory_units

        try:
            stack.enter_context(replace_method(extractor, "_build_units", captured_build_units))
        except (AttributeError, TypeError):
            return False
        return True

    @contextmanager
    def capture_recall(self, enabled: bool):
        """仅串行测量内部召回，线程池中的查询不得改写共享 storage。"""
        calls = []
        if not enabled:
            yield calls
            return

        def timed_recall(*args, **kwargs):
            started = perf_counter()
            result = original(*args, **kwargs)
            calls.append(((perf_counter() - started) * 1000.0, result))
            return result

        with ExitStack() as stack:
            try:
                storage = self._retriever.storage
                preferred = getattr(storage, "preferred_retrieval_pipeline", None)
                pipeline = preferred() if preferred else RetrievalPipeline.RECALL_GET_RANK
                method = {
                    RetrievalPipeline.RECALL_GET_RANK: "recall",
                    RetrievalPipeline.RECALL_AND_GET_RANK: "recall_and_get",
                    RetrievalPipeline.RETRIEVE: "retrieve",
                }[pipeline]
                original = getattr(storage, method)
                stack.enter_context(replace_method(storage, method, timed_recall))
            except Exception as exc:
                # 仅隔离可选计时的安装错误，公开 search 的异常仍由调用方处理。
                logging.getLogger(__name__).debug("跳过内部召回计时: %s", type(exc).__name__)
            yield calls
