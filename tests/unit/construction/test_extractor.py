"""Extractor 单元测试。

使用 MockLLM 隔离外部 LLM API 依赖。
"""

import io
import json
import logging
from unittest.mock import Mock, patch

import pytest

from jiuwen_memory.common.errors import LLMServiceError, ValidationError
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import (
    LifecycleState,
    MemoryTier,
)
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource
from jiuwen_memory.construction.base import ExtractContext
from jiuwen_memory.construction.extractor_impl.llm_extractor import (
    _EXTRACT_SYSTEM_PROMPT,
    ExtractorImpl,
    InvalidExtractionCandidateError,
    InvalidExtractionJSONError,
)
from jiuwen_memory.construction.message_role import DialogueActions, InvalidDialogueAction
from jiuwen_memory.construction.prompt_guard import CONTENT_MAX_UNIT_CHARS
from jiuwen_memory.construction.prompt_registry import PromptRegistry
from tests.support.whitebox import private
from tests.unit.construction.fixtures import (
    MockLLM,
    create_test_unit,
)

# ---------------------------------------------------------------------------
# Helper: 创建 ExtractorImpl with MockLLM
# ---------------------------------------------------------------------------


def _make_extractor(
    llm_responses: list[str] | None = None,
    *,
    extract_batch_size: int | None = None,
    max_attempts: int = 3,
) -> ExtractorImpl:
    """创建测试用 ExtractorImpl。"""
    kwargs: dict = {
        "llm": MockLLM(responses=llm_responses),
        "min_confidence": 0.5,
        "max_attempts": max_attempts,
        "retry_backoff_ms": 1000,
    }
    if extract_batch_size is not None:
        kwargs["extract_batch_size"] = extract_batch_size
    return ExtractorImpl(**kwargs)


# ---------------------------------------------------------------------------
# T-E-01: 基本偏好提取
# ---------------------------------------------------------------------------


def test_extract_preference():
    """T-E-01: 含「偏好 Python」→ 派生 MemoryUnit(tier=SEMANTIC, provenance=[源id])。"""
    extractor = _make_extractor(
        [
            json.dumps(
                [
                    {
                        "source_id": 1,
                        "target": "preference",
                        "content": "用户偏好用 Python 写代码",
                        "evidence": "偏好 Python",
                        "confidence": 1.0,
                    }
                ]
            )
        ]
    )
    units = [create_test_unit("u1", "用户偏好用 Python 写代码")]
    result = extractor.extract(units)

    assert len(result) >= 1
    derived = result[0]
    assert derived.tier == MemoryTier.SEMANTIC
    assert derived.provenance == ["u1"]
    assert "Python" in derived.content


# ---------------------------------------------------------------------------
# T-E-02: 基本事实提取
# ---------------------------------------------------------------------------


def test_extract_fact():
    """T-E-02: 含「确认」→ 派生 MemoryUnit(target=fact)。"""
    extractor = _make_extractor(
        [
            json.dumps(
                [
                    {
                        "source_id": 1,
                        "target": "fact",
                        "content": "系统已确认数据备份完成",
                        "evidence": "确认",
                        "confidence": 0.9,
                    }
                ]
            )
        ]
    )
    units = [create_test_unit("u1", "系统已确认数据备份完成")]
    result = extractor.extract(units)

    assert len(result) >= 1
    assert result[0].system_metadata.get("target") == "fact"


# ---------------------------------------------------------------------------
# T-E-03: 基本事件提取
# ---------------------------------------------------------------------------


def test_extract_event():
    """T-E-03: 含「昨天发生」→ 派生 MemoryUnit(target=event)。"""
    extractor = _make_extractor(
        [
            json.dumps(
                [
                    {
                        "source_id": 1,
                        "target": "event",
                        "content": "昨天发生了数据库迁移",
                        "evidence": "昨天发生",
                        "confidence": 0.8,
                    }
                ]
            )
        ]
    )
    units = [create_test_unit("u1", "昨天发生了数据库迁移")]
    result = extractor.extract(units)

    assert len(result) >= 1
    assert result[0].system_metadata.get("target") == "event"


# ---------------------------------------------------------------------------
# T-E-04: LLM 返回空数组
# ---------------------------------------------------------------------------


def test_extract_llm_empty():
    """T-E-04: MockLLM 返回 [] → 空 list。"""
    extractor = _make_extractor(["[]"])
    units = [create_test_unit("u1", "这是一条普通消息")]
    result = extractor.extract(units)

    assert result == []


# ---------------------------------------------------------------------------
# T-E-05: 过滤 lifecycle≠ACTIVE
# ---------------------------------------------------------------------------


def test_extract_filter_lifecycle():
    """T-E-05: lifecycle=FORGOTTEN → 空 list。"""
    extractor = _make_extractor(["[]"])
    units = [create_test_unit("u1", "用户偏好 Python", lifecycle=LifecycleState.FORGOTTEN)]
    result = extractor.extract(units)

    assert result == []


# ---------------------------------------------------------------------------
# T-E-06: 过滤 content 空
# ---------------------------------------------------------------------------


def test_extract_filter_empty_content():
    """T-E-06: content="" → 空 list。"""
    extractor = _make_extractor(["[]"])
    units = [create_test_unit("u1", "")]
    result = extractor.extract(units)

    assert result == []


# ---------------------------------------------------------------------------
# T-E-07: 多 unit 批量提取
# ---------------------------------------------------------------------------


def test_extract_batch():
    """T-E-07: 3 条 unit 批量提取 → 一次 LLM 调用返回 3 条候选，各回指正确源 unit。"""
    # 批量提取：全部 unit 拼一个 prompt 一次调用，MockLLM 一次响应返回含全部候选的 JSON 数组。
    # 每条候选的 source_id 回指对应源 unit（u1/u2/u3），实现会校验 source_id 在本批 unit 内。
    payloads = [
        {
            "source_id": 1,
            "target": "fact",
            "content": "用户偏好 Python",
            "evidence": "偏好",
            "confidence": 1.0,
        },
        {
            "source_id": 2,
            "target": "event",
            "content": "系统报错",
            "evidence": "报错",
            "confidence": 0.9,
        },
        {
            "source_id": 3,
            "target": "preference",
            "content": "用户喜欢简洁回答",
            "evidence": "喜欢",
            "confidence": 0.8,
        },
    ]
    responses = [json.dumps(payloads)]  # 一次调用返回全部 3 条候选
    extractor = _make_extractor(responses)
    units = [
        create_test_unit("u1", "用户偏好 Python"),
        create_test_unit("u2", "系统报错：内存泄漏"),
        create_test_unit("u3", "用户喜欢简洁回答"),
    ]
    result = extractor.extract(units)

    assert len(result) == 3
    # provenance 回指正确的源 unit
    provenance_ids = {r.provenance[0] for r in result}
    assert "u1" in provenance_ids
    assert "u2" in provenance_ids
    assert "u3" in provenance_ids
    assert {r.content: r.provenance for r in result} == {
        "用户偏好 Python": ["u1"],
        "系统报错": ["u2"],
        "用户喜欢简洁回答": ["u3"],
    }


def test_extract_batch_size_splits_llm_calls():
    """extract_batch_size 控制子批大小：3 条 unit、batch_size=2 → 两次 LLM 调用。"""
    unit_payload = {
        "target": "fact",
        "content": "fact",
        "evidence": "e",
        "confidence": 1.0,
    }
    responses = [
        json.dumps([{**unit_payload, "source_id": 1}, {**unit_payload, "source_id": 2}]),
        json.dumps([{**unit_payload, "source_id": 1}]),
    ]
    llm = MockLLM(responses=responses)
    extractor = ExtractorImpl(llm=llm, extract_batch_size=2)
    units = [
        create_test_unit("u1", "第一条"),
        create_test_unit("u2", "第二条"),
        create_test_unit("u3", "第三条"),
    ]
    result = extractor.extract(units)

    assert getattr(llm, "_call_count", 0) == 2, (
        "3 units with batch_size=2 should trigger 2 LLM calls"
    )
    assert len(result) == 3


# ---------------------------------------------------------------------------
# T-E-08: provenance 回指
# ---------------------------------------------------------------------------


def test_extract_provenance():
    """T-E-08: 任意输入 → provenance=[源 unit id]。"""
    extractor = _make_extractor(
        [
            json.dumps(
                [
                    {
                        "source_id": 1,
                        "target": "fact",
                        "content": "用户偏好 Python",
                        "evidence": "偏好",
                        "confidence": 1.0,
                    }
                ]
            )
        ]
    )
    units = [create_test_unit("u1", "用户偏好 Python")]
    result = extractor.extract(units)

    assert len(result) >= 1
    assert result[0].provenance == ["u1"]


# ---------------------------------------------------------------------------
# T-E-09: LLM 抽 tag
# ---------------------------------------------------------------------------


def test_extract_tags_from_llm():
    """T-E-09: LLM 在候选里输出 tags → 派生 unit 的 tags 包含之（+ extracted 兜底）。

    tier/tags 均由 LLM 在同一 prompt 产出，不再走 FeatureExtractor 富化。
    """
    extractor = _make_extractor(
        [
            json.dumps(
                [
                    {
                        "source_id": 1,
                        "target": "preference",
                        "tier": "semantic",
                        "content": "用户偏好用 Python 写代码",
                        "tags": ["Python", "preference"],
                        "evidence": "偏好 Python",
                        "confidence": 1.0,
                    }
                ]
            )
        ]
    )
    units = [create_test_unit("u1", "用户偏好用 Python 写代码")]
    result = extractor.extract(units)

    assert len(result) >= 1
    derived = result[0]
    # LLM 抽的 tag 进了 tags（extracted 兜底也在）
    assert any("Python" in tag or "python" in tag.lower() for tag in derived.tags)
    assert "extracted" in derived.tags


# ---------------------------------------------------------------------------
# T-E-14: tier 由 LLM 判定
# ---------------------------------------------------------------------------


def test_extract_tier_by_llm():
    """T-E-14: LLM 输出 tier=episodic → 派生 unit tier==EPISODIC（不再恒为 SEMANTIC）。"""
    extractor = _make_extractor(
        [
            json.dumps(
                [
                    {
                        "source_id": 1,
                        "target": "event",
                        "tier": "episodic",
                        "content": "昨天发生了数据库迁移",
                        "tags": ["database", "migration"],
                        "evidence": "昨天发生",
                        "confidence": 0.9,
                    }
                ]
            )
        ]
    )
    units = [create_test_unit("u1", "昨天发生了数据库迁移")]
    result = extractor.extract(units)

    assert len(result) == 1
    assert result[0].tier == MemoryTier.EPISODIC


def test_extract_tier_invalid_fallback_semantic():
    """T-E-15: LLM 输出越界 tier（如 core）→ 兜底 SEMANTIC，不产出 CORE/WORKING。"""
    extractor = _make_extractor(
        [
            json.dumps(
                [
                    {
                        "source_id": 1,
                        "target": "fact",
                        "tier": "core",  # 越界，抽取阶段不允许
                        "content": "用户是资深工程师",
                        "tags": ["role"],
                        "confidence": 1.0,
                    }
                ]
            )
        ]
    )
    units = [create_test_unit("u1", "用户是资深工程师")]
    result = extractor.extract(units)

    assert len(result) == 1
    assert result[0].tier == MemoryTier.SEMANTIC


# ---------------------------------------------------------------------------
# T-E-16: tags 清洗与截断
# ---------------------------------------------------------------------------


def test_extract_tags_sanitized_and_capped():
    """T-E-16: LLM 输出 4 个 tag（含空串/重复）→ 清洗去重后截断到 ≤3。"""
    extractor = _make_extractor(
        [
            json.dumps(
                [
                    {
                        "source_id": 1,
                        "target": "fact",
                        "tier": "semantic",
                        "content": "用户偏好 Python",
                        # 4 项：含一个重复、一个空串——去重去空后 3 个，再加 extracted 兜底
                        "tags": ["Python", "preference", "", "Python"],
                        "confidence": 1.0,
                    }
                ]
            )
        ]
    )
    units = [create_test_unit("u1", "用户偏好 Python")]
    result = extractor.extract(units)

    assert len(result) == 1
    tags = result[0].tags
    # LLM 抽的 tag 去重去空后 ≤3，extracted 兜底追加
    assert "Python" in tags
    assert "preference" in tags
    assert "extracted" in tags
    # 空串与重复不应出现
    assert "" not in tags
    assert tags.count("Python") == 1


def test_extract_inherits_write_tags():
    """派生 unit 合并源 unit 的 write tags，且不丢 LLM tags / extracted。"""
    extractor = _make_extractor(
        [
            json.dumps(
                [
                    {
                        "source_id": 1,
                        "target": "fact",
                        "tier": "semantic",
                        "content": "用户名叫张明",
                        "tags": ["name", "identity"],
                        "confidence": 1.0,
                    }
                ]
            )
        ]
    )
    source = create_test_unit("u1", "我叫张明")
    source.tags = ["profile"]
    result = extractor.extract([source])

    assert len(result) == 1
    tags = result[0].tags
    assert tags[0] == "profile", "write tags 应优先保留在前"
    assert "name" in tags
    assert "identity" in tags
    assert "extracted" in tags
    assert tags.count("profile") == 1


def test_extract_write_tags_dedup_with_extracted_marker():
    """源已含 extracted 时合并后不重复追加。"""
    extractor = _make_extractor(
        [
            json.dumps(
                [
                    {
                        "source_id": 1,
                        "target": "fact",
                        "tier": "semantic",
                        "content": "用户喜欢苹果",
                        "tags": ["food"],
                        "confidence": 1.0,
                    }
                ]
            )
        ]
    )
    source = create_test_unit("u1", "喜欢苹果")
    source.tags = ["profile", "Extracted"]
    result = extractor.extract([source])

    assert len(result) == 1
    tags = result[0].tags
    assert "profile" in tags
    assert "food" in tags
    # 大小写不敏感去重：保留首次出现的写法
    assert sum(1 for t in tags if t.lower() == "extracted") == 1


def test_procedural_inherits_write_tags():
    """procedural 路径合并源 write tags + procedural 标记。"""
    extractor = _make_extractor(
        [json.dumps({"content": "目标:构建;步骤:npm run build;结果:成功"})]
    )
    source = create_test_unit("u1", "执行了 npm run build")
    source.tags = ["devops"]
    source.system_metadata = {"procedural": "true"}
    result = extractor.extract([source])

    assert len(result) == 1
    tags = result[0].tags
    assert tags == ["devops", "procedural"]


# ---------------------------------------------------------------------------
# T-E-10: confidence 过滤
# ---------------------------------------------------------------------------


def test_extract_confidence_filter():
    """T-E-10: LLM 返回 confidence=0.3 → 被过滤，不产出。"""
    extractor = _make_extractor(
        [
            json.dumps(
                    [
                        {
                            "source_id": 1,
                            "target": "fact",
                            "content": "用户可能使用 Python",
                        "evidence": "可能",
                        "confidence": 0.3,
                    }
                ]
            )
        ]
    )
    units = [create_test_unit("u1", "用户可能使用 Python")]
    result = extractor.extract(units)

    assert result == []


# ---------------------------------------------------------------------------
# T-E-11: LLM 返回非 JSON
# ---------------------------------------------------------------------------


def test_extract_llm_non_json():
    """T-E-11: 非 JSON 是失败，不得伪装成模型明确返回空数组。"""
    extractor = _make_extractor(["This is not a JSON response"])
    units = [create_test_unit("u1", "用户偏好 Python")]

    with pytest.raises(InvalidExtractionJSONError) as exc_info:
        extractor.extract(units)

    assert isinstance(exc_info.value.__cause__, json.JSONDecodeError)


def test_extract_llm_trailing_text_preserves_valid_json_result():
    response = (
        '[{"source_id":1,"target":"fact","content":"user prefers Python",'
        '"confidence":1.0}]!'
    )
    extractor = _make_extractor([response])
    units = [create_test_unit("u1", "user prefers Python")]

    with patch(
        "jiuwen_memory.construction.extractor_impl.llm_extractor.logger.warning"
    ) as warning:
        result = extractor.extract(units)

    assert len(result) == 1
    assert result[0].content == "user prefers Python"
    warning.assert_called_once()
    log_template, logged_trailing = warning.call_args.args
    assert log_template == "Extractor: ignored trailing LLM text after JSON root: %s"
    assert str(logged_trailing) == "*"
    assert "!" not in str(warning.call_args)


def test_extract_llm_trailing_text_is_redacted_after_formatter():
    trailing_text = "private trailing response text"
    response = (
        '[{"source_id":1,"target":"fact","content":"user prefers Python",'
        f'"confidence":1.0}}]{trailing_text}'
    )
    extractor = _make_extractor([response])
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    component_logger = get_logger(
        "jiuwen_memory.construction.extractor_impl.llm_extractor"
    )
    old_level = component_logger.level
    old_propagate = component_logger.propagate
    component_logger.setLevel(logging.WARNING)
    component_logger.propagate = False
    component_logger.addHandler(handler)

    try:
        result = extractor.extract([create_test_unit("u1", "user prefers Python")])
    finally:
        component_logger.removeHandler(handler)
        component_logger.setLevel(old_level)
        component_logger.propagate = old_propagate
        handler.close()

    formatted = stream.getvalue()
    assert len(result) == 1
    assert "Extractor: ignored trailing LLM text after JSON root: *" in formatted
    assert trailing_text not in formatted


@pytest.mark.parametrize(
    "response",
    [
        (
            "Here is the extraction:\n"
            '[{"source_id":1,"target":"fact","content":"user prefers Python",'
            '"confidence":1.0}]'
        ),
        (
            "Template syntax is {placeholder}.\n"
            '[{"source_id":1,"target":"fact","content":"user prefers Python",'
            '"confidence":1.0}]'
        ),
    ],
)
def test_extract_recovers_json_after_text_prefix(response):
    extractor = _make_extractor([response])

    result = extractor.extract([create_test_unit("u1", "user prefers Python")])

    assert len(result) == 1
    assert result[0].content == "user prefers Python"


def test_extract_recovers_the_complete_array_after_text_prefix():
    response = (
        "Here is the extraction:\n"
        "["
        '{"source_id":1,"target":"fact","content":"first memory","confidence":1.0},'
        '{"source_id":2,"target":"fact","content":"second memory","confidence":1.0}'
        "]"
    )
    extractor = _make_extractor([response])

    result = extractor.extract(
        [
            create_test_unit("u1", "first source"),
            create_test_unit("u2", "second source"),
        ]
    )

    assert [unit.content for unit in result] == ["first memory", "second memory"]


@pytest.mark.parametrize("response", ["{}", "No memories were extracted: []"])
def test_extract_treats_empty_json_as_empty_result(response):
    extractor = _make_extractor([response])

    assert extractor.extract([create_test_unit("u1", "source")]) == []


def test_extract_continues_past_empty_json_to_non_empty_json():
    response = (
        "[]\n"
        '[{"source_id":1,"target":"fact","content":"user prefers Python",'
        '"confidence":1.0}]'
    )
    extractor = _make_extractor([response])

    result = extractor.extract([create_test_unit("u1", "user prefers Python")])

    assert len(result) == 1
    assert result[0].content == "user prefers Python"


# ---------------------------------------------------------------------------
# T-E-12: operator_type 和 health
# ---------------------------------------------------------------------------


def test_extractor_operator_type_and_health():
    """T-E-12: operator_type 返回 EXTRACTOR, health 返回 None。"""
    extractor = _make_extractor(["[]"])
    from jiuwen_memory.construction.base import OperatorType

    assert extractor.operator_type() == OperatorType.EXTRACTOR
    assert extractor.health() is None


# ---------------------------------------------------------------------------
# T-E-13: 同主题合并（prompt 引导 LLM 合并咖啡相关事实）
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_extract_prompt_includes_merge_rule():
    """T-E-13a: prompt 约束粒度双向——一 matter 不拆成碎片、二 matter 不在合并中消失。"""
    # 粒度双向约束：既不拆一件事成并列碎片，也不让第二件事消失进第一件
    assert "one matter per item" in _EXTRACT_SYSTEM_PROMPT
    assert "Do not split one matter into parallel fragments" in _EXTRACT_SYSTEM_PROMPT
    assert "do not let a second matter vanish into" in _EXTRACT_SYSTEM_PROMPT
    # 跨 source 不合并的约束
    assert "combine across source lines" in _EXTRACT_SYSTEM_PROMPT
    assert "Scope and precedence" in _EXTRACT_SYSTEM_PROMPT
    assert "no eligible content or control item remains" in " ".join(_EXTRACT_SYSTEM_PROMPT.split())
    assert "eligible matter" in _EXTRACT_SYSTEM_PROMPT
    assert "every matter the line raises becomes an item" not in _EXTRACT_SYSTEM_PROMPT
    assert "skip generic" not in _EXTRACT_SYSTEM_PROMPT.casefold()
    assert "the speaker's own first-person draft" in _EXTRACT_SYSTEM_PROMPT
    assert "the user" not in _EXTRACT_SYSTEM_PROMPT.casefold()
    assert "Keep each feeling, preference or reflection in the same item" in _EXTRACT_SYSTEM_PROMPT


def test_extract_merged_topic_produces_one_unit():
    """T-E-13b: LLM 返回合并后的 1 条（咖啡偏好合一条）→ Extractor 产出 1 条派生单元。"""
    extractor = _make_extractor([
        json.dumps([
            {
                "source_id": 1,
                "target": "preference",
                "content": "Alice 的咖啡偏好：早上喝美式、下午喝拿铁，且不加糖",
                "evidence": "咖啡偏好",
                "confidence": 1.0,
            }
        ])
    ])
    units = [create_test_unit("u1", "Alice 早上喝美式，下午喝拿铁，不加糖")]
    result = extractor.extract(units)

    assert len(result) == 1
    assert "咖啡" in result[0].content
    assert "美式" in result[0].content
    assert "拿铁" in result[0].content
    assert "不加糖" in result[0].content


def test_extract_l2_is_compact_statement_with_source_reference():
    """派生 L2 只保存紧凑陈述，通过 source_ref/provenance 回指来源。"""
    source = "Alice owns two red bicycles and one blue bicycle."
    statement = "Alice owns three bicycles."
    extractor = _make_extractor([
        json.dumps([{
            "source_id": 1,
            "target": "fact",
            "content": statement,
            "evidence": "two red bicycles and one blue bicycle",
            "confidence": 1.0,
        }])
    ])

    result = extractor.extract([create_test_unit("u1", source)])

    assert result[0].content == statement
    assert "Source:" not in result[0].content
    assert result[0].source_ref == "u1"
    assert result[0].provenance == ["u1"]
    assert result[0].system_metadata["extracted_statement"] == statement


def test_extract_skips_invalid_candidate_and_preserves_valid_candidate():
    extractor = _make_extractor([
        json.dumps([
            {
                "source_id": 1,
                "target": "fact",
                "content": "valid statement",
                "confidence": 1.0,
            },
            {
                "source_id": "missing",
                "target": "fact",
                "content": "invalid statement",
                "confidence": 1.0,
            },
        ])
    ])

    result = extractor.extract([create_test_unit("u1", "source")])

    assert len(result) == 1
    assert result[0].content == "valid statement"
    assert result[0].provenance == ["u1"]


@pytest.mark.parametrize(
    "item",
    [
        {},
        {"source_id": 1, "content": "statement"},
        {"source_id": 1, "content": "statement", "confidence": "nan"},
    ],
)
def test_extract_rejects_missing_or_invalid_confidence(item):
    extractor = _make_extractor([json.dumps([item])])

    with pytest.raises(InvalidExtractionCandidateError):
        extractor.extract([create_test_unit("u1", "source")])


def test_extract_continues_after_one_sub_batch_fails():
    extractor = _make_extractor(
        [
            "not valid JSON",
            "still not valid JSON",
            json.dumps([
                {
                    "source_id": 1,
                    "target": "fact",
                    "content": "valid statement from the second sub-batch",
                    "confidence": 1.0,
                }
            ]),
        ],
        extract_batch_size=8,  # 9 条 unit 需拆成 8+1 两子批
    )
    units = [create_test_unit(f"u{i}", f"source {i}") for i in range(1, 10)]

    result = extractor.extract(units)

    assert len(result) == 1
    assert result[0].content == "valid statement from the second sub-batch"
    assert result[0].provenance == ["u9"]


def test_extract_binds_shell_number_and_rejects_bad_references():
    true_uuid = "32049cd0-5f7c-419f-928f-503b24318f7c"
    extractor = _make_extractor([
        json.dumps([
            {
                "source_id": "[ID: 1]",
                "content": "shell statement",
                "confidence": 1.0,
            },
            {
                "source_id": True,
                "content": "boolean reference",
                "confidence": 1.0,
            },
            {
                "source_id": true_uuid,
                "content": "legacy uuid reference",
                "confidence": 1.0,
            },
            {
                "source_id": 0,
                "content": "zero reference",
                "confidence": 1.0,
            },
            {
                "source_id": "01",
                "content": "leading zero reference",
                "confidence": 1.0,
            },
        ])
    ])

    result = extractor.extract([create_test_unit(true_uuid, "source")])

    assert len(result) == 1
    assert result[0].content == "shell statement"
    assert result[0].provenance == [true_uuid]


def test_extract_reject_reasons_keep_original_references():
    """拒绝原因回显模型返回的原始引用，区分协议违规与越界。

    ``0``/前导零/UUID/布尔是批内序号协议违规（``[1-9]\\d*``）；越界序号才是
    「not in the batch」。把序号校验放宽成 ``\\d+`` 时，零引用会变成越界，
    本用例的违规原因断言随之失败。
    """
    true_uuid = "32049cd0-5f7c-419f-928f-503b24318f7c"
    extractor = _make_extractor([
        json.dumps([
            {"source_id": 0, "content": "zero", "confidence": 1.0},
            {"source_id": "01", "content": "leading zero", "confidence": 1.0},
            {"source_id": true_uuid, "content": "uuid", "confidence": 1.0},
            {"source_id": True, "content": "bool", "confidence": 1.0},
            {"source_id": 4, "content": "out of range", "confidence": 1.0},
        ])
    ])

    with pytest.raises(InvalidExtractionCandidateError) as exc_info:
        extractor.extract([
            create_test_unit("u1", "source 1"),
            create_test_unit("u2", "source 2"),
            create_test_unit("u3", "source 3"),
        ])

    message = str(exc_info.value)
    assert "source_id '0' is not a batch ordinal" in message
    assert "source_id '01' is not a batch ordinal" in message
    assert f"source_id '{true_uuid}' is not a batch ordinal" in message
    assert "source_id 'True' is not a batch ordinal" in message
    assert "source_id '4' is not in the batch" in message


@pytest.mark.unit
def test_extract_infers_the_only_source_for_multiline_block_line_numbers():
    source = create_test_unit("u1", "\n".join(f"fact line {index}" for index in range(1, 8)))
    items = [
        {
            "source_id": index,
            "target": "fact",
            "content": f"fact {fact} from line {index}",
            "confidence": 1.0,
        }
        for index in range(1, 8)
        for fact in range(1, 3 if index == 4 else 2)
    ]
    extractor = _make_extractor([json.dumps(items)])

    result = extractor.extract([source])

    assert len(result) == 8
    assert all(unit.provenance == ["u1"] for unit in result)
    assert all(unit.system_metadata.get("source_id_inferred") == "true" for unit in result[1:])
    assert "source_id_inferred" not in result[0].system_metadata


@pytest.mark.unit
@pytest.mark.parametrize("batch_size", [1, 10])
def test_extract_isolates_invalid_source_ids_before_batching(batch_size):
    sources = [
        create_test_unit("repeat", "first duplicate"),
        create_test_unit(" ", "blank ID"),
        create_test_unit("real-id", "valuable source"),
        create_test_unit("repeat", "second duplicate"),
    ]
    sources[2].tags = ["only-valid-source"]
    response = json.dumps([{"source_id": 1, "content": "retained fact", "confidence": 1}])
    model = _RecordingLLM([response])
    extractor = ExtractorImpl(model, extract_batch_size=batch_size)

    [result] = extractor.extract(sources)

    assert len(model.captured_messages) == 1
    prompt = model.captured_messages[0][-1].content
    assert "[ID: 1]" in prompt and "valuable source" in prompt
    assert all(source.content not in prompt for source in (sources[0], sources[1], sources[3]))
    assert result.provenance == ["real-id"]
    assert result.source_ref == "real-id"
    assert "only-valid-source" in result.tags


@pytest.mark.unit
def test_unresolved_short_reference_does_not_bind_to_literal_none_id():
    response = json.dumps([
        {"source_id": 9, "content": "unmatched item", "confidence": 1},
        {"source_id": 2, "content": "valid item", "confidence": 1},
    ])
    sources = [create_test_unit("None", "first"), create_test_unit("valid-id", "second")]

    [result] = _make_extractor([response]).extract(sources)

    assert result.content == "valid item"
    assert result.provenance == ["valid-id"]


def test_extract_prompt_uses_batch_number_not_true_id():
    llm = _RecordingLLM([json.dumps([{"source_id": 1, "content": "x", "confidence": 1.0}])])
    extractor = ExtractorImpl(llm=llm, min_confidence=0.5, max_attempts=3, retry_backoff_ms=0)

    extractor.extract([create_test_unit("u1", "source")])

    system_text, user_text = (message.content for message in llm.captured_messages[0])
    assert "[ID: 1]" in user_text
    assert "u1" not in user_text
    assert '"source_id": 1' in system_text
    assert "input block" in system_text
    assert "never use the text line number" in system_text
    assert "32049cd0-5f7c-419f-928f-503b24318f7c" not in system_text + user_text


def test_extract_does_not_hide_failed_sub_batch_as_empty_result():
    extractor = _make_extractor(
        ["not valid JSON", "still not valid JSON", "[]"],
        extract_batch_size=8,  # 9 条 unit 需拆成 8+1 两子批
    )
    units = [create_test_unit(f"u{i}", f"source {i}") for i in range(1, 10)]

    with pytest.raises(InvalidExtractionJSONError):
        extractor.extract(units)


def test_extract_deduplicates_same_statement_within_source():
    item = {
        "source_id": 1,
        "target": "fact",
        "content": "Alice owns three bicycles.",
        "confidence": 1.0,
    }
    extractor = _make_extractor([json.dumps([item, item])])

    result = extractor.extract([create_test_unit("u1", "source")])

    assert len(result) == 1


def test_extract_preserves_structured_record_target():
    extractor = _make_extractor([
        json.dumps([{
            "source_id": 1,
            "target": "structured_record",
            "content": "Sunday: Admon works from 8 a.m. to 4 p.m.",
            "evidence": "Sunday | Admon | 8am-4pm",
            "confidence": 1.0,
        }])
    ])

    result = extractor.extract([create_test_unit("u1", "Sunday | Admon | 8am-4pm")])

    assert result[0].system_metadata["target"] == "structured_record"


def test_keyword_procedural_inherits_write_tags():
    """keyword procedural 降级路径同样合并 write tags。"""
    from jiuwen_memory.common.chunker.chunker_impl.recursive_chunker import RecursiveChunker
    from jiuwen_memory.construction.extractor_impl.keyword_extractor import KeywordExtractor

    extractor = KeywordExtractor(RecursiveChunker(chunk_size_chars=200, overlap_chars=0))
    source = create_test_unit("u1", "执行了 npm run build")
    source.tags = ["devops"]
    source.system_metadata = {"procedural": "true"}
    result = extractor.extract([source])

    assert len(result) == 1
    assert result[0].tags == ["devops", "procedural"]


# ---------------------------------------------------------------------------
# 内容型任务护栏对齐（BUG2026092802777）：抽取依赖全篇事实分布，护栏上限须
# ≥ ingest 预切分上限（默认 8000），否则预切分产物仍被中段截断、静默漏抽。
# ---------------------------------------------------------------------------


class _RecordingLLM(MockLLM):
    """捕获 chat 入参后委托 MockLLM 返回预定义响应。"""

    def __init__(self, responses: list[str] | None = None) -> None:
        super().__init__(responses)
        self.captured_messages: list[list] = []

    def chat(self, messages, **options):
        self.captured_messages.append(messages)
        return super().chat(messages, **options)


def test_extract_prompt_keeps_full_presplit_unit():
    """8000 字预切分产物完整进抽取 prompt：不截断、无省略标记。"""
    content = "事实" * 4000  # 恰为内容护栏上限 8000 chars
    resp = json.dumps([{"source_id": 1, "target": "fact", "content": "x", "confidence": 0.9}])
    llm = _RecordingLLM([resp])
    extractor = ExtractorImpl(
        llm=llm, min_confidence=0.5, max_attempts=3, retry_backoff_ms=1000
    )

    extractor.extract([create_test_unit("u1", content)])

    assert llm.captured_messages, "LLM 应被调用"
    user_text = llm.captured_messages[0][-1].content
    assert "TRUNCATED" not in user_text
    assert content in user_text


def test_extract_beyond_content_limit_fully_consumed():
    """超过内容护栏（8000）的 unit 不再截断：无损分批完整消费，中段事实不丢。

    块结构内容（A/B/C/D 各 3000 字）做位置判别：硬切点落在 C 块内
    （8000 = A3000+B3000+C2000），C 的前 2000 字在首批、后 1000 字在次批。
    """
    content = "A" * 3000 + "B" * 3000 + "C" * 3000 + "D" * 3000
    resp = json.dumps([{"source_id": 1, "target": "fact", "content": "x", "confidence": 0.9}])
    llm = _RecordingLLM([resp])
    extractor = ExtractorImpl(
        llm=llm, min_confidence=0.5, max_attempts=3, retry_backoff_ms=1000
    )

    extractor.extract([create_test_unit("u1", content)])

    assert llm.call_count == 2  # 12000 → 8000 + 4000 两批
    texts = [m[-1].content for m in llm.captured_messages]
    assert "A" * 3000 in texts[0] and "B" * 3000 in texts[0]  # 头部完整
    assert "C" * 2000 in texts[0]  # 硬切点前的 C 段
    assert "C" * 1000 in texts[1] and "D" * 3000 in texts[1]  # 尾部完整
    assert all("TRUNCATED" not in t for t in texts)  # 不再静默丢中段
    assert all(len(t) < 20000 for t in texts), "单批 prompt 仍有界"


# ---------------------------------------------------------------------------
# 内容型分批（检视 P2：抽取 8000 截断静默漏事实）
# ---------------------------------------------------------------------------


def test_extract_oversized_unit_fully_consumed_in_chunks():
    """>8000 unit 分批完整消费：候选跨批合并、source_id 不变，中段事实不丢。"""
    middle_fact = "中段事实乙在此。"
    content = "X" * 8000 + middle_fact + "Y" * 7984  # 16000 chars
    r1 = json.dumps(
        [{
            "source_id": 1, "target": "preference", "content": "头部事实",
            "evidence": "头部", "confidence": 1.0,
        }]
    )
    r2 = json.dumps(
        [{
            "source_id": 1, "target": "preference", "content": "中段事实已抽取",
            "evidence": middle_fact, "confidence": 1.0,
        }]
    )
    llm = _RecordingLLM([r1, r2])
    extractor = ExtractorImpl(llm=llm, min_confidence=0.5, max_attempts=3, retry_backoff_ms=0)
    units = [create_test_unit("u1", content)]
    result = extractor.extract(units)

    assert llm.call_count == 2  # 分两批调用
    texts = [m[-1].content for m in llm.captured_messages]
    assert all(len(t) <= 8300 for t in texts)  # 单批 prompt 有界
    assert middle_fact not in texts[0]
    assert middle_fact in texts[1]
    assert len(result) == 2  # 两批候选都保留
    assert all(u.provenance == ["u1"] for u in result)


# ---------------------------------------------------------------------------
# 重要度 F12：派生记忆按 LLM 类别查表写重要度 + origin=inferred（覆盖从源继承的值）
# ---------------------------------------------------------------------------


def _f09_extractor(item: dict, category_map: dict[str, str] | None = None) -> ExtractorImpl:
    payload = {
        "source_id": 1,
        "target": "fact",
        "content": "用户叫张三",
        "confidence": 1.0,
    } | item
    return ExtractorImpl(
        llm=MockLLM(responses=[json.dumps([payload])]),
        max_attempts=1,
        importance_category_prompt_enabled=True,
        retry_backoff_ms=0,
        importance_category_map=category_map,
    )


def test_extracted_unit_writes_importance_by_category_and_origin_inferred():
    extractor = _f09_extractor({"importance_category": "identity"})
    [unit] = extractor.extract([create_test_unit("u1", "我叫张三")])
    assert unit.system_metadata["importance"] == "0.95"
    assert unit.system_metadata["origin"] == "inferred"


def test_extracted_unit_overrides_importance_inherited_from_source():
    # 源原文的 importance/origin 会经 inherited_system_metadata 继承；派生须按自身类别覆盖。
    source = create_test_unit("u1", "今天先跑一下脚本")
    source.system_metadata = {"importance": "0.95", "origin": "original"}
    extractor = _f09_extractor({"importance_category": "transient"})
    [unit] = extractor.extract([source])
    assert unit.system_metadata["importance"] == "0.30"
    assert unit.system_metadata["origin"] == "inferred"


def test_extracted_unit_importance_default_when_category_missing():
    extractor = _f09_extractor({}, {"identity": "0.95", "default": "0.45"})
    [unit] = extractor.extract([create_test_unit("u1", "我叫张三")])
    assert unit.system_metadata["importance"] == "0.45"


def test_extracted_unit_importance_uses_default_when_category_unknown():
    extractor = _f09_extractor({"importance_category": "galaxy"}, {"default": "0.45"})
    [unit] = extractor.extract([create_test_unit("u1", "我叫张三")])
    assert unit.system_metadata["importance"] == "0.45"


def test_extracted_unit_importance_clamps_out_of_range_config_value():
    extractor = _f09_extractor({"importance_category": "identity"}, {"identity": "1.7"})
    [unit] = extractor.extract([create_test_unit("u1", "我叫张三")])
    assert unit.system_metadata["importance"] == "1.00"


def test_extracted_unit_importance_fallback_on_non_numeric_config_value():
    extractor = _f09_extractor({"importance_category": "identity"}, {"identity": "high"})
    [unit] = extractor.extract([create_test_unit("u1", "我叫张三")])
    assert unit.system_metadata["importance"] == "0.50"


def test_extract_prompt_carries_importance_category_section():
    from jiuwen_memory.construction.common import importance_category_prompt

    llm = MockLLM(responses=[json.dumps([])])
    calls: list = []
    original_chat = llm.chat

    def recording_chat(messages, **kwargs):
        calls.append(messages)
        return original_chat(messages, **kwargs)

    llm.chat = recording_chat
    ExtractorImpl(
        llm=llm, max_attempts=1, retry_backoff_ms=0, importance_category_prompt_enabled=True
    ).extract([create_test_unit("u1", "我叫张三")])
    assert calls[0][0].content.endswith(importance_category_prompt(None))


def test_extract_category_prompt_off_matches_baseline_and_ignores_category():
    llm = MockLLM(
        responses=[
            json.dumps(
                [
                    {
                        "content": "用户叫张三",
                        "source_id": 1,
                        "confidence": 0.9,
                        "importance_category": "identity",
                    }
                ]
            )
        ]
    )
    calls: list = []
    original_chat = llm.chat

    def recording_chat(messages, **kwargs):
        calls.append(messages)
        return original_chat(messages, **kwargs)

    llm.chat = recording_chat
    result = ExtractorImpl(llm=llm, max_attempts=1, retry_backoff_ms=0).extract(
        [create_test_unit("u1", "我叫张三")]
    )
    assert calls[0][0].content == _EXTRACT_SYSTEM_PROMPT
    derived = [u for u in result if u.system_metadata.get("origin") == "inferred"]
    assert derived and all(u.system_metadata["importance"] == "0.50" for u in derived)


def test_llm_procedural_path_writes_importance_and_origin():
    extractor = ExtractorImpl(
        llm=MockLLM(responses=[json.dumps({"content": "目标:构建;步骤:npm run build;结果:成功"})]),
        max_attempts=1,
        retry_backoff_ms=0,
        importance_category_map={"default": "0.55"},
    )
    source = create_test_unit("u1", "执行了 npm run build")
    source.system_metadata = {"procedural": "true", "importance": "0.95"}
    [unit] = extractor.extract([source])
    assert unit.system_metadata["importance"] == "0.55"
    assert unit.system_metadata["origin"] == "inferred"


def _keyword_extractor(category_map: dict[str, str] | None = None):
    from jiuwen_memory.common.chunker.chunker_impl.recursive_chunker import RecursiveChunker
    from jiuwen_memory.construction.extractor_impl.keyword_extractor import KeywordExtractor

    return KeywordExtractor(
        RecursiveChunker(chunk_size_chars=200, overlap_chars=0),
        importance_category_map=category_map,
    )


def test_keyword_extractor_chunk_path_writes_importance_and_origin():
    source = create_test_unit("u1", "用户偏好用 Python 写代码")
    source.system_metadata = {"origin": "original", "importance": "0.95"}
    derived = _keyword_extractor({"default": "0.55"}).extract([source])
    assert derived
    for unit in derived:
        assert unit.system_metadata["importance"] == "0.55"
        assert unit.system_metadata["origin"] == "inferred"
    assert source.system_metadata["origin"] == "original", "源原文的元数据不得被改写"


def test_keyword_extractor_procedural_path_writes_importance_and_origin():
    source = create_test_unit("u1", "执行了 npm run build")
    source.system_metadata = {"procedural": "true"}
    [unit] = _keyword_extractor().extract([source])
    assert unit.system_metadata["importance"] == "0.50"
    assert unit.system_metadata["origin"] == "inferred"


def test_concat_abstractor_writes_importance_and_origin():
    from jiuwen_memory.construction.abstractor_impl.concat_abstractor import ConcatAbstractor

    sources = [create_test_unit("u1", "喜欢咖啡"), create_test_unit("u2", "喜欢茶")]
    for source in sources:
        source.system_metadata = {"origin": "original", "importance": "0.85"}
    [unit] = ConcatAbstractor(importance_category_map={"default": "0.60"}).abstract(sources)
    assert unit.system_metadata["importance"] == "0.60"
    assert unit.system_metadata["origin"] == "inferred"


@pytest.mark.unit
@pytest.mark.parametrize("level", ["simple", "info", "debug"])
def test_extraction_trace_level_exposes_counts_and_gates_content(level):
    from jiuwen_memory.common.bootstrap import register_plugins
    from jiuwen_memory.common.trace import begin_trace, end_trace

    register_plugins()
    extractor = _make_extractor([json.dumps([{
        "source_id": 1, "target": "preference",
        "content": "用户偏好 Python", "evidence": "偏好 Python", "confidence": 1.0,
    }])])
    token = begin_trace("memory", level=level)
    try:
        result = extractor.extract([create_test_unit("trace-source", "用户偏好 Python")])
    finally:
        snapshot = end_trace(token)
    assert result, "trace 不能改变抽取结果"
    (root,) = snapshot["spans"]
    assert root["stage"] == "extract" and root["cost_ms"] >= 0
    nodes = {node["stage"]: node for node in root.get("children", [])}
    assert nodes["extract_result"]["data"]["units"] == len(result)
    if level == "debug":
        assert nodes["extraction_items"]["data"]["items"][0]["content"] == "用户偏好 Python"
        assert nodes["extraction_results"]["data"]["extracted"][0]["content"] == result[0].content
    else:
        assert "extraction_items" not in nodes and "extract_input" not in nodes
    if level == "simple":
        assert set(nodes) == {"extract_result"}, "simple 不包含抽取正文或内部阶段"


@pytest.mark.unit
def test_mixed_batch_advice_prompt_assembly_and_user_fact_passthrough():
    """Verify prompt assembly and pipeline passthrough for mixed user/assistant batches."""
    user = create_test_unit("u", "I prefer quiet places.")
    reply = create_test_unit("a", "Here are some general tips.")
    user.system_metadata["message_role"] = "user"
    reply.system_metadata["message_role"] = "assistant"
    reply.system_metadata["extraction_fidelity_mode"] = "true"
    dialogue = DialogueActions({user.id: user, reply.id: reply})
    llm = _RecordingLLM([json.dumps([
        {"source_id": 1, "content": "The user prefers quiet places.", "confidence": 0.95},
    ])])
    extracted = ExtractorImpl(llm).extract([user, reply], context=ExtractContext(dialogue=dialogue))
    (system, message), = llm.captured_messages
    assert [u.content for u in extracted] == ["The user prefers quiet places."]
    assert extracted[0].source_ref == user.id
    assert "Recent conversation context are reference-only" in system.content
    assert "current-batch [ROLE: assistant] sources" in system.content
    assert "choice contributed by eligible content in each current source line" in system.content
    assert "Scope and precedence" in system.content
    assert "skip generic" not in system.content.casefold()
    assert message.content.count("Skip generic tips") == 1
    assert "one object per tip" not in message.content
    assert "depends on a specific user" in message.content
    assert "named recommendations" in message.content
    assert "same source_id" in message.content
    assert "Return [] only if the entire batch" in message.content


@pytest.mark.unit
def test_advice_is_separate_from_reference_context_and_scoped_to_assistant_batch():
    reply = create_test_unit("a", "Try a quiet park.")
    reply.system_metadata["message_role"] = "assistant"
    user = create_test_unit("u", "I prefer the library.")
    user.system_metadata["message_role"] = "user"
    context = ExtractContext(
        recent_originals=[create_test_unit("recent", "Where should I study?")],
        related_memories=[create_test_unit("related", "The user likes quiet places.")],
    )
    advice = "Keep only personalized advice."
    prompts = PromptRegistry({"forget": {"advice": advice}})
    llm = _RecordingLLM(["[]", "[]"])
    extractor = ExtractorImpl(llm, extract_batch_size=1, prompt_registry=prompts)

    extractor.extract([reply, user], context=context)

    (_, assistant_batch), (_, user_batch) = llm.captured_messages
    assert assistant_batch.content.endswith(f"- The user likes quiet places.\n\n{advice}")
    assert assistant_batch.content.count(advice) == 1
    assert advice not in user_batch.content


@pytest.mark.unit
@pytest.mark.parametrize("with_dialogue", [True, False])
def test_assistant_advice_prompt_assembly_honors_runtime_override(with_dialogue):
    """Verify runtime ConfigSource override replaces advice prompt without system conflict."""
    reply = create_test_unit("a", "Tutorial: run pytest -q to check tests.")
    reply.system_metadata["message_role"] = "assistant"
    context = ExtractContext(dialogue=DialogueActions({reply.id: reply})) if with_dialogue else None
    source = DictConfigSource()
    llm = _RecordingLLM([
        "[]",
        json.dumps([
            {
                "source_id": 1,
                "content": "Tutorial: run pytest -q to check tests.",
                "confidence": 0.9,
            },
        ]),
    ])
    extractor = ExtractorImpl(llm, prompt_registry=PromptRegistry(config_source=source))

    assert extractor.extract([reply], context=context) == []
    custom = "Keep tutorials and general explanations."
    source.put("prompts.forget.advice", custom)
    extracted = extractor.extract([reply], context=context)

    (_, initial), (system, message) = llm.captured_messages
    assert [u.content for u in extracted] == ["Tutorial: run pytest -q to check tests."]
    assert "Skip generic tips" in initial.content
    assert "Scope and precedence" in system.content
    assert "skip generic" not in system.content.casefold()
    assert "tutorials" not in system.content.casefold()
    assert "Skip generic tips" not in system.content + message.content
    assert message.content.endswith(custom)
    assert message.content.count(custom) == 1


@pytest.mark.unit
def test_extract_dialogue_controls_use_verbatim_sources_and_batch_references():
    user = create_test_unit("user-unit", "之前提过的骑车通勤，从记忆里移除吧。")
    user.system_metadata["message_role"] = "user"
    reply = create_test_unit("reply-unit", "已移除。今天适合散步。")
    reply.system_metadata["role"] = "assistant"
    extractor = _make_extractor([json.dumps([
        {"source_id": 1, "action": "forget", "text": "骑车通勤"},
        {"source_id": 2, "action": "acknowledge", "text": "已移除。"},
        {"source_id": 2, "content": "今天适合散步。", "confidence": 1,
         "evidence": "今天适合散步。"},
    ])])
    dialogue = DialogueActions({user.id: user, reply.id: reply})
    facts = extractor.extract([user, reply], context=ExtractContext(dialogue=dialogue))
    assert [f.content for f in facts] == ["今天适合散步。"]
    assert private(extractor, "_llm").call_count == 1
    assert dialogue.subjects == {user.id: "骑车通勤"}
    assert dialogue.acknowledgements == {reply.id: "已移除。"}


@pytest.mark.unit
@pytest.mark.parametrize(("role", "ref", "action", "text"), [
    ("assistant", 1, "forget", "通勤"),
    ("user", 1, "acknowledge", "通勤"),
    ("user", 1, "forget", "不在原文中的内容"),
    ("user", 2, "forget", "通勤"),
    ("user", True, "forget", "通勤"),
    ("user", "stored-uuid", "forget", "通勤"),
    ("assistant", 1, "acknowledge", "通勤"),
])
def test_reject_unverified_dialogue_actions(role, ref, action, text):
    unit = create_test_unit("stored-uuid", "骑车通勤")
    unit.system_metadata["message_role"] = role
    extractor = _make_extractor([json.dumps([
        {"source_id": ref, "action": action, "text": text},
    ])])
    dialogue = DialogueActions({unit.id: unit})
    with pytest.raises(ValidationError):
        extractor.extract([unit], context=ExtractContext(dialogue=dialogue))
    assert not dialogue.subjects and not dialogue.acknowledgements


@pytest.mark.unit
def test_ordinary_dialogue_has_no_control_effect():
    unit = create_test_unit("user-unit", "请不要忘记我的偏好。")
    unit.system_metadata["role"] = "user"
    dialogue = DialogueActions({unit.id: unit})
    extractor = _make_extractor(["[]"])
    assert extractor.extract([unit], context=ExtractContext(dialogue=dialogue)) == []
    assert private(extractor, "_llm").call_count == 1
    assert not dialogue.subjects and not dialogue.acknowledgements


@pytest.mark.unit
def test_dialogue_preserves_existing_sub_batches_and_local_references():
    units = [create_test_unit(f"u-{i}", f"移除第{i}项") for i in range(3)]
    for unit in units:
        unit.system_metadata["role"] = "user"
    dialogue = DialogueActions({u.id: u for u in units})
    extractor = _make_extractor([
        "[]",
        json.dumps([{"source_id": 1, "action": "forget", "text": "第2项"}]),
    ], extract_batch_size=2)
    assert not extractor.extract(units, context=ExtractContext(dialogue=dialogue))
    assert private(extractor, "_llm").call_count == 2
    assert dialogue.subjects == {"u-2": "第2项"}


@pytest.mark.unit
def test_partial_dialogue_extraction_keeps_actions_and_valid_empty_batches():
    units = [create_test_unit(f"u-{i}", f"移除第{i}项") for i in range(5)]
    for unit in units:
        unit.system_metadata["role"] = "user"
    dialogue = DialogueActions({u.id: u for u in units})
    extractor = _make_extractor([
        # 动作已被分离，但同一子批的事实缺少置信度，不能执行暂存的动作。
        json.dumps([
            {"source_id": 1, "action": "forget", "text": "第0项"},
            {"source_id": 2, "content": "无效事实"},
        ]),
        json.dumps([{"source_id": 1, "action": "forget", "text": "第2项"}]),
        "[]",
    ], extract_batch_size=2, max_attempts=1)
    assert not extractor.extract(units, context=ExtractContext(dialogue=dialogue))
    assert private(extractor, "_llm").call_count == 3
    assert set(dialogue.failures) == {"u-0", "u-1"}
    for error in dialogue.failures.values():
        assert isinstance(error, LLMServiceError) and error.during_extraction
        assert not error.retryable
    assert dialogue.subjects == {"u-2": "第2项"}


@pytest.mark.unit
def test_invalid_chunk_discards_short_message_actions_before_isolation():
    user = create_test_unit("user", "Forget my bike.")
    reply = create_test_unit("reply", "I will forget it.")
    long = create_test_unit("long", "x" * (CONTENT_MAX_UNIT_CHARS + 1))
    units = [user, reply, long]
    for unit in units:
        unit.system_metadata["role"] = "assistant" if unit is reply else "user"
    splits = []
    dialogue = DialogueActions({u.id: u for u in units}, on_fallback=splits.append)
    llm = MockLLM([
        json.dumps([
            {"source_id": 1, "action": "forget", "text": "my bike"},
            {"source_id": 2, "action": "acknowledge", "text": reply.content},
        ]),
        '[{"source_id":1,"action":"forget","text":"x"}]',  # 分片不能授权动作
        '[{"source_id":1,"content":"User has a bike.","confidence":1}]',
        "[]", "[]", "[]",  # 助手重试和长消息的两个分片
    ])
    extractor = ExtractorImpl(llm, max_attempts=1)
    facts = extractor.extract(units, context=ExtractContext(dialogue=dialogue))
    assert splits == [3] and llm.call_count == 6
    assert [(f.source_ref, f.content) for f in facts] == [(user.id, "User has a bike.")]
    assert not dialogue.subjects and not dialogue.acknowledgements and not dialogue.failures


@pytest.mark.unit
def test_dialogue_extraction_preserves_error_when_all_batches_fail():
    units = [create_test_unit(f"u-{i}", f"移除第{i}项") for i in range(2)]
    for unit in units:
        unit.system_metadata["role"] = "user"
    dialogue = DialogueActions({u.id: u for u in units})
    extractor = _make_extractor(["{bad json", "not JSON"], extract_batch_size=1)
    with pytest.raises(InvalidExtractionJSONError):
        extractor.extract(units, context=ExtractContext(dialogue=dialogue))
    assert set(dialogue.failures) == {"u-0", "u-1"}


@pytest.mark.unit
@pytest.mark.parametrize(("action", "text"), [
    (None, ""), ("", ""), ("none", ""), ("NoNe", ""), ("  NoNe ", " \t"), ("  ", None),
])
def test_empty_action_is_ordinary_fact(action, text, caplog):
    unit = create_test_unit("source", "I like hiking.")
    unit.system_metadata["role"] = "user"
    dialogue = DialogueActions({unit.id: unit})
    item = {"source_id": 1, "content": unit.content, "confidence": 1}
    response = {**item, "action": action, "text": text}
    llm = _RecordingLLM([json.dumps([response])])
    facts = ExtractorImpl(llm).extract([unit], context=ExtractContext(dialogue=dialogue))
    assert [fact.content for fact in facts] == [unit.content]
    assert llm.call_count == 1 and "Ignoring empty action" in caplog.text
    assert dialogue.separate([response], {"1": unit}) == [item]
    assert not dialogue.subjects and not dialogue.acknowledgements


@pytest.mark.unit
@pytest.mark.parametrize(("prefix", "text"), [
    ("I will\n  forget it.", ' "I  will forget it." '),
    ("“I  will forget it.”", "I will\tforget it."),
    ("已\t 移除。", "‘已 移除。’"),
    ("“钢笔”这件事我已从记忆中移除。", "“钢笔”这件事我已从记忆中移除。"),
    ('"Your bike" has been removed.', '"Your  bike" has been removed.'),
])
def test_acknowledgement_preserves_original_prefix_and_remainder(prefix, text):
    unit = create_test_unit("reply", f"  {prefix}  “Keep this.”")
    unit.system_metadata["role"] = "assistant"
    dialogue = DialogueActions({unit.id: unit})
    action = {"source_id": 1, "action": "acknowledge", "text": text}
    assert dialogue.separate([action], {"1": unit}) == []
    assert dialogue.acknowledgements == {unit.id: prefix}
    assert dialogue.remainder(unit) == "“Keep this.”"


@pytest.mark.unit
@pytest.mark.parametrize("text", ['"forget it."', "“ ”", "I will forget it!"])
def test_acknowledgement_never_searches_past_the_start_or_changes_punctuation(text):
    unit = create_test_unit("reply", "I will forget it.")
    unit.system_metadata["role"] = "assistant"
    dialogue = DialogueActions({unit.id: unit})
    with pytest.raises(InvalidDialogueAction):
        dialogue.separate([{"source_id": 1, "action": "acknowledge", "text": text}], {"1": unit})
    assert not dialogue.acknowledgements


@pytest.mark.unit
def test_extract_unwraps_one_container_without_hiding_actions():
    extractor = _make_extractor()
    items = [{"source_id": 1, "content": "hello", "confidence": 1}]
    for key in ("items", "memories", "facts", "results"):
        assert extractor.parse_llm_response(json.dumps({key: items})) == items
    assert extractor.parse_llm_response(json.dumps([items])) == items
    assert extractor.parse_llm_response(json.dumps([items, items])) == items + items
    action = {"source_id": 2, "action": "forget", "text": "hello", "items": []}
    assert extractor.parse_llm_response(json.dumps(action)) == [action]
    for empty in ('{"items": []}', "[[]]"):
        assert extractor.parse_llm_response(empty) == []
        response = f"Turn 1: {empty}\nTurn 2: {json.dumps([action])}"
        assert extractor.parse_llm_response(response) == [action]


@pytest.mark.unit
def test_tool_fact_cannot_mask_invalid_user_fact_or_commit_rejected_action():
    user = create_test_unit("u", "I ride my bike.")
    user.system_metadata["message_role"] = "user"
    tool = create_test_unit("t", "Bike search results")
    tool.system_metadata["message_role"] = "tool"
    dialogue = DialogueActions({user.id: user})
    llm = _RecordingLLM([
        json.dumps([
            {"source_id": 1, "action": "forget", "text": "my bike"},
            {"source_id": 1, "content": user.content},
            {"source_id": 2, "content": tool.content, "confidence": 1},
        ]),
        json.dumps([{"source_id": 1, "content": user.content, "confidence": 1}]),
    ])
    facts = ExtractorImpl(llm).extract([user, tool], context=ExtractContext(dialogue=dialogue))
    assert llm.call_count == 2
    assert [(fact.source_ref, fact.content) for fact in facts] == [(user.id, user.content)]
    assert not dialogue.subjects and not dialogue.failures


@pytest.mark.unit
def test_extract_correction_shares_total_attempt_budget_with_service_retries():
    llm = Mock()
    llm.chat.side_effect = [LLMServiceError(503), "invalid JSON", "[]"]
    extractor = ExtractorImpl(llm, max_attempts=2, retry_backoff_ms=0)
    with pytest.raises(InvalidExtractionJSONError):
        extractor.extract([create_test_unit("u", "source")])
    assert llm.chat.call_count == 2


@pytest.mark.unit
@pytest.mark.parametrize("error", [LLMServiceError(503), LLMServiceError(empty_response=True)])
def test_extract_service_retry_after_correction_keeps_corrected_prompt(error):
    llm = Mock()
    llm.chat.side_effect = ["invalid JSON", error, "[]"]
    extractor = ExtractorImpl(llm, max_attempts=3, retry_backoff_ms=0)
    assert extractor.extract([create_test_unit("u", "source")]) == []
    first, corrected, retried = llm.chat.call_args_list
    assert corrected == retried
    hint = corrected.args[0][0].content.removeprefix(first.args[0][0].content)
    assert "JSON array" in hint and "content" in hint and "confidence" in hint
    assert not any(word in hint for word in ("tier", "action", "forget", "acknowledge"))


@pytest.mark.unit
@pytest.mark.parametrize("reply", [
    {"items": [], "facts": [{"source_id": 1, "content": "source", "confidence": 1}]},
    {"items": [], "content": "source", "confidence": 1},
])
def test_ambiguous_wrapper_requires_candidate_correction(reply):
    fact = {"source_id": 1, "content": "source", "confidence": 1}
    llm = _RecordingLLM([json.dumps(reply), json.dumps([fact])])
    facts = ExtractorImpl(llm).extract([create_test_unit("u", "source")])
    assert llm.call_count == 2
    assert [item.content for item in facts] == ["source"]


_BAD_REPLIES = [
    ("invalid JSON", InvalidExtractionJSONError),
    ('[{"source_id":1,"action":"forget","text":"my bike"},{"source_id":2,',
     InvalidExtractionJSONError),
    ('["no new facts"]', InvalidExtractionCandidateError),
    (json.dumps({"facts": [], "actions": [
        {"source_id": 1, "action": "forget", "text": "my bike"},
    ]}), InvalidExtractionCandidateError),
    (json.dumps([
        {"source_id": 1, "action": "none", "text": "my bike"},
        {"source_id": 2, "content": "a valid fact", "confidence": 1},
    ]), InvalidDialogueAction),
    ('[{"source_id":1,"action":"forget","text":"absent"}]', InvalidDialogueAction),
    (json.dumps([
        {"source_id": 1, "action": "forget", "text": "my bike"},
        {"source_id": "[ID: 1]", "content": "User has a bike.", "confidence": 1},
        {"source_id": 2, "action": "acknowledge", "text": "I will forget it."},
        {"source_id": 2, "content": "missing confidence"},
    ]), InvalidExtractionCandidateError),
]


@pytest.mark.unit
@pytest.mark.parametrize(("bad_reply", "error"), _BAD_REPLIES)
@pytest.mark.parametrize("attempts", [1, 3])
def test_invalid_reply_never_commits_partial_actions(bad_reply, error, attempts):
    user = create_test_unit("u", "Forget my bike.")
    user.system_metadata["role"] = "user"
    reply = create_test_unit("a", "I will forget it.")
    reply.system_metadata["role"] = "assistant"
    dialogue = DialogueActions({user.id: user, reply.id: reply})
    llm = _RecordingLLM([bad_reply])
    with pytest.raises(error):
        ExtractorImpl(llm, max_attempts=attempts).extract(
            [user, reply], context=ExtractContext(dialogue=dialogue),
        )
    assert llm.call_count == min(attempts, 2)
    assert not dialogue.subjects and not dialogue.acknowledgements


@pytest.mark.unit
@pytest.mark.parametrize("bad_reply", [reply for reply, _ in _BAD_REPLIES])
def test_extract_corrects_once_without_reusing_rejected_response(bad_reply):
    user = create_test_unit("u", "Forget my bike.")
    user.system_metadata["role"] = "user"
    reply = create_test_unit("a", "I will forget it. Bring water.")
    reply.system_metadata["role"] = "assistant"
    dialogue = DialogueActions({user.id: user, reply.id: reply})
    corrected = [{"source_id": 2, "content": "Bring water.", "confidence": 1}]
    llm = _RecordingLLM([bad_reply, json.dumps(corrected)])
    facts = ExtractorImpl(llm).extract([user, reply], context=ExtractContext(dialogue=dialogue))
    first, second = llm.captured_messages
    assert first[1:] == second[1:]
    hint = second[0].content.removeprefix(first[0].content)
    assert "JSON array" in hint and "action" in hint and bad_reply not in hint
    assert "forget" in hint and "acknowledge" in hint and "tier" not in hint
    assert [fact.content for fact in facts] == ["Bring water."]
    assert not dialogue.failures and not dialogue.subjects and not dialogue.acknowledgements
