# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""multi-channel 二次重排插件：返回请求局部 head 分，不保存请求状态。

multi-channel rearrangement plugin: return request-local head scores without
storing request state on the shared instance.
"""

from __future__ import annotations

from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.multi_channel_selection import current_multi_channel_selection
from jiuwen_memory.common.reranker.base import Reranker, RerankerProducer
from jiuwen_memory.common.type_def import MemoryUnit


class MultiChannelRearrangementReranker(Reranker):
    """从当前 ContextVar 读取已准备分数；普通 rerank 调用会明确失败。

    Read prepared scores from the active ContextVar; ordinary rerank calls fail
    explicitly instead of falling back to lexical overlap.
    """

    def plugin_type(self) -> PluginType:
        return PluginType.RERANKER

    def health(self) -> None:
        return None

    def rerank(self, query: str, units: list[MemoryUnit]) -> list[float]:
        context = current_multi_channel_selection()
        scores = context.prepared.head_scores
        unit_ids = [unit.id for unit in units]
        if len(set(unit_ids)) != len(unit_ids) or set(unit_ids) != set(scores):
            raise ValidationError(
                "multi-channel rearrangement units do not match prepared candidates"
            )
        return [scores[unit_id] for unit_id in unit_ids]


@RerankerProducer.register("multi_channel_rearrangement")
def _build(config) -> MultiChannelRearrangementReranker:
    """构造无状态插件；配置参数不参与评分。 / Build the stateless plugin; config parameters do not affect scoring."""
    return MultiChannelRearrangementReranker()


from jiuwen_memory.common.egress import declare  # noqa: E402

declare(
    "reranker", "multi_channel_rearrangement", remote=False,
    note="local request-level multi-channel rearrangement",
)
