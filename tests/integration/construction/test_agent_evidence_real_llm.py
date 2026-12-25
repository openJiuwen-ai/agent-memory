# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Semantic evidence decisions require a real extractor, including positive controls."""

import json
import os
from pathlib import Path

import pytest

from jiuwen_memory.common.llm.llm_impl.openai_llm import OpenAILLM
from jiuwen_memory.construction.extractor_impl.agent_llm_extractor import AgentLlmExtractor
from tests.unit.construction.fixtures import create_test_unit

pytestmark = pytest.mark.integration
CASE_FILE = Path(__file__).with_name("agent_evidence_cases.json")
CASES = json.loads(CASE_FILE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def evidence_llm():
    if os.getenv("AGENT_EVIDENCE_E2E_RUN") != "1":
        pytest.skip("Set AGENT_EVIDENCE_E2E_RUN=1 and configure the OpenAI-compatible test model")
    return OpenAILLM(
        model_name=os.environ["OPENAI_MODEL"], base_url=os.environ["OPENAI_BASE_URL"],
        api_key=os.environ["OPENAI_API_KEY"], timeout=90,
    )


def check_case(case, llm):
    messages = []
    for index, (role, text) in enumerate(case["messages"]):
        unit = create_test_unit(f"source-{index}", text)
        unit.system_metadata["message_role"] = role
        messages.append(unit)
    language = "en" if case["id"].endswith("_en") else "cn"
    memories = AgentLlmExtractor(llm=llm, language=language).extract(messages)
    contents = [unit.content for unit in memories]
    if case["id"].startswith("correction"):
        assert all(m.system_metadata["memory_class"] == "daily_memory" for m in memories)
    for expected in case["require"]:
        assert any(expected in text for text in contents), (case["id"], expected, contents)
    for rejected in case["reject"]:
        if rejected == "*":
            assert not contents, (case["id"], contents)
        elif rejected.startswith("="):
            assert all(text.rstrip("。.!！") != rejected[1:] for text in contents), contents
        else:
            assert all(rejected not in text for text in contents), contents
    return memories


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
def test_agent_evidence_semantics(case, evidence_llm):
    check_case(case, evidence_llm)
