# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""metadata 驱动的动态 LLM Extractor；无 prompt 时委托旧实现。

metadata 只写 prompt 的 **key**（引用 yml ``prompts.extract`` 段的命名 prompt），运行时
由 :class:`~construction.prompt_registry.PromptRegistry` 按 key 查真实文本发给 LLM。
子类覆盖 :meth:`parse_response` 解析 JSON、XML 等不同响应格式，对下游仍统一返回
``list[MemoryUnit]``。
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import replace

from jiuwen_memory.common.llm.base import LLM, LlmProducer
from jiuwen_memory.common.log import (
    get_logger,
    metadata_for_log,
)
from jiuwen_memory.common.type_def import MemoryUnit
from jiuwen_memory.common.type_def.chat import ChatMessage
from jiuwen_memory.construction.base import ExtractContext, OperatorType
from jiuwen_memory.construction.common import (
    importance_category_map_from_config,
    importance_category_prompt_enabled_from_config,
    reject_deprecated_llm_attempt_keys,
    strip_batch_reference_shell,
)
from jiuwen_memory.construction.extractor import Extractor, ExtractorProducer
from jiuwen_memory.construction.message_role import (
    DialogueActions,
    InvalidDialogueAction,
    filter_effective_units,
    is_procedural_units,
)
from jiuwen_memory.construction.prompt_guard import (
    CONTENT_MAX_UNIT_CHARS,
    chunk_unit,
)
from jiuwen_memory.construction.prompt_registry import PHASE_EXTRACT, PromptRegistry
from jiuwen_memory.construction.prompt_strategy import (
    EXTRACT_PROMPT_PREFIX,
    EXTRACTION_STRATEGY_KEY,
    copy_consolidation_prompts,
    parse_prompt_strategies,
)

from .llm_extractor import (
    _DEFAULT_EXTRACT_BATCH_SIZE,
    _SOURCE_PREFIX,
    ExtractionCandidate,
    ExtractorImpl,
    _format_context_block,
)
from .observation_time import observation_content, observation_sources

logger = get_logger(__name__)


class DynamicLLMExtractor(Extractor):
    """每个 ``_extract_prompt_<strategy>`` 执行一次对应抽取。

    metadata 中 ``_extract_prompt_<strategy>`` 的值是 prompt 的 **key**（引用 yml
    ``prompts.extract`` 段）；运行时按 key 查 :class:`PromptRegistry` 取真实文本作为
    system prompt 发给 LLM。registry 未配置或 key 缺失时回退把值本身当文本用
    （兼容内联文本）。子类覆盖 :meth:`parse_response` 解析 JSON、XML 等不同响应格式，
    对下游仍统一返回 ``list[MemoryUnit]``。
    """

    def __init__(
        self,
        llm: LLM,
        fallback: Extractor,
        *,
        prompt_registry: PromptRegistry | None = None,
        min_confidence: float = 0.5,
        max_attempts: int = 3,
        retry_backoff_ms: int = 1000,
        extract_batch_size: int = _DEFAULT_EXTRACT_BATCH_SIZE,
        importance_category_map: dict[str, str] | None = None,
        importance_category_prompt_enabled: bool = False,
    ) -> None:
        self._llm = llm
        self._fallback = fallback
        self._prompts = prompt_registry or PromptRegistry()
        self._helper = ExtractorImpl(
            llm=llm,
            min_confidence=min_confidence,
            max_attempts=max_attempts,
            retry_backoff_ms=retry_backoff_ms,
            extract_batch_size=extract_batch_size,
            importance_category_map=importance_category_map,
            importance_category_prompt_enabled=importance_category_prompt_enabled,
        )

    def operator_type(self) -> OperatorType:
        """返回算子类型 ``EXTRACTOR``。"""
        return OperatorType.EXTRACTOR

    def health(self) -> None:
        """探活：检查 LLM 与 fallback Extractor。"""
        self._llm.health()
        self._fallback.health()

    def supports_dialogue(self, units: list[MemoryUnit]) -> bool:
        if any(parse_prompt_strategies(u.system_metadata, EXTRACT_PROMPT_PREFIX) for u in units):
            # 子类可自定义响应协议，只有内置实现解析对话动作。
            return self.__class__ is DynamicLLMExtractor and self._helper.supports_dialogue(units)
        return self._fallback.supports_dialogue(units)

    def extract(
        self,
        units: list[MemoryUnit],
        *,
        context: ExtractContext | None = None,
    ) -> list[MemoryUnit]:
        """按 metadata 中的 prompt 策略抽取；无策略时委托 fallback。"""
        units = filter_effective_units(units, procedural=is_procedural_units(units))
        if not units:
            return []
        prompts: list[tuple[str, str]] = []
        for unit in units:
            prompts.extend(
                parse_prompt_strategies(unit.system_metadata, EXTRACT_PROMPT_PREFIX)
            )
        if not prompts:
            extracted = self._fallback.extract(units, context=context)
            copy_consolidation_prompts(units, extracted)
            return extracted

        accepted = self._helper.preprocess(units)
        if not accepted:
            return []
        result: list[MemoryUnit] = []
        seen: set[str] = set()
        successful_strategies = 0
        last_error: Exception | None = None
        for strategy, prompt_key in prompts:
            if strategy in seen:
                continue
            seen.add(strategy)
            try:
                built = self._extract_strategy(accepted, context, strategy, prompt_key)
            except InvalidDialogueAction:
                raise
            except Exception as exc:
                strategy_metadata = {"strategy": strategy, "prompt_key": prompt_key}
                logger.warning(
                    "Dynamic extractor metadata=%s failed: error_type=%s",
                    metadata_for_log(strategy_metadata),
                    type(exc).__name__,
                )
                last_error = exc
                continue
            successful_strategies += 1
            for unit in built:
                unit.system_metadata[EXTRACTION_STRATEGY_KEY] = strategy
            copy_consolidation_prompts(units, built)
            result.extend(built)
        if successful_strategies == 0 and last_error is not None:
            raise last_error
        return result

    def parse_response(
        self,
        response: str,
        sources: list[MemoryUnit],
        strategy: str,
        *,
        dialogue: DialogueActions | None = None,
    ) -> list[MemoryUnit]:
        """解析一次策略响应并转换为下游统一消费的 MemoryUnit 列表。

        默认实现按 JSON 解析。metadata prompt 负责约束响应格式；子类可解析任意内部
        结构，但必须在本方法边界内完成到 ``list[MemoryUnit]`` 的转换。
        """
        candidates = self._parse_json_candidates(response, sources, strategy, dialogue)
        return self._helper.build_units(candidates, sources)

    def _extract_strategy(
        self,
        units: list[MemoryUnit],
        context: ExtractContext | None,
        strategy: str,
        prompt_key: str,
    ) -> list[MemoryUnit]:
        """内容型完整消费：≤ 上限的 unit 合并单批调用；超限 unit 无损分批逐批调用。

        分片副本保留 id/元数据，候选仍回指原 unit；中段截断会静默漏事实
        （检视 P2），故超限内容一律分批而不截断。
        """
        built: list[MemoryUnit] = []
        normal = [u for u in units if len(u.content) <= CONTENT_MAX_UNIT_CHARS]
        if normal:
            built.extend(
                self._extract_strategy_once(normal, context, strategy, prompt_key)
            )
        for u in units:
            if len(u.content) > CONTENT_MAX_UNIT_CHARS:
                for copy in chunk_unit(u):
                    built.extend(
                        self._extract_strategy_once([copy], context, strategy, prompt_key)
                    )
        return built

    def _extract_strategy_once(
        self,
        units: list[MemoryUnit],
        context: ExtractContext | None,
        strategy: str,
        prompt_key: str,
    ) -> list[MemoryUnit]:
        # prompt_key 是引用 yml prompts.extract 段的 key；查 registry 取真实文本。
        # registry 未配置或 key 缺失时回退把 key 本身当文本用（兼容内联文本）。
        prompt = self._prompts.get(PHASE_EXTRACT, prompt_key)
        if prompt is None:
            prompt = prompt_key
        source_text = observation_sources(units, _SOURCE_PREFIX)
        context_block = _format_context_block(context)
        user_text = (
            f"strategy: {strategy}\n{source_text}"
            + (f"\n{context_block}" if context_block else "")
        )
        supports_dialogue = (
            self.__class__ is DynamicLLMExtractor and self._helper.supports_dialogue(units)
        )
        dialogue = context.dialogue if context and supports_dialogue else None
        if dialogue:
            # 分片保留原 ID。只缩小本次可用来源，动作结果仍写回本批共享的字典。
            complete = {}
            for unit in units:
                if dialogue.sources.get(unit.id) is not unit:
                    continue
                if observation_content(unit) == unit.content:
                    complete[unit.id] = unit
            dialogue = replace(dialogue, sources=complete)
            prompt += dialogue.prompt(dialogue.sources, self._prompts)
        messages = [
            ChatMessage(role="system", content=prompt),
            ChatMessage(role="user", content=user_text),
        ]
        if not supports_dialogue:
            return self.parse_response(self._helper.call_llm_with_retry(messages), units, strategy)

        def parse(response: str) -> list[MemoryUnit]:
            return self.parse_response(response, units, strategy, dialogue=dialogue)

        return self._helper.call_llm_with_retry(
            messages, parse_items=parse, dialogue=bool(dialogue and dialogue.sources),
        )

    def _parse_json_candidates(
        self,
        response: str,
        sources: list[MemoryUnit],
        strategy: str,
        dialogue: DialogueActions | None = None,
    ) -> list[ExtractionCandidate]:
        def build(items: list, forgotten: Collection[str] = ()) -> list[ExtractionCandidate]:
            resolved = [
                {**item, "source_id": strip_batch_reference_shell(str(item["source_id"]))}
                if isinstance(item, dict) and isinstance(item.get("source_id"), (int, str))
                else item
                for item in items
            ]
            return self._helper.build_candidates(resolved, sources, forgotten=forgotten)

        items = self._helper.parse_llm_response(response, require_complete_root=bool(dialogue))
        candidates = (
            dialogue.separate(items, dialogue.sources, build=build) if dialogue else build(items)
        )
        for candidate in candidates:
            candidate.metadata[EXTRACTION_STRATEGY_KEY] = strategy
        return candidates


@ExtractorProducer.register("dynamic_llm")
def _build(config):
    """装配 DynamicLLMExtractor；PromptRegistry 挂接共享 ConfigSource 以支持 prompt 晚绑定。"""
    reject_deprecated_llm_attempt_keys(config, "extractor")
    return DynamicLLMExtractor(
        llm=LlmProducer.dep(config, default="echo"),
        fallback=ExtractorProducer.dep(config, "fallback", default="keyword"),
        prompt_registry=PromptRegistry.from_config(config),
        min_confidence=config.get("extractor_min_confidence", 0.5),
        max_attempts=config.get("extractor_max_attempts", 3),
        retry_backoff_ms=config.get("extractor_retry_backoff", 1000),
        extract_batch_size=config.get("extract_batch_size", _DEFAULT_EXTRACT_BATCH_SIZE),
        importance_category_map=importance_category_map_from_config(config),
        importance_category_prompt_enabled=importance_category_prompt_enabled_from_config(config),
    )
