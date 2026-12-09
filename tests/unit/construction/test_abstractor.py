# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LLMAbstractor 内容型分批单测（检视 P2：8000 截断静默漏事实 / 跨记忆归纳）。"""

import json

import pytest

from jiuwen_memory.common.type_def import MemoryTier
from jiuwen_memory.construction.abstractor_impl.llm_abstractor import LLMAbstractor
from jiuwen_memory.construction.message_role import MESSAGE_ROLE_KEY
from jiuwen_memory.construction.prompt_registry import PHASE_ABSTRACT, PromptRegistry
from tests.unit.construction.fixtures import (
    RecordingLLM,
    RuleFeatureExtractor,
    ScriptedLLM,
    create_test_unit,
)

pytestmark = pytest.mark.unit


def _make_abstractor(llm, prompt_registry=None):
    return LLMAbstractor(
        llm=llm,
        feature_extractor=RuleFeatureExtractor(),
        min_confidence=0.5,
        max_attempts=3,
        retry_backoff_ms=0,
        prompt_registry=prompt_registry,
    )


def test_abstract_oversized_unit_fully_consumed_in_chunks():
    """>8000 unit 两段式消费：先逐片提炼覆盖全部原文，再对提炼视图归纳。"""
    middle_fact = "中段事实丙在此。"
    content = "X" * 8000 + middle_fact + "Y" * 7984  # 16000 chars
    llm = RecordingLLM([
        json.dumps([{"content": "头部抽象", "evidence": "头部", "confidence": 0.9}]),
        json.dumps([{"content": "中段抽象", "evidence": middle_fact, "confidence": 0.9}]),
        json.dumps([{"content": "整体摘要", "evidence": "提炼视图", "confidence": 0.9}]),
    ])
    abst = _make_abstractor(llm)
    result = abst.abstract([create_test_unit("u1", content)])

    assert len(llm.user_texts) == 3  # 提炼×2 + 归纳×1
    assert all(len(t) <= 8300 for t in llm.user_texts[:2])  # 提炼单批 prompt 有界
    assert middle_fact not in llm.user_texts[0]
    assert middle_fact in llm.user_texts[1]
    # 归纳调用看到的是提炼视图，不再重复投喂原始正文
    assert "头部抽象" in llm.user_texts[2] and "中段抽象" in llm.user_texts[2]
    assert "X" * 8000 not in llm.user_texts[2]
    contents = [u.content for u in result]
    assert "头部抽象" in contents and "中段抽象" in contents and "整体摘要" in contents


def test_abstract_mixed_group_induces_across_units():
    """PATTERN 组：短记忆与长记忆同批归纳——分片不拆散跨记忆共同归纳。"""
    s1 = create_test_unit("s1", "短记忆甲：周五都点湘菜。")
    s2 = create_test_unit("s2", "短记忆乙：周三都点粤菜。")
    l1 = create_test_unit("l1", "L" * 8000 + "重复模式丙出现在此。" + "M" * 7990)
    llm = RecordingLLM([
        json.dumps([{"content": "长片提炼甲", "evidence": "头部", "confidence": 0.9}]),
        json.dumps([{"content": "长片提炼乙", "evidence": "中段", "confidence": 0.9}]),
        json.dumps([
            {
                "content": "共同模式X", "evidence": "甲乙丙",
                "confidence": 0.9, "pattern_name": "weekly",
            }
        ]),
    ])
    abst = _make_abstractor(llm)
    result = abst.abstract([s1, s2, l1])

    assert len(llm.user_texts) == 3  # 提炼×2（仅长记忆分片）+ 归纳×1
    final_text = llm.user_texts[2]
    assert "短记忆甲" in final_text and "短记忆乙" in final_text  # 短记忆原文参与归纳
    assert "长片提炼甲" in final_text and "长片提炼乙" in final_text  # 长记忆以提炼视图同批参与
    contents = [u.content for u in result]
    assert "共同模式X" in contents  # 跨记忆归纳产出


def test_abstract_output_writes_origin_inferred_and_table_importance():
    """重要度 F12：抽象产物是派生记忆——origin=inferred、重要度按 default 类别查表（覆盖继承值）。"""
    source = create_test_unit("s1", "周五团队例会固定在上午十点。")
    source.system_metadata = {"origin": "original", "importance": "0.95"}
    llm = RecordingLLM([
        json.dumps([{"content": "例会时间固定", "evidence": "周五上午十点", "confidence": 0.9}]),
    ])
    abst = LLMAbstractor(
        llm=llm,
        feature_extractor=RuleFeatureExtractor(),
        min_confidence=0.5,
        max_attempts=1,
        retry_backoff_ms=0,
        importance_category_map={"default": "0.35"},
    )
    [unit] = abst.abstract([source])

    assert unit.system_metadata["origin"] == "inferred"
    assert unit.system_metadata["importance"] == "0.35"


# ---------------------------------------------------------------------------
# 自定义升华提示词（yml prompts.abstract.default，F18）
# ---------------------------------------------------------------------------

_CUSTOM_PROMPT = (
    "Output ONLY a JSON array. Business rule: every content must start with [ORDER-1].\n"
    '[{"target": "summary", "content": "...", "evidence": "...", "confidence": 0.5~1.0}]'
)


def _custom_registry(prompt: str) -> PromptRegistry:
    return PromptRegistry.from_dict({"abstract": {"default": prompt}})


def test_custom_abstract_prompt_replaces_builtin_for_every_group():
    """自定义文本替换三路内置 prompt：PORTRAIT 与 PATTERN 分组都用同一段。"""
    llm = ScriptedLLM([json.dumps([{"content": "归纳产物", "confidence": 0.9}])] * 2)
    abst = _make_abstractor(llm, _custom_registry(_CUSTOM_PROMPT))
    units = [
        create_test_unit(f"s{i}", f"语义事实 {i}", tier=MemoryTier.SEMANTIC) for i in range(5)
    ] + [create_test_unit(f"e{i}", f"经历 {i}", tier=MemoryTier.EPISODIC) for i in range(3)]

    abst.abstract(units)

    assert len(llm.calls) == 2, "5 条语义走 PORTRAIT 组、3 条情景走 PATTERN 组"
    assert [messages[0].content for messages in llm.calls] == [_CUSTOM_PROMPT] * 2


def test_blank_custom_abstract_prompt_falls_back_to_builtin():
    """空白提示词视同未配置：回退内置文本，不把空 system prompt 发给模型。"""
    llm = ScriptedLLM([json.dumps([{"content": "归纳产物", "confidence": 0.9}])])
    abst = _make_abstractor(llm, _custom_registry("   \n"))

    abst.abstract([create_test_unit("s1", "周五团队例会")])

    assert llm.calls[0][0].content.startswith("Synthesize a concise semantic statement")


def test_custom_abstract_prompt_keeps_role_attribution_prefix():
    """F16 护栏不因自定义提示词失效：权威归因段仍前置拼接。"""
    unit = create_test_unit("s1", "assistant 定稿口吻正文")
    unit.system_metadata[MESSAGE_ROLE_KEY] = "assistant"
    llm = ScriptedLLM([json.dumps([{"content": "归纳产物", "confidence": 0.9}])])
    abst = _make_abstractor(llm, _custom_registry(_CUSTOM_PROMPT))

    abst.abstract([unit])

    system_text = llm.calls[0][0].content
    assert system_text.startswith("IMPORTANT — Authoritative speaker role override")
    assert system_text.endswith(_CUSTOM_PROMPT)


def test_custom_abstract_prompt_non_json_response_yields_no_products():
    """模型不按契约返回时跳过该组，不抛异常打断整理。"""
    llm = ScriptedLLM(["这不是 JSON"])
    abst = _make_abstractor(llm, _custom_registry(_CUSTOM_PROMPT))

    assert abst.abstract([create_test_unit("s1", "已有记忆")]) == []


def test_custom_abstract_prompt_used_for_every_chunk_call():
    """超长 unit 的分片提炼调用也必须带自定义提示词。"""
    content = "X" * 8000 + "中段事实" + "Y" * 7984
    llm = ScriptedLLM(
        [json.dumps([{"content": f"提炼{i}", "confidence": 0.9}]) for i in range(3)]
    )
    abst = _make_abstractor(llm, _custom_registry(_CUSTOM_PROMPT))

    abst.abstract([create_test_unit("s1", content)])

    assert len(llm.calls) == 3, "两次分片提炼 + 一次归纳"
    assert [messages[0].content for messages in llm.calls] == [_CUSTOM_PROMPT] * 3


def test_custom_abstract_prompt_hot_switch_via_config_source():
    """ConfigSource 上改 prompts.abstract.default 后，下一次归纳用新文本。"""
    from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource

    source = DictConfigSource({"prompts.abstract.default": "第一版规则"})
    llm = ScriptedLLM([json.dumps([{"content": "产物", "confidence": 0.9}])] * 2)
    abst = _make_abstractor(llm, PromptRegistry(config_source=source))

    abst.abstract([create_test_unit("s1", "记忆甲")])
    source.put("prompts.abstract.default", "第二版规则")
    abst.abstract([create_test_unit("s2", "记忆乙")])

    assert [messages[0].content for messages in llm.calls] == ["第一版规则", "第二版规则"]
    assert PHASE_ABSTRACT == "abstract"


def test_custom_abstract_prompt_isolates_malformed_items():
    """单条坏元素只跳过该条，不连坐同组合法产物（自定义契约下的常见输入）。"""
    llm = ScriptedLLM(
        [
            json.dumps(
                [
                    {"content": "合法归纳", "evidence": "e", "confidence": 0.9},
                    "说明文字",
                    {"content": "置信度非法", "confidence": "high"},
                ]
            )
        ]
    )
    abst = _make_abstractor(llm, _custom_registry(_CUSTOM_PROMPT))

    products = abst.abstract([create_test_unit("s1", "已有记忆")])

    assert [unit.content for unit in products] == ["合法归纳"]


def test_abstractor_assembly_wires_custom_prompt_from_config():
    """yml prompts.abstract.default 经装配注入演进器实际使用的抽象器。"""
    from jiuwen_memory.api.memory_api_impl.assembly import _build_kernel
    from jiuwen_memory.common.factory.factory import Factory
    from jiuwen_memory.config import Config
    from jiuwen_memory.construction.evolver_impl.orchestrating_evolver import (
        OrchestratingEvolver,
    )
    from tests.support.whitebox import private

    built = []
    with Factory.observe_builds(built.append):
        kernel = _build_kernel(
            config=Config.from_dict(
                {
                    "abstractor": {"default": "llm"},
                    "prompts": {"abstract": {"default": _CUSTOM_PROMPT}},
                }
            )
        )
    try:
        abstractors = [value for value in built if isinstance(value, LLMAbstractor)]
        evolvers = [value for value in built if isinstance(value, OrchestratingEvolver)]
        assert abstractors, "默认抽象器按配置装配成 llm"
        registry = private(abstractors[0], "_prompts")
        assert registry.get(PHASE_ABSTRACT, "default") == _CUSTOM_PROMPT
        assert private(registry, "_config_source") is not None, (
            "运行时替换要求挂上装配期 ConfigSource"
        )
        assert evolvers and all(
            private(evolver, "_abstractor") is abstractors[0] for evolver in evolvers
        ), "演进器必须使用同一个注入了自定义提示词的抽象器"
    finally:
        kernel.close()
