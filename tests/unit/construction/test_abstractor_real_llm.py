"""CONSOLIDATE 自定义升华提示词的真实模型验收。

凭证模式同 tests/unit/api/test_experience_e2e_real_llm.py：项目根 .env 配
OPENAI_API_KEY / OPENAI_BASE_URL / OPENAI_MODEL；模块默认 skip，设
CONSOLIDATE_E2E_RUN=1 时启用。断言锚定业务规则本身——模型不遵守即失败。
"""

from __future__ import annotations

import os

import pytest
from dotenv import load_dotenv

from jiuwen_memory.api.memory_api_impl.assembly import _build_kernel
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.config import Config
from jiuwen_memory.construction.evolver import EvolveMode
from jiuwen_memory.construction.evolver_impl.orchestrating_evolver import (
    OrchestratingEvolver,
)
from tests.unit.construction.fixtures import create_test_unit

load_dotenv()

_BUSINESS_RULE_PROMPT = """\
Summarize the memories below. Business rule: EVERY content must start with the literal
prefix "[ORDER-1] ".
Output ONLY a JSON array, no markdown fences:
[{"target": "summary", "content": "[ORDER-1] ...", "evidence": "...", "confidence": 0.9}]
"""

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(
        os.environ.get("CONSOLIDATE_E2E_RUN", "").strip() != "1",
        reason=(
            "真实模型验收默认跳过；需要时设 CONSOLIDATE_E2E_RUN=1，"
            "并确认 .env 已配置 OPENAI_API_KEY/OPENAI_BASE_URL/OPENAI_MODEL"
        ),
    ),
    pytest.mark.skipif(
        not all(
            os.environ.get(name, "").strip()
            for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL")
        ),
        reason="未配置 OPENAI_API_KEY/OPENAI_BASE_URL/OPENAI_MODEL",
    ),
]


def _llm_config() -> dict:
    return {
        "llm": {
            "default": {
                "target": "openai",
                "params": {
                    "llm_api_key": os.environ["OPENAI_API_KEY"].strip(),
                    "llm_model": os.environ["OPENAI_MODEL"].strip(),
                    "llm_base_url": os.environ["OPENAI_BASE_URL"].strip(),
                    "llm_temperature": 0.0,
                    "llm_max_tokens": 2048,
                },
            }
        }
    }


def test_consolidate_products_follow_custom_business_rule():
    config = _llm_config()
    config["abstractor"] = {"default": {"target": "llm", "params": {"llm": "default"}}}
    config["prompts"] = {"abstract": {"default": _BUSINESS_RULE_PROMPT}}
    units = [
        create_test_unit("m1", "订单 A 的状态是已发货。"),
        create_test_unit("m2", "订单 A 的收货地址是杭州。"),
        create_test_unit("m3", "订单 A 的承运商是顺丰。"),
    ]

    built = []
    with Factory.observe_builds(built.append):
        kernel = _build_kernel(config=Config.from_dict(config))
    try:
        evolvers = [value for value in built if type(value) is OrchestratingEvolver]
        assert evolvers, "默认演进器装配为 orchestrating"
        result = evolvers[0].evolve(units, EvolveMode.CONSOLIDATE)
    finally:
        kernel.close()

    assert result.created_units, "真实模型必须产出至少一条归纳记忆"
    assert all(unit.content.startswith("[ORDER-1]") for unit in result.created_units), (
        f"产物必须遵守业务规则，实际：{[unit.content for unit in result.created_units]}"
    )
