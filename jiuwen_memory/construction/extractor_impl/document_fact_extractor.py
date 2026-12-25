# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Document facts require an explicit distinction between profile and project facts."""
from __future__ import annotations

from jiuwen_memory.construction.extractor import ExtractorProducer
from jiuwen_memory.construction.extractor_impl.agent_llm_extractor import (
    AgentLlmExtractor,
    build_agent_extractor,
)


class DocumentFactExtractor(AgentLlmExtractor):
    """Validate the output contract independently of the originating application."""

    @staticmethod
    def _accept_project_flag(item: dict) -> bool:
        return isinstance(item.get("project_fact"), bool)


@ExtractorProducer.register("document_fact")
def _build(config):
    return build_agent_extractor(config, DocumentFactExtractor)
