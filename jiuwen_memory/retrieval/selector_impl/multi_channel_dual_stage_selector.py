# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""multi-channel head/tail 双段选择插件。 / Multi-channel head/tail dual-stage selector."""

from __future__ import annotations

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.multi_channel_selection import (
    current_multi_channel_selection,
    dual_stage_select,
)
from jiuwen_memory.common.type_def import ScoredMemoryUnit
from jiuwen_memory.retrieval.base import RetrievalOperatorType
from jiuwen_memory.retrieval.selector import Selector, SelectorProducer
from jiuwen_memory.retrieval.types import RetrievalQuery


class MultiChannelDualStageSelector(Selector):
    """消费请求局部 prepared scores，不访问 KV，也不原地修改候选。

    Consume request-local prepared scores without KV access or mutating the
    input candidates.
    """

    def operator_type(self) -> RetrievalOperatorType:
        return RetrievalOperatorType.SELECTOR

    def health(self) -> None:
        return None

    def select(
        self, survivors: list[ScoredMemoryUnit], query: RetrievalQuery,
    ) -> list[ScoredMemoryUnit]:
        context = current_multi_channel_selection()
        prepared = context.prepared
        survivor_ids = [candidate.unit_id for candidate in survivors]
        if (len(set(survivor_ids)) != len(survivor_ids)
                or set(survivor_ids) != {item.unit_id for item in prepared.candidates}):
            raise ValidationError(
                "multi-channel selector survivors do not match prepared candidates"
            )
        return dual_stage_select(prepared, context.initial, context.budget)


@SelectorProducer.register("multi_channel_dual_stage")
def _build(config) -> MultiChannelDualStageSelector:
    """构造无状态选择器。 / Build the stateless selector."""
    return MultiChannelDualStageSelector()
