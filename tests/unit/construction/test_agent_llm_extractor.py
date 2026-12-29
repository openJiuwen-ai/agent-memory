"""AgentLlmExtractor（agent_llm target）单元测试（F09 §5）。

覆盖：
- language=cn（默认）/ en 两装配态的 prompt 面选择；非法 language 兜底 cn；
- prompt 是 user↔agent 场景重定向版（非 llm 的人际对话版）；
- 输出契约恒英文（source_id / tier / memory_class 枚举 / schema 骨架），解析管线继承 llm；
- memory_class 抽取时同步判定：合法值落 system_metadata、非法/缺失兜底 long_term_memory；
- user 侧模板双语（observation_date 前缀、context 参考段）；
- fidelity suffix 双语 opt-in；
- llm target 类属性化回归（默认实例 prompt 面 = 模块常量，行为零变化）。
"""

import json
import logging

import pytest

from jiuwen_memory.common.llm.base import LlmProducer
from jiuwen_memory.common.type_def import MD_TITLE_KEY, MEMORY_CLASS_KEY, MemoryTier
from jiuwen_memory.config import AssemblyContext
from jiuwen_memory.construction.base import ExtractContext
from jiuwen_memory.construction.common import importance_category_prompt
from jiuwen_memory.construction.extractor import ExtractorProducer, InvalidExtractionCandidateError
from jiuwen_memory.construction.extractor_impl.agent_llm_extractor import (
    _EXTRACT_SYSTEM_PROMPT_CN,
    _EXTRACT_SYSTEM_PROMPT_EN,
    _EXTRACTION_FIDELITY_SUFFIX_CN,
    _EXTRACTION_FIDELITY_SUFFIX_EN,
    AgentLlmExtractor,
)
from jiuwen_memory.construction.extractor_impl.document_fact_extractor import DocumentFactExtractor
from jiuwen_memory.construction.extractor_impl.llm_extractor import (
    _CONTEXT_SECTION_TEMPLATES,
    _EXTRACT_SYSTEM_PROMPT,
    _EXTRACTION_FIDELITY_SUFFIX,
    _OBSERVATION_DATE_PREFIX,
    _PROCEDURAL_SYSTEM_PROMPT,
    ExtractorImpl,
    _format_context_block,
)
from jiuwen_memory.construction.extractor_impl.team_llm_extractor import TeamLlmExtractor
from jiuwen_memory.construction.message_role import DialogueActions
from jiuwen_memory.construction.prompt_guard import CONTENT_MAX_UNIT_CHARS
from tests.unit.construction.fixtures import MockLLM, create_test_unit

pytestmark = pytest.mark.unit


class RecordingLLM(MockLLM):
    """MockLLM 的记录版：保存每次收到的 messages，供 prompt 选择断言。"""

    def __init__(self, responses: list[str] | None = None) -> None:
        super().__init__(responses=responses)
        self.calls: list[list] = []

    def chat(self, messages: list, **options: object) -> str:
        self.calls.append(messages)
        return super().chat(messages, **options)


class FailingLLM(RecordingLLM):
    """每次调用都失败的 LLM：记录调用后抛错，供总尝试次数断言。"""

    def chat(self, messages: list, **options: object) -> str:
        self.calls.append(messages)
        raise RuntimeError("down")


def _make(
    responses: list[str] | None = None, language: str = "cn",
    extractor_type: type[AgentLlmExtractor] = AgentLlmExtractor,
) -> tuple[AgentLlmExtractor, RecordingLLM]:
    llm = RecordingLLM(responses=responses)
    extractor = extractor_type(
        llm=llm, language=language, importance_category_prompt_enabled=True
    )
    return extractor, llm


def _candidate_json(
    source_id: int = 1, memory_class: str | None = "daily_memory", tier: str | None = None
) -> str:
    """带合法 source_id 的单条候选（走通解析与回绑）。

    memory_class=None 时省略该字段（测缺失兜底）；默认 "daily_memory"（聚餐是
    短期安排，与 prompt 里的 daily_memory 例句同款）。
    """
    item = {
        "source_id": source_id,
        "target": "fact",
        "content": "用户计划周五晚聚餐",
        "title": "聚餐安排",
        "tags": ["聚餐"],
        "confidence": 1.0,
    }
    if memory_class is not None:
        item["memory_class"] = memory_class
    if tier is not None:
        item["tier"] = tier
    return json.dumps([item])


# ---------------------------------------------------------------------------
# T-AL-01/02/03：language 装配态选择
# ---------------------------------------------------------------------------


def test_default_language_cn():
    """默认 language=cn：主 prompt 取 CN 常量。"""
    ext, _ = _make()
    assert ext.EXTRACT_SYSTEM_PROMPT is _EXTRACT_SYSTEM_PROMPT_CN, "默认应选 CN 指令面"


def test_language_en():
    """显式 language=en：主 prompt 取 EN 常量。"""
    ext, _ = _make(language="en")
    assert ext.EXTRACT_SYSTEM_PROMPT is _EXTRACT_SYSTEM_PROMPT_EN, "显式 en 应选 EN 指令面"


def test_invalid_language_fallback_cn():
    """非法 language 兜底 cn。"""
    ext, _ = _make(language="fr")
    assert ext.EXTRACT_SYSTEM_PROMPT is _EXTRACT_SYSTEM_PROMPT_CN, "非法 language 应回落 cn"


@pytest.mark.parametrize(
    "extractor_type",
    [AgentLlmExtractor, DocumentFactExtractor, TeamLlmExtractor],
)
def test_non_dialogue_extractors_declare_no_dialogue_actions(
    extractor_type: type[AgentLlmExtractor],
):
    """Agent 及其文档/团队子类不得意外启用对话动作路径。"""
    extractor, _ = _make(extractor_type=extractor_type)

    assert extractor.supports_dialogue([create_test_unit("u1", "遗忘这条")]) is False


# ---------------------------------------------------------------------------
# T-AL-04/05：场景重定向与输出契约
# ---------------------------------------------------------------------------


def test_prompts_are_agent_directed():
    """CN/EN 主 prompt 均为 user↔agent 场景重定向版。"""
    assert "这是一场用户与助手的对话" in _EXTRACT_SYSTEM_PROMPT_CN, "CN 版应声明 user↔agent 场景"
    assert "以用户为中心" in _EXTRACT_SYSTEM_PROMPT_CN, "CN 版应声明以用户为中心提取"
    assert "between a user and the assistant" in _EXTRACT_SYSTEM_PROMPT_EN, "EN 版应声明场景"
    assert "user-centred" in _EXTRACT_SYSTEM_PROMPT_EN, "EN 版应声明提取中心"


def test_en_prompt_not_reuse_baseline():
    """EN 版为新写重定向版，不复用 llm 的人际对话方向 _EXTRACT_SYSTEM_PROMPT。"""
    assert _EXTRACT_SYSTEM_PROMPT_EN is not _EXTRACT_SYSTEM_PROMPT, "EN 版应独立常量"
    assert (
        "conversation between a user and the assistant" not in _EXTRACT_SYSTEM_PROMPT
    ), "人际对话基线不应含 user↔agent 场景声明"


def test_output_contract_fields_english_in_both():
    """输出契约恒英文：两版都含 source_id / tier / memory_class 枚举 / schema 骨架。"""
    for prompt in (_EXTRACT_SYSTEM_PROMPT_CN, _EXTRACT_SYSTEM_PROMPT_EN):
        assert '"source_id"' in prompt, "契约字段名恒英文"
        assert '"source_id": 1' in prompt
        assert '"evidence"' in prompt
        assert "32049cd0-5f7c-419f-928f-503b24318f7c" not in prompt
        assert '"episodic" | "semantic" | "procedural"' in prompt, "tier 枚举值恒英文"
        assert (
            '"user_profile" | "long_term_memory" | "daily_memory"' in prompt
        ), "memory_class 枚举值恒英文"
        assert '"event_date"' in prompt, "schema 骨架恒英文"
    assert "文本行号" in _EXTRACT_SYSTEM_PROMPT_CN
    assert "text line number" in _EXTRACT_SYSTEM_PROMPT_EN


def test_memory_class_described_in_prompts():
    """两版 prompt 都体现先完整记 daily_memory、拿不准长期价值只留 daily_memory 的漏斗。"""
    assert '"memory_class"' in _EXTRACT_SYSTEM_PROMPT_CN, "CN 版应含字段说明"
    assert "判定顺序" in _EXTRACT_SYSTEM_PROMPT_CN, "CN 版应含判定顺序"
    assert (
        '先按独立主题完整记入 "daily_memory"' in _EXTRACT_SYSTEM_PROMPT_CN
    ), "CN 版应要求先完整记入 daily_memory"
    assert (
        '拿不准是否有长期价值时只记入 "daily_memory"' in _EXTRACT_SYSTEM_PROMPT_CN
    ), "CN 版应约束拿不准时只记入 daily_memory"
    assert '拿不准时用 "long_term_memory"' not in _EXTRACT_SYSTEM_PROMPT_CN
    assert "背景起因与" in _EXTRACT_SYSTEM_PROMPT_CN and "不拆成缺乏上下文的零碎短句" in (
        _EXTRACT_SYSTEM_PROMPT_CN
    )

    assert '"memory_class"' in _EXTRACT_SYSTEM_PROMPT_EN, "EN 版应含字段说明"
    assert "Order of decision" in _EXTRACT_SYSTEM_PROMPT_EN, "EN 版应含判定顺序"
    assert (
        'first record each substantive matter completely in "daily_memory"'
        in _EXTRACT_SYSTEM_PROMPT_EN
    ), "EN 版应要求先完整记入 daily_memory"
    assert (
        'keep it in "daily_memory" only' in _EXTRACT_SYSTEM_PROMPT_EN
    ), "EN 版应约束拿不准时只留 daily_memory"
    assert 'When unsure, "long_term_memory"' not in _EXTRACT_SYSTEM_PROMPT_EN
    assert "do not split into" in _EXTRACT_SYSTEM_PROMPT_EN and (
        "actor/subject" in _EXTRACT_SYSTEM_PROMPT_EN
    )


@pytest.mark.parametrize(
    ("language", "order", "world_facts", "example", "reference"),
    [
        ("cn", "判定顺序", "世界与他人", "用户的母校创办于 1928 年", "上述定义"),
        (
            "en", "Order of decision", "world or others",
            "The user's alma mater was founded in 1928", "definitions above",
        ),
    ],
    ids=["cn", "en"],
)
def test_world_facts_in_durable_memory_prompt(language, order, world_facts, example, reference):
    """F09 §4.3：两阶段规则与长期类别都覆盖外部事实，判定顺序复用字段定义。"""
    extractor, llm = _make(["[]"], language)
    extractor.extract([_message("source", "user", example)])
    prompt = llm.calls[0][0].content
    rules = prompt.split("(2)", 1)[1].split("\n\n", 1)[0]
    fields, decision = prompt.split('- "memory_class"', 1)[1].split(order, 1)
    long_term = " ".join(fields.split('"long_term_memory"', 1)[1].split())
    assert world_facts in " ".join(rules.rsplit('"long_term_memory"', 1)[1].split())
    assert world_facts in long_term
    assert example in long_term
    classification = long_term.split(example, 1)[1]
    assert '"long_term_memory"' in classification
    assert '"project_fact"' in classification and "false" in classification
    assert reference in decision.split('- "confidence"', 1)[0]


# ---------------------------------------------------------------------------
# T-AL-13/14/15：memory_class 抽取时同步判定与值域收口（F09）
# ---------------------------------------------------------------------------


def test_memory_class_lands_in_system_metadata():
    """合法 memory_class 经 build_candidates 透传落 system_metadata[MEMORY_CLASS_KEY]。"""
    ext, _ = _make(responses=[_candidate_json(memory_class="daily_memory")])
    result = ext.extract([create_test_unit("u1", "周五晚上聚餐，4个人")])

    assert len(result) == 1, "应产出 1 条派生 unit"
    assert result[0].system_metadata[MEMORY_CLASS_KEY] == "daily_memory", (
        "合法三类应原样落 system_metadata，不被改写"
    )


def test_memory_class_invalid_falls_back():
    """非法值（不在三类枚举内）兜底 long_term_memory，不透传坏值污染 md 分流。"""
    ext, _ = _make(responses=[_candidate_json(memory_class="profile")])
    result = ext.extract([create_test_unit("u1", "用户偏好书面交接")])

    assert result[0].system_metadata[MEMORY_CLASS_KEY] == "long_term_memory", (
        "非法 memory_class 应兜底 long_term_memory——md 落盘分流键不能收到未知值"
    )


def test_memory_class_missing_falls_back():
    """LLM 未输出 memory_class（如 procedural 汇总路径）静默兜底 long_term_memory。"""
    ext, _ = _make(responses=[_candidate_json(memory_class=None)])
    result = ext.extract([create_test_unit("u1", "用户的项目选了杭州区域")])

    assert result[0].system_metadata[MEMORY_CLASS_KEY] == "long_term_memory", (
        "缺失 memory_class 应静默兜底 long_term_memory（无 warning 噪音）"
    )


@pytest.mark.parametrize(
    ("source_class", "candidate_class", "explicit_class"),
    [
        (None, None, "long_term_memory"),
        ("daily_memory", "invalid", "long_term_memory"),
        ("daily_memory", None, "daily_memory"),
    ],
)
def test_batch_dedup_uses_effective_class(source_class, candidate_class, explicit_class):
    source = create_test_unit("u1", "使用 Alpha 节点")
    if source_class:
        source.system_metadata[MEMORY_CLASS_KEY] = source_class
    first = json.loads(_candidate_json(memory_class=candidate_class))[0]
    first["content"] = "使用 Alpha 节点"
    second = {**first, "content": "使用  ALPHA 节点", "memory_class": explicit_class}
    ext, _ = _make([json.dumps([first, second])])

    result = ext.extract([source])

    assert len(result) == 1, "同一最终类别内应折叠大小写与空白差异"
    assert result[0].system_metadata[MEMORY_CLASS_KEY] == explicit_class
    assert result[0].content == first["content"]


@pytest.mark.parametrize("extractor_type", [AgentLlmExtractor, DocumentFactExtractor])
def test_sibling_credentials_reject_wrapper_without_dialogue_correction(extractor_type):
    source = create_test_unit("u", "Sample-A")
    source.system_metadata["role"] = "user"
    fact = dict(source_id=1, content="Sample-A", confidence=1, project_fact=False)
    reply = {"memories": [fact], "credentials": [dict(fact, is_credential=True)]}
    extractor, llm = _make([json.dumps(reply), "[]"], extractor_type=extractor_type)
    dialogue = DialogueActions({source.id: source})
    with pytest.raises(InvalidExtractionCandidateError):
        extractor.extract([source], context=ExtractContext(dialogue=dialogue))
    assert llm.call_count == 1 and "1=user" not in llm.calls[0][0].content


@pytest.mark.parametrize("credential_first", [True, False])
def test_conflicting_credential_label_does_not_publish_plain_copy(tmp_path, credential_first):
    from jiuwen_memory.storage.markdown_impl.local_markdown_store import LocalMarkdownStore

    source = create_test_unit()
    ordinary = json.loads(_candidate_json())[0]
    ordinary.update(content="测试标记 Sample-A", project_fact=False)
    credential = {**ordinary, "content": "  测试标记 Sample-A ", "is_credential": True}
    summary = {**ordinary, "content": "用户已完成授权配置"}
    pair = [credential, ordinary] if credential_first else [ordinary, credential]
    items = [*pair, credential, summary]
    ext, _ = _make([json.dumps(items)], extractor_type=DocumentFactExtractor)
    result = ext.extract([source])

    assert len(result) == 2
    protected, diary = result
    assert protected.system_metadata[MEMORY_CLASS_KEY] == "long_term_memory"
    assert protected.system_metadata["is_credential"] == "true"
    assert diary.system_metadata[MEMORY_CLASS_KEY] == "daily_memory"
    LocalMarkdownStore(root=str(tmp_path)).write(source.scope, result)
    long_term = (tmp_path / "memory" / "MEMORY.md").read_text(encoding="utf-8")
    daily_file, = (tmp_path / "memory" / "daily_memory").glob("*.md")
    daily = daily_file.read_text(encoding="utf-8")
    assert long_term.count(ordinary["content"]) == 1
    assert ordinary["content"] not in daily
    assert summary["content"] in daily


def test_credential_conflict_requires_same_source_and_exact_text():
    sources = [create_test_unit("u1"), create_test_unit("u2")]
    ordinary = json.loads(_candidate_json())[0]
    ordinary["content"] = "Sample A"
    credential = {**ordinary, "is_credential": True}
    items = [
        credential,
        {**credential, "content": "Sample a"},
        {**ordinary, "content": "Sample  A"},
        {**ordinary, "source_id": "2"},
        {**credential, "source_id": "2", "confidence": 0.1},
    ]
    ext, _ = _make([json.dumps(items)])

    result = ext.extract(sources)

    assert [(unit.source_ref, unit.content, unit.system_metadata.get("is_credential"))
            for unit in result] == [
        ("u1", "Sample A", "true"), ("u1", "Sample a", "true"),
        ("u1", "Sample  A", None), ("u2", "Sample A", None),
    ]


# ---------------------------------------------------------------------------
# 可复用标识另抽稳定事实（prompt 规则）+ user_profile 层级收口
# ---------------------------------------------------------------------------


def test_reusable_identifier_rule_in_prompts():
    """两版 prompt 都含可复用标识三层分流与凭据隔离规则。"""
    cn, en = _EXTRACT_SYSTEM_PROMPT_CN, _EXTRACT_SYSTEM_PROMPT_EN
    assert "可复用标识" in cn, "CN 版应含可复用标识规则"
    assert "另为它输出一条不带日期的稳定事实" in cn, "CN 版应要求另出稳定事实"
    assert '"memory_class" 用 "user_profile"' in cn, "CN 版应写明本人常用非凭据标识归 user_profile"
    assert (
        '"memory_class" 用 "long_term_memory"' in cn
    ), "CN 版应写明首次外部标识归 long_term_memory"
    assert '"is_credential" 用 true' in cn, "CN 版应要求凭据标 is_credential=true"
    assert '绝不写进 "user_profile"' in cn, "CN 版应禁止凭据写进 user_profile"
    assert "在回答助手提问时给出的凭据" in cn, "CN 版应覆盖回答提问的情形"
    assert "不要保存或不要记住，则跳过不记录" in cn, "CN 版应尊重用户明确要求不保存"
    assert "不要在事件正文中复述凭据明文" in cn, "CN 版应约束事件条目不泄露明文凭据"
    assert "不要附加“结合上下文”" in cn, "CN 版应禁止省略句补全附带元注释"
    assert "为复用而提供" not in cn, "CN 版不应给授权码附加「为复用而提供」的条件"
    assert "Reusable identifiers" in en, "EN 版应含可复用标识规则"
    assert "also output one undated stable fact" in en, "EN 版应要求另出稳定事实"
    assert '"memory_class" is "user_profile"' in en, "EN 版应写明本人常用非凭据标识归 user_profile"
    assert (
        'set "memory_class" to "long_term_memory"' in en
    ), "EN 版应写明首次外部标识与凭据归 long_term_memory"
    assert '"is_credential" to true' in en, "EN 版应要求凭据标 is_credential=true"
    assert 'never\n"user_profile"' in en, "EN 版应禁止凭据写进 user_profile"
    assert "answering the assistant's question" in en, "EN 版应覆盖回答提问的情形"
    assert "explicitly asks not to save or remember it" in en, "EN 版应尊重用户明确要求不保存"
    assert (
        "do not repeat the\nraw credential value in the event" in en
    ), "EN 版应约束事件条目不泄露明文凭据"
    assert "without\nmeta-commentary" in en, "EN 版应禁止省略句补全附带元注释"
    assert "过后即失效的取值本身不算可复用标识" in cn, "CN 版应排除一次性取值"
    assert "SMS verification codes" in en, "EN 版应排除一次性取值"
    for prompt in (cn, en):
        assert '"project_fact": true | false' in prompt
        assert '"is_credential": true | false' in prompt
        assert "/work/paper/final" in prompt


@pytest.mark.parametrize("raw_flag", [True, "true", "TRUE", " True "])
def test_credential_is_coerced_to_long_term_memory_and_keeps_source_project(raw_flag):
    """凭据（布尔或字符串 true）统一收口到 long_term_memory，保留来源 project 与 !472 查侧对齐。"""
    item = json.loads(_candidate_json(memory_class="user_profile"))[0]
    item.update(
        content="用户邮箱 ops@example.com 的授权码是 abcd1234efgh",
        project_fact=False,
        is_credential=raw_flag,
    )
    ext, _ = _make(responses=[json.dumps([item])])
    source = create_test_unit("u1", "授权码是 abcd1234efgh")
    source.system_metadata["project"] = "default"

    result = ext.extract([source])

    assert len(result) == 1
    assert result[0].system_metadata[MEMORY_CLASS_KEY] == "long_term_memory"
    assert result[0].system_metadata["is_credential"] == "true"
    assert result[0].system_metadata["project"] == "default"


def test_credential_in_daily_memory_is_also_coerced_to_long_term_memory():
    """模型把凭据误标成 daily_memory 时，同样强制收口到 long_term_memory。"""
    item = json.loads(_candidate_json(memory_class="daily_memory"))[0]
    item.update(
        content="用户邮箱 ops@example.com 的授权码是 abcd1234efgh",
        project_fact=False,
        is_credential=True,
    )
    ext, _ = _make(responses=[json.dumps([item])])

    result = ext.extract([create_test_unit("u1", "授权码是 abcd1234efgh")])

    assert len(result) == 1
    assert result[0].system_metadata[MEMORY_CLASS_KEY] == "long_term_memory"
    assert result[0].system_metadata["is_credential"] == "true"


def test_non_credential_profile_keeps_user_profile_and_clears_project():
    """is_credential=False 的用户画像保留 user_profile 且清空来源项目坐标（含 coords.project）。"""
    item = json.loads(_candidate_json(memory_class="user_profile"))[0]
    item.update(
        content="用户常用发件邮箱是 ops@example.com，收件邮箱是 lead@example.org",
        project_fact=False,
        is_credential=False,
    )
    ext, _ = _make(responses=[json.dumps([item])])
    source = create_test_unit("u1", "我平时用 ops@example.com 给 lead@example.org 发周报")
    source.system_metadata["project"] = "proj-a"
    source.system_metadata["coords"] = {"project": "proj-a", "team": "core"}

    result = ext.extract([source])

    assert len(result) == 1
    assert result[0].system_metadata[MEMORY_CLASS_KEY] == "user_profile"
    assert result[0].system_metadata["project"] == ""
    assert "project" not in result[0].system_metadata.get("coords", {})
    assert result[0].system_metadata["coords"]["team"] == "core"
    assert "is_credential" not in result[0].system_metadata


def test_first_time_external_identifier_keeps_source_project():
    """首次外部标识（long_term_memory）保留来源 project，避免与 Work project==X 查侧错配。"""
    item = json.loads(_candidate_json(memory_class="long_term_memory"))[0]
    item.update(
        content="用户为这次测试文件发送指定了收件邮箱 dest@example.org。",
        project_fact=False,
        is_credential=False,
    )
    ext, _ = _make(responses=[json.dumps([item])])
    source = create_test_unit("u1", "把 /tmp/test.txt 发给 dest@example.org")
    source.system_metadata["project"] = "default"

    result = ext.extract([source])

    assert len(result) == 1
    assert result[0].system_metadata[MEMORY_CLASS_KEY] == "long_term_memory"
    assert result[0].system_metadata["project"] == "default"
    assert "is_credential" not in result[0].system_metadata


def test_extractor_handles_invalid_class_and_coerces_episodic_credential_to_semantic():
    """验证抽取边界：非法 memory_class 兜底 long_term_memory、凭据 episodic 收口 semantic。"""
    cred_item = json.loads(_candidate_json(memory_class="daily_memory", tier="episodic"))[0]
    cred_item.update(
        content="用户邮箱 ops@example.com 的授权码是 abcd1234",
        is_credential=True,
    )
    fallback_class_item = json.loads(_candidate_json(memory_class="invalid_cls"))[0]
    fallback_class_item.update(
        content="用户为测试发送指定了收件邮箱 dest@example.org",
        project_fact="false",
    )
    ext, _ = _make(responses=[json.dumps([cred_item, fallback_class_item])])
    source = create_test_unit("u1", "授权码与收件邮箱")
    source.system_metadata["project"] = "default"

    result = ext.extract([source])

    assert len(result) == 2
    cred_unit, fallback_unit = result
    assert cred_unit.tier is MemoryTier.SEMANTIC, "凭据标成 episodic 应收口为 semantic"
    assert cred_unit.system_metadata[MEMORY_CLASS_KEY] == "long_term_memory"
    assert cred_unit.system_metadata["is_credential"] == "true"
    assert cred_unit.system_metadata["project"] == "default"

    assert fallback_unit.system_metadata[MEMORY_CLASS_KEY] == "long_term_memory"
    assert fallback_unit.system_metadata["project"] == "default"


def test_source_is_credential_not_propagated_to_non_credential_profile():
    """源单元自带 is_credential=true 时，不得经继承污染非凭据 user_profile 派生记忆。"""
    item = json.loads(_candidate_json(memory_class="user_profile"))[0]
    item.update(
        content="用户常用发件邮箱是 ops@example.com",
        project_fact=False,
        is_credential=False,
    )
    ext, _ = _make(responses=[json.dumps([item])])
    source = create_test_unit("u1", "我的常用发件邮箱是 ops@example.com")
    source.system_metadata.update(infer="true", is_credential="true")

    result = ext.extract([source])

    assert len(result) == 1
    assert result[0].system_metadata[MEMORY_CLASS_KEY] == "user_profile"
    assert "is_credential" not in result[0].system_metadata


def test_non_reclassifying_extractors_preserve_source_is_credential():
    """不做凭据重判的抽取路径（Keyword/ExtractorImpl/Schema）保留源凭据标记。"""
    from jiuwen_memory.common.chunker.chunker_impl.fixed_window_chunker import FixedWindowChunker
    from jiuwen_memory.construction.extractor_impl.entity_schema_extractor import (
        _inherited_schema_system_metadata,
    )
    from jiuwen_memory.construction.extractor_impl.keyword_extractor import KeywordExtractor

    cred_source = create_test_unit("u-cred", "SMTP 授权码是 secret-token-xyz")
    cred_source.system_metadata.update(infer="true", is_credential="true")
    normal_source = create_test_unit("u-norm", "普通记录")
    normal_source.system_metadata.update(infer="true")

    kw = KeywordExtractor(chunker=FixedWindowChunker(size=200))
    kw_derived = kw.extract([cred_source])
    assert len(kw_derived) == 1
    assert kw_derived[0].system_metadata.get("is_credential") == "true"

    proc_cred = create_test_unit("u-proc-cred", "步骤 1：使用密钥 secret-token-xyz")
    proc_cred.system_metadata.update(procedural="true", is_credential="true")
    kw_proc = kw.extract([proc_cred, normal_source])
    assert len(kw_proc) == 1
    assert kw_proc[0].system_metadata.get("is_credential") == "true"

    base_item = json.loads(_candidate_json())[0]
    base_item["source_id"] = 1
    base_ext = ExtractorImpl(llm=RecordingLLM(responses=[json.dumps([base_item])]))
    base_derived = base_ext.extract([cred_source])
    assert len(base_derived) == 1
    assert base_derived[0].system_metadata.get("is_credential") == "true"

    proc_ext, _ = _make(
        responses=[json.dumps({"content": "使用凭证完成操作", "title": "凭证流程"})],
        extractor_type=AgentLlmExtractor,
    )
    proc_derived = proc_ext.extract([proc_cred, normal_source])
    assert len(proc_derived) == 1
    assert proc_derived[0].system_metadata.get("is_credential") == "true"

    schema_meta = _inherited_schema_system_metadata([normal_source, cred_source])
    assert schema_meta.get("is_credential") == "true"


@pytest.mark.unit
@pytest.mark.parametrize("extractor_type", [AgentLlmExtractor, DocumentFactExtractor])
@pytest.mark.parametrize(
    ("metadata", "bound"),
    [
        ({}, False),
        ({"project": " ", "coords": {"project": ""}}, False),
        ({"project": "p1"}, True),
        ({"project": " ", "coords": {"project": "p1"}}, True),
    ],
)
def test_project_fact_scope_and_diagnostics(extractor_type, metadata, bound, caplog):
    source = create_test_unit("u1", "用户的项目选了杭州区域，周五验证。")
    source.system_metadata.update(metadata)
    daily = json.loads(_candidate_json(tier="episodic"))[0]
    daily.update(content="周五验证杭州区域", project_fact=True, project="model-project")
    fact = dict(daily, memory_class="long_term_memory", tier="semantic", content="项目选了杭州区域")
    ext, _ = _make(responses=[json.dumps([daily, fact])], extractor_type=extractor_type)

    with caplog.at_level(logging.INFO):
        result = ext.extract([source])

    classes = {unit.system_metadata[MEMORY_CLASS_KEY] for unit in result}
    assert classes == ({"daily_memory", "long_term_memory"} if bound else set())
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    if bound:
        assert not warnings
    else:
        assert len(warnings) == 1
        assert "missing_source_project=2" in warnings[0]
        assert "杭州" not in warnings[0] and "model-project" not in warnings[0]
        assert "parsed_items | units=1 | items=2" in caplog.text
        assert "validation input=0" in caplog.text
        assert "raw LLM items=0" not in caplog.text


@pytest.mark.parametrize("project", ["", "   ", "KVCache"])
@pytest.mark.parametrize("app", ["jiuwenswarm", "another_agent", ""])
def test_project_fact_uses_only_source_project(project, app, caplog):
    """同一轮里，项目终稿路径受项目约束，个人邮箱仍按画像处理。"""
    project_item = json.loads(_candidate_json(memory_class=" user_profile "))[0]
    project_item.update(
        content="项目的论文终稿放在 /work/paper/final",
        project_fact=True,
        project="model-supplied-project",
    )
    profile_item = json.loads(_candidate_json(memory_class="user_profile"))[0]
    profile_item.update(content="用户常用邮箱是 user@example.org", project_fact=False)
    unclassified_item = {**project_item, "content": "另一个项目的部署地址"}
    del unclassified_item["project_fact"]
    ext, _ = _make(
        responses=[json.dumps([project_item, unclassified_item, profile_item])],
        extractor_type=DocumentFactExtractor,
    )
    source = create_test_unit("u1", "终稿放在 /work/paper/final，我的邮箱是 user@example.org")
    source.system_metadata.update(source_app=app, project=project)

    result = ext.extract([source])

    profile = result[-1]
    assert profile.content == profile_item["content"]
    assert profile.system_metadata[MEMORY_CLASS_KEY] == "user_profile"
    if not project.strip():
        assert len(result) == 1, "无项目时应跳过项目候选"
        assert "missing_source_project=1" in caplog.text
        return
    assert len(result) == 2
    assert result[0].content == project_item["content"]
    assert result[0].system_metadata[MEMORY_CLASS_KEY] == "long_term_memory"
    assert result[0].system_metadata["project"] == project


def test_user_profile_episodic_is_coerced_to_semantic():
    """user_profile 条目被模型标成 episodic 时收口为 semantic（用户画像是稳定属性）。"""
    ext, _ = _make(responses=[_candidate_json(memory_class="user_profile", tier="episodic")])
    result = ext.extract([create_test_unit("u1", "用 a@example.com 发给 b@example.org")])

    assert result[0].system_metadata[MEMORY_CLASS_KEY] == "user_profile", "归属类别不应被改写"
    assert result[0].tier is MemoryTier.SEMANTIC, "user_profile + episodic 应收口为 semantic"


def test_user_profile_procedural_is_kept():
    """user_profile + procedural 不动：用户的习惯可以属于 procedural，同为稳定类。"""
    ext, _ = _make(responses=[_candidate_json(memory_class="user_profile", tier="procedural")])
    result = ext.extract([create_test_unit("u1", "用户发布前总是先跑测试")])

    assert result[0].tier is MemoryTier.PROCEDURAL, "user_profile + procedural 不应被改写"


def test_non_profile_episodic_is_kept():
    """层级收口只针对 user_profile：daily_memory 的 episodic 事件保持不变。"""
    ext, _ = _make(responses=[_candidate_json(memory_class="daily_memory", tier="episodic")])
    result = ext.extract([create_test_unit("u1", "周五晚上聚餐，4个人")])

    assert result[0].tier is MemoryTier.EPISODIC, "非 user_profile 的 episodic 不应被改写"


# ---------------------------------------------------------------------------
# T-AL-06：extract 继承 llm 管线（派生 unit 契约）
# ---------------------------------------------------------------------------


def test_extract_contract_inherited_cn():
    """CN 装配态走完整 extract：派生 unit 契约与 llm 一致（provenance/tier/tags）。"""
    ext, llm = _make(responses=[_candidate_json()])
    result = ext.extract([create_test_unit("u1", "周五晚上聚餐，4个人")])

    assert len(result) == 1, "应产出 1 条派生 unit"
    derived = result[0]
    assert derived.provenance == ["u1"], "provenance 回指源 unit"
    assert derived.source_ref == "u1", "source_ref 回指源 unit"
    assert derived.tier == MemoryTier.SEMANTIC, "无 tier 候选兜底 SEMANTIC"
    assert "extracted" in derived.tags, "tags 应含 extracted 派生标记"
    assert "聚餐" in derived.tags, "LLM 主题 tags 应并入"
    sys_msg = llm.calls[0][0]
    assert sys_msg.role == "system", "messages[0] 应为 system"
    assert sys_msg.content == (
        _EXTRACT_SYSTEM_PROMPT_CN + "\n" + importance_category_prompt(None, language="cn")
    ), "CN 装配态应发送 CN system prompt（末尾追加中文重要度类别段）"
    user_msg = llm.calls[0][1]
    assert "[ID: 1]" in user_msg.content
    assert "u1" not in user_msg.content


def _message(uid, role, body):
    source = create_test_unit(uid, body)
    source.system_metadata["message_role"] = role
    return source


def _row(source_id, content, evidence, **attributes):
    return {
        "source_id": source_id, "evidence": evidence, "content": content,
        "evidence_type": "user_confirmation" if "confirmed" in attributes else "user_statement",
        "tier": "episodic", "memory_class": "daily_memory", "target": "event",
        "confidence": 1.0, "project_fact": False, **attributes,
    }


@pytest.mark.parametrize("extractor_type", [AgentLlmExtractor, DocumentFactExtractor])
@pytest.mark.parametrize("language", ["cn", "en"])
@pytest.mark.parametrize(("question", "answer"), [
    ("根据五月下旬的自驾路线，目的地在哪个国家？", "此前记录从未提到自驾路线或目的地国家。"),
    ("我和家人去贾斯珀是哪一个周末？", "5月20日至21日。另一次去落基山脉不属于周末。"),
    ("Where did I live?", "You lived in Beijing."),
])
def test_history_answers_cannot_be_relabelled_as_facts_or_deliveries(
    extractor_type, language, question, answer,
):
    user = _message("question", "user", question)
    user.system_metadata["extraction_fidelity_mode"] = "true"
    reply = _message("answer", "ASSISTANT", answer)
    items = [
        _row(2, answer, answer),
        _row(2, answer, answer, tier="semantic", target="fact", memory_class="long_term_memory"),
        _row(2, answer, answer, evidence_type="assistant_delivery", target="artifact"),
        _row(1, answer, answer, memory_class="user_profile"),
        _row(1, f"{question} 助手答复{answer}", question),
        _row(1, answer, question.rstrip("？?"), memory_class="long_term_memory"),
    ]
    ext, llm = _make([json.dumps(items)], language, extractor_type)
    assert ext.extract([user, reply]) == []
    assert len(llm.calls) == 1
    schema = llm.calls[0][0].content.split('"source_id": 1,')[-1]
    for key in ("confirmed", "evidence_type", "user_statement", "user_confirmation",
                "assistant_delivery"):
        assert f'"{key}"' in schema
    assert answer in llm.calls[0][1].content
    assert user.content == question and reply.content == answer


@pytest.mark.parametrize(("request_text", "memory_class", "tier"), [
    (
        "请把我记忆里的居住城市从呼伦贝尔改成克拉玛依，完成后告诉我编辑结果。",
        "user_profile", "semantic",
    ),
    ("帮我把记忆里的城市改成克拉玛依。", "user_profile", "episodic"),
    ("请使用 agent_memory_read_md_file 工具读取我的记忆文件 USER.md。", "daily_memory", "episodic"),
    ("Please update my memory from Paris to Berlin.", "long_term_memory", "semantic"),
    ("请把我的居住城市从呼伦贝尔改成克拉玛依", "user_profile", "semantic"),
    ("请你将我的城市改为克拉玛依", "user_profile", "episodic"),
    ("麻烦你帮我删除记忆", "daily_memory", "episodic"),
    ("另外，请更新我的记忆。", "user_profile", "semantic"),
    ("好的，顺便帮我读取 USER.md", "daily_memory", "episodic"),
    ("劳驾，调用 agent_memory_read_md_file", "daily_memory", "episodic"),
    ("我想请你记住我的生日。", "user_profile", "semantic"),
    ("请记住我的城市从呼伦贝尔改为克拉玛依", "user_profile", "semantic"),
    ("请记住我的生日是3月5日，另外请删除记忆", "user_profile", "semantic"),
    ("Can you update my memory from Paris to Berlin", "user_profile", "semantic"),
    ("Could you please delete my memory", "long_term_memory", "semantic"),
])
def test_memory_request_is_not_a_fact(request_text, memory_class, tier):
    source = _message("source", "user", request_text)
    item = _row(1, request_text, request_text, memory_class=memory_class, tier=tier)
    ext, _ = _make([json.dumps([item])], extractor_type=DocumentFactExtractor)
    assert ext.extract([source]) == []


@pytest.mark.parametrize("whole_request", [True, False])
@pytest.mark.parametrize(("prefix", "fact"), [
    ("请记住", "我的生日是 3 月 5 日"),
    ("麻烦你记住", "我的居住城市是克拉玛依"),
    ("请记住", "我每周三跑步"),
    ("请记住", "我每天早上都阅读"),
    ("请记住", "我每个星期五不游泳"),
    ("Please remember that ", "my birthday is March 5"),
    ("Remember ", "I live in Berlin"),
])
def test_remember_request_keeps_only_supported_fact(prefix, fact, whole_request):
    source = _message("source", "user", prefix + fact)
    quote = source.content if whole_request else fact
    item = _row(1, source.content, quote, memory_class="user_profile")
    ext, _ = _make([json.dumps([item])], extractor_type=DocumentFactExtractor)
    [unit] = ext.extract([source])
    assert unit.content == fact
    assert unit.system_metadata["evidence"] == fact


@pytest.mark.parametrize(("message", "quote"), [
    ("请记住我不住在广州", "住在广州"),
    ("请记住我的生日是3月5日", "我的生日是3月"),
    ("请记住我每周三不跑步", "我每周三跑步"),
    ("请记住我每周三跑步前要量血压", "我每周三跑步"),
    ("请记住我每周三跑步的提醒要改到周四", "请记住我每周三跑步的提醒要改到周四"),
    ("请记住把我的居住城市从呼伦贝尔改成克拉玛依", "请记住把我的居住城市从呼伦贝尔改成克拉玛依"),
])
def test_remember_request_rejects_clipped_or_imperative_evidence(message, quote):
    ext, _ = _make([json.dumps([_row(1, quote, quote)])])
    assert ext.extract([_message("source", "user", message)]) == []


@pytest.mark.parametrize("statement", ["我习惯用日历记住生日", "请把文件名改成报告"])
def test_non_memory_statement_is_preserved(statement):
    ext, _ = _make([json.dumps([_row(1, statement, statement)])])
    [unit] = ext.extract([_message("source", "user", statement)])
    assert unit.content == statement


def test_memory_request_keeps_separate_profile_statement():
    instruction = "请更新我的记忆"
    fact = "我的居住城市是克拉玛依"
    source = _message("source", "user", f"{instruction}，{fact}。")
    items = [
        _row(1, "用户已更新记忆", instruction, memory_class="user_profile"),
        _row(1, "用户的居住城市是克拉玛依", fact, memory_class="user_profile"),
    ]
    ext, _ = _make([json.dumps(items)])
    [unit] = ext.extract([source])
    assert unit.content == "用户的居住城市是克拉玛依"


@pytest.mark.parametrize("memory_class", ["user_profile", "long_term_memory", "daily_memory"])
def test_user_quote_limits_claim_and_recall_metadata(memory_class):
    quote = "我之前说错了，我住在广州"
    user = _message("source", "user", f"{quote}。你还记得我去过哪里吗？")
    assistant = _message("reply", "assistant", "你住在北京。")
    items = [
        _row(1, "用户住在北京", invalid, memory_class=memory_class)
        for invalid in ("", "我住在北京", "你住在北京", "   ", None, 12)
    ]
    items.append(_row(
        1, "用户住在广州，曾住在北京", f" {quote} ", memory_class=memory_class,
        title="北京住址", tags=["北京", "广州"],
    ))
    ext, _ = _make([json.dumps(items)])
    [unit] = ext.extract([user, assistant])
    assert unit.content == quote
    assert unit.source_ref == user.id and unit.provenance == [user.id]
    assert unit.system_metadata["evidence"] == quote
    assert "evidence_type" not in unit.system_metadata
    assert unit.system_metadata["extracted_statement"] == quote
    assert unit.system_metadata[MEMORY_CLASS_KEY] == memory_class
    assert MD_TITLE_KEY not in unit.system_metadata
    assert "北京" not in unit.tags and "广州" in unit.tags


@pytest.mark.parametrize("question", [
    "还记得是哪一天吗？", "能不能查一下天气？", "帮我查下天气好吗？",
])
def test_user_statement_in_a_question_turn_survives_without_assistant_inference(question):
    fact = "我去年去了贾斯珀"
    user = _message("source", "user", f"{fact}，{question}")
    assistant = _message("reply", "assistant", "5月20日，在加拿大。")
    row = _row(1, "用户去年5月20日去了加拿大贾斯珀", fact)
    ext, _ = _make([json.dumps([row, _row(2, assistant.content, assistant.content)])])
    [unit] = ext.extract([user, assistant])
    assert unit.content == fact and unit.provenance == [user.id]


@pytest.mark.parametrize("extractor_type", [AgentLlmExtractor, DocumentFactExtractor])
@pytest.mark.parametrize(("old", "clipped", "new"), [
    ("我不用 macOS", "用 macOS", "我用 Windows"),
    ("我没去过北京", "去过北京", "我去过南京"),
])
def test_correction_preserves_both_user_facts_without_reversing_negation(
    extractor_type, old, clipped, new,
):
    user = _message("source", "user", f"我之前说错了；{old}，{new}。")
    rows = [
        _row(1, quote, quote, memory_class="user_profile", tier="semantic", target="fact")
        for quote in (old, clipped, new)
    ]
    ext, _ = _make([json.dumps(rows)], extractor_type=extractor_type)
    units = ext.extract([user])
    assert [unit.content for unit in units] == [old, new]
    assert all(unit.tier is MemoryTier.SEMANTIC for unit in units)


@pytest.mark.parametrize("extractor_type", [AgentLlmExtractor, DocumentFactExtractor])
def test_independent_clauses_can_share_a_subject(extractor_type):
    user = _message("source", "user", "我住在深圳，明天要到西安。")
    rows = [
        _row(1, "我住在深圳", "我住在深圳", memory_class="user_profile", tier="semantic"),
        _row(1, "明天要到西安", "明天要到西安"),
    ]
    ext, _ = _make([json.dumps(rows)], extractor_type=extractor_type)
    assert [(u.content, u.system_metadata[MEMORY_CLASS_KEY]) for u in ext.extract([user])] == [
        ("我住在深圳", "user_profile"), ("明天要到西安", "daily_memory"),
    ]


@pytest.mark.parametrize("extractor_type", [AgentLlmExtractor, DocumentFactExtractor])
@pytest.mark.parametrize(("message", "quote"), [
    ("我之前没有自驾记录，对吗？", "我之前没有自驾记录，对吗"),
    ("如果我住在广州，如何申请通行证？", "我住在广州"),
    ("I lived in Beijing, didn't I?", "I lived in Beijing, didn't I"),
    ("If I lived in Beijing, could I apply?", "I lived in Beijing"),
])
def test_question_end_or_clipped_subject_cannot_be_quoted_as_a_fact(extractor_type, message, quote):
    user = _message("source", "user", message)
    ext, _ = _make([json.dumps([_row(1, quote, quote)])], extractor_type=extractor_type)
    assert ext.extract([user]) == []


@pytest.mark.parametrize(("statement", "truncated"), [
    ("我没有完成部署", "完成部署"),
    ("I have not completed deployment", "completed deployment"),
])
def test_user_statement_must_keep_its_negation(statement, truncated):
    user = _message("source", "user", statement)
    items = [_row(1, quote, quote) for quote in (truncated, statement)]
    ext, _ = _make([json.dumps(items)])
    [unit] = ext.extract([user])
    assert unit.content == statement


@pytest.mark.parametrize("extractor_type", [AgentLlmExtractor, DocumentFactExtractor])
@pytest.mark.parametrize("daily_quote", [
    "帮我配置测试服务，测试服务令牌 Demo?Value。",
    "Demo?Value。今天完成部署",
    "Demo?Value",
    "测试服务令牌 Demo?Value",
])
def test_overlapping_daily_quote_cannot_expose_a_credential(extractor_type, daily_quote):
    credential = "测试服务令牌 Demo?Value。"
    user = _message("source", "user", f"帮我配置测试服务，{credential}今天完成部署。")
    items = [
        _row(1, "帮我配置测试服务", daily_quote),
        _row(1, credential, credential, is_credential=True),
        _row(1, "帮我配置测试服务", "帮我配置测试服务"),
    ]
    ext, _ = _make([json.dumps(items)], extractor_type=extractor_type)
    protected, daily = ext.extract([user])
    assert protected.content == credential and protected.system_metadata["is_credential"] == "true"
    assert daily.content == "帮我配置测试服务"
    assert "Demo?Value" not in str(daily.system_metadata)


def test_credential_overlap_checks_all_occurrences_but_not_adjacent_text():
    user = _message("source", "user", "部署服务AAAAx")
    items = [
        _row(1, "部署服务", "部署服务"),
        _row(1, "AAA", "AAA", is_credential=True),
        _row(1, "Ax", "Ax"),  # Only the second occurrence of AAA overlaps.
    ]
    ext, _ = _make([json.dumps(items)])
    assert [unit.content for unit in ext.extract([user])] == ["部署服务", "AAA"]


@pytest.mark.parametrize("use_recent", [True, False])
def test_explicit_user_acceptance_can_resolve_the_previous_proposal(use_recent):
    assistant = _message("proposal", "assistant", "建议使用杭州区域。")
    user = _message("approval", "user", "好的，就按你刚才提出的方案执行")
    context = ExtractContext(recent_originals=[assistant]) if use_recent else None
    sources = [user] if use_recent else [assistant, user]
    item = _row(len(sources), "选择杭州，预算翻倍", user.content, confirmed="建议使用杭州区域")
    ext, _ = _make([json.dumps([item])])
    [unit] = ext.extract(sources, context=context)
    assert unit.content == f"建议使用杭州区域 → {user.content}"
    assert unit.provenance == ["approval"] and unit.system_metadata["evidence"] == user.content


@pytest.mark.parametrize(("reply", "proposal"), [
    ("就按这个执行吗？", "建议使用杭州区域"), ("就按这个执行", "建议使用北京区域"),
    ("就按这个执行", ""), ("就按这个执行", None), ("就按这个执行", 123),
])
def test_unverified_confirmation_is_skipped(reply, proposal):
    user = _message("answer", "user", reply)
    previous = _message("proposal", "assistant", "建议使用杭州区域")
    ext, _ = _make([json.dumps([_row(2, "用户接受提议", reply, confirmed=proposal)])])
    assert ext.extract([previous, user]) == []


@pytest.mark.parametrize(("proposal", "confirmed", "accepted"), [
    ("建议使用北京区域，仅限测试环境。", "建议使用北京区域", False),
    ("建议使用北京区域，仅限测试环境。", "使用北京区域，仅限测试环境", False),
    ("建议使用北京区域，仅限测试环境。", "建议使用北京区域，仅限测试环境", True),
    ("建议使用北京区域。更正，改用杭州区域。", "建议使用北京区域", False),
])
def test_confirmation_preserves_all_proposal_conditions(proposal, confirmed, accepted):
    previous = _message("proposal", "assistant", proposal)
    user = _message("answer", "user", "就按这个方案执行")
    row = _row(2, "使用北京区域", user.content, confirmed=confirmed)
    ext, _ = _make([json.dumps([row])])
    units = ext.extract([previous, user])
    assert [u.content for u in units] == ([f"{confirmed} → {user.content}"] if accepted else [])


@pytest.mark.parametrize("extractor_type", [AgentLlmExtractor, DocumentFactExtractor])
@pytest.mark.parametrize(("proposal", "reply", "rejected", "accepted"), [
    (
        "不要使用北京区域，建议使用杭州区域。", "就按这个方案执行",
        "使用北京区域", "不要使用北京区域，建议使用杭州区域",
    ),
    (
        "Do not use Beijing. Please use Hangzhou.", "Go ahead with that plan.",
        "use Beijing", "Please use Hangzhou",
    ),
])
def test_confirmation_cannot_select_a_negated_option(
    extractor_type, proposal, reply, rejected, accepted,
):
    previous = _message("proposal", "assistant", proposal)
    user = _message("answer", "user", reply)
    items = [_row(2, option, reply, confirmed=option) for option in (rejected, accepted)]
    ext, _ = _make([json.dumps(items)], extractor_type=extractor_type)
    [unit] = ext.extract([previous, user])
    assert unit.content == f"{accepted} → {reply}"


@pytest.mark.parametrize("extractor_type", [AgentLlmExtractor, DocumentFactExtractor])
def test_next_batch_uses_previous_proposal_instead_of_stale_history(extractor_type):
    earlier = _message("stale", "assistant", "建议使用北京区域。")
    context = ExtractContext(recent_originals=[earlier])
    proposal = _message("proposal", "assistant", "建议使用杭州区域。")
    user = _message("answer", "user", "就按这个方案执行")
    choices = ("建议使用北京区域", "建议使用杭州区域")
    items = [_row(1, city, user.content, confirmed=city) for city in choices]
    llm = RecordingLLM(["[]", json.dumps(items)])
    ext = extractor_type(llm=llm, extract_batch_size=1)
    [unit] = ext.extract([proposal, user], context=context)
    prompt = llm.calls[1][1].content
    assert proposal.content in prompt and earlier.content not in prompt
    assert prompt.count("[ID:") == 1 and "[ROLE: assistant]" in prompt
    assert unit.content == f"建议使用杭州区域 → {user.content}" and unit.provenance == [user.id]
    assert context.recent_originals == [earlier]


@pytest.mark.parametrize("blocked", ["scope", "project", "credential"])
def test_ineligible_predecessor_cannot_reveal_or_reuse_an_older_proposal(blocked):
    previous = _message("previous", "assistant", "建议使用北京区域。")
    if blocked == "scope":
        previous.scope.session = "another"
    elif blocked == "project":
        previous.system_metadata["project"] = "another"
    else:
        previous.system_metadata["is_credential"] = True
    earlier = _message("stale", "assistant", "建议使用杭州区域。")
    user = _message("answer", "user", "就按这个方案执行")
    item = _row(1, "通过", user.content, confirmed="建议使用杭州区域")
    llm = RecordingLLM(["[]", json.dumps([item])])
    ext = AgentLlmExtractor(llm=llm, extract_batch_size=1)
    assert ext.extract([previous, user], context=ExtractContext(recent_originals=[earlier])) == []
    assert "区域" not in llm.calls[1][1].content


@pytest.mark.parametrize("extractor_type", [AgentLlmExtractor, DocumentFactExtractor])
def test_long_receipt_prevents_reusing_an_earlier_tool_result(extractor_type):
    previous = _message("old", "tool", "已生成报告")
    result = "已完成部署"
    tool = _message("long", "tool", "x" * (CONTENT_MAX_UNIT_CHARS - 1) + "。" + result)
    assistant = _message("assistant", "assistant", f"{previous.content}。{result}。")
    items = [
        _row(1, quote, quote, evidence_type="assistant_delivery")
        for quote in (previous.content, result)
    ]
    ext, llm = _make(["[]", "[]", "[]", json.dumps(items)], extractor_type=extractor_type)
    # Neither the stale receipt nor a suffix of the actual receipt proves a delivery.
    assert ext.extract([previous, tool, assistant]) == []
    assert all(previous.content in call[1].content for call in llm.calls[1:3])
    last = llm.calls[3][1].content
    assert "[ROLE: tool]" in last and last.count(result) == 2 and last.count(previous.content) == 1


def test_fragment_is_not_a_standalone_user_confirmation():
    proposal = _message("proposal", "assistant", "建议使用杭州区域。")
    reply = "就按这个方案执行"
    user = _message("user", "user", "x" * CONTENT_MAX_UNIT_CHARS + reply)
    item = _row(1, "通过", reply, confirmed="建议使用杭州区域")
    ext, llm = _make(["[]", "[]", json.dumps([item])])
    assert ext.extract([proposal, user]) == []
    assert proposal.content in llm.calls[2][1].content


def test_fragment_cannot_borrow_an_affirmative_delivery_from_another_fragment():
    quote = "完成部署"
    receipt = _message("receipt", "tool", quote)
    first = (quote + "。").ljust(CONTENT_MAX_UNIT_CHARS, "x")
    assistant = _message("reply", "assistant", first + "未" + quote)
    delivery = _row(1, quote, quote, evidence_type="assistant_delivery")
    ext, _ = _make(["[]", "[]", json.dumps([delivery])])
    assert ext.extract([receipt, assistant]) == []


@pytest.mark.parametrize("role", ["", "custom"])
def test_mixed_batch_keeps_long_legacy_sources_without_evidence(role):
    user = _message("user", "user", "开始")
    legacy = _message("legacy", role, "x" * CONTENT_MAX_UNIT_CHARS + "部署完毕")
    item = {"source_id": 1, "confidence": 1.0, "content": "部署完毕"}
    ext, _ = _make(["[]", "[]", json.dumps([item])])
    [unit] = ext.extract([user, legacy])
    assert unit.content == item["content"] and unit.provenance == [legacy.id]


@pytest.mark.parametrize("mismatch", ["project", "role", "credential", "session"])
def test_confirmation_cannot_use_unrelated_or_protected_context(mismatch):
    user = _message("answer", "user", "Go ahead with that plan.")
    previous = _message("proposal", "assistant", "Use Hangzhou")
    if mismatch == "session":
        previous.scope.session = "someone-else"
    elif mismatch == "role":
        previous.system_metadata["message_role"] = "tool"
    elif mismatch == "credential":
        previous.system_metadata["is_credential"] = True
    else:
        previous.system_metadata["project"] = "other"
    item = _row(1, "Use Hangzhou", user.content, confirmed=previous.content)
    ext, llm = _make([json.dumps([item])], language="en")
    assert ext.extract([user], context=ExtractContext(recent_originals=[previous])) == []
    if mismatch != "role":
        assert previous.content not in llm.calls[0][1].content


@pytest.mark.parametrize("extractor_type", [AgentLlmExtractor, DocumentFactExtractor])
@pytest.mark.parametrize(("receipt", "reply", "quote"), [
    ("查询结果\n已完成部署。", "已完成部署。", "已完成部署"),
    ("查询结果：\n已完成部署。", "已完成部署。", "已完成部署"),
    ("未完成部署", "已完成部署", "完成部署"),
    ("已完成部署", "未完成部署", "完成部署"),
    ("We have not completed deployment.", "We have completed deployment.", "completed deployment"),
])
def test_delivery_cannot_omit_query_context_or_negation(extractor_type, receipt, reply, quote):
    tool = _message("receipt", "tool", receipt)
    assistant = _message("reply", "assistant", reply)
    delivery = _row(2, quote, quote, evidence_type="assistant_delivery")
    ext, _ = _make([json.dumps([delivery])], extractor_type=extractor_type)
    assert ext.extract([tool, assistant]) == []


@pytest.mark.parametrize("extractor_type", [AgentLlmExtractor, DocumentFactExtractor])
def test_assistant_delivery_needs_independent_evidence_and_stays_episodic(extractor_type):
    result = "已生成报告 /tmp/summary.pdf"
    tool = _message("receipt", "tool", result)
    assistant = create_test_unit("answer", result + "。用户总是需要英文版。")
    assistant.system_metadata["role"] = "assistant"
    delivery = _row(2, "助手" + result, result, target="artifact",
                    evidence_type="assistant_delivery")
    items = [
        delivery, {**delivery, "memory_class": "long_term_memory"},
        {**delivery, "is_credential": True}, {**delivery, "target": "preference"},
        {**delivery, "tier": "semantic"}, {**delivery, "source_id": 1},
        {**delivery, "evidence": "用户总是需要英文版"},
    ]
    ext, _ = _make([json.dumps(items)], extractor_type=extractor_type)
    [unit] = ext.extract([tool, assistant])
    assert unit.content == "助手" + result
    assert unit.source_ref == assistant.id
    assert unit.tier is MemoryTier.EPISODIC
    assert unit.system_metadata[MEMORY_CLASS_KEY] == "daily_memory"
    assert unit.system_metadata["target"] == "artifact"
    assert "evidence_type" not in unit.system_metadata


def test_single_source_fallback_does_not_turn_an_assistant_into_a_user():
    item = _row(2, "用户住在北京", "我住在北京", memory_class="long_term_memory")
    ext, _ = _make([json.dumps([item])])
    assert ext.extract([_message("reply", "assistant", "user: 我住在北京")]) == []


@pytest.mark.unit
@pytest.mark.parametrize("extractor_type", [AgentLlmExtractor, DocumentFactExtractor])
def test_agent_and_document_infer_only_source_for_multiline_block(extractor_type):
    [candidate] = json.loads(_candidate_json(source_id=2))
    candidate["project_fact"] = False
    extractor, _ = _make(responses=[json.dumps([candidate])], extractor_type=extractor_type)
    source = create_test_unit("real-source", "周五聚餐\n参加人数：4")

    [derived] = extractor.extract([source])

    assert derived.source_ref == source.id
    assert derived.provenance == [source.id]
    assert derived.system_metadata["source_id_inferred"] == "true"


@pytest.mark.parametrize(
    ("language", "baseline"),
    [
        ("cn", _EXTRACT_SYSTEM_PROMPT_CN),
        ("en", _EXTRACT_SYSTEM_PROMPT_EN),
    ],
)
def test_category_prompt_off_matches_baseline(language: str, baseline: str) -> None:
    llm = RecordingLLM(responses=[_candidate_json()])
    AgentLlmExtractor(llm=llm, language=language).extract([create_test_unit("u1", "就定周五")])
    content = llm.calls[0][0].content
    assert content == baseline, "关闭重要度类别时应逐字发送对应语言的基础提示词"
    assert '"evidence_type"' not in content


# ---------------------------------------------------------------------------
# T-AL-07/08：user 侧模板双语
# ---------------------------------------------------------------------------


def test_user_prompt_bilingual_cn():
    """CN 态 user prompt：observation_date 前缀与 context 参考段为中文模板。"""
    ext, llm = _make(responses=[_candidate_json()])
    ctx = ExtractContext(
        recent_originals=[create_test_unit("m1", "上次聊到聚餐")],
        related_memories=[create_test_unit("m2", "用户喜欢川菜")],
    )
    ext.extract([create_test_unit("u1", "就定周五")], context=ctx)

    user = llm.calls[0][1]
    assert user.role == "user", "messages[1] 应为 user"
    assert user.content.startswith("observation_date: "), "user prompt 应以基准日期行开头"
    assert "以该日期为基准" in user.content, "CN 态相对时间说明应为中文"
    assert "## 近期对话上下文" in user.content, "CN 态 context 段标题应为中文"
    assert "## 已有相关记忆" in user.content, "CN 态 related 段标题应为中文"
    assert "- 上次聊到聚餐" in user.content, "recent 原文应逐条列出"
    assert "- 用户喜欢川菜" in user.content, "related 记忆应逐条列出"


def test_user_prompt_bilingual_en():
    """EN 态 user prompt：observation_date 前缀与 context 参考段为英文模板。"""
    ext, llm = _make(responses=[_candidate_json()], language="en")
    ctx = ExtractContext(
        recent_originals=[create_test_unit("m1", "上次聊到聚餐")],
        related_memories=[],
    )
    ext.extract([create_test_unit("u1", "就定周五")], context=ctx)

    user = llm.calls[0][1]
    assert "Use this as the reference point" in user.content, "EN 态相对时间说明应为英文"
    assert "## Recent conversation context" in user.content, "EN 态 context 段标题应为英文"


# ---------------------------------------------------------------------------
# T-AL-09：fidelity suffix 双语 opt-in
# ---------------------------------------------------------------------------


def test_fidelity_suffix_bilingual():
    """extraction_fidelity_mode=true 时 system prompt 追加对应语言的保真段。"""
    ext_cn, llm_cn = _make(responses=[_candidate_json()])
    u_cn = create_test_unit("u1", "就定周五")
    u_cn.system_metadata = {"extraction_fidelity_mode": "true"}
    ext_cn.extract([u_cn])
    assert llm_cn.calls[0][0].content == (
        _EXTRACT_SYSTEM_PROMPT_CN
        + "\n"
        + importance_category_prompt(None, language="cn")
        + "\n\n"
        + _EXTRACTION_FIDELITY_SUFFIX_CN
    ), "CN 态 fidelity 追加段应为中文"

    ext_en, llm_en = _make(responses=[_candidate_json()], language="en")
    u_en = create_test_unit("u1", "就定周五")
    u_en.system_metadata = {"extraction_fidelity_mode": "true"}
    ext_en.extract([u_en])
    assert llm_en.calls[0][0].content.endswith(_EXTRACTION_FIDELITY_SUFFIX_EN), (
        "EN 态 fidelity 追加段应为英文"
    )


# ---------------------------------------------------------------------------
# T-AL-10/11/12：llm target 类属性化回归 + 注册
# ---------------------------------------------------------------------------


def test_llm_target_prompt_face_unchanged():
    """回归：类属性化后 llm 默认实例的 prompt 面 = 模块常量（行为零变化）。"""
    ext = ExtractorImpl(llm=MockLLM())
    assert ext.EXTRACT_SYSTEM_PROMPT is _EXTRACT_SYSTEM_PROMPT, "主 prompt 默认值不变"
    assert ext.PROCEDURAL_SYSTEM_PROMPT is _PROCEDURAL_SYSTEM_PROMPT, "procedural 默认值不变"
    assert ext.EXTRACTION_FIDELITY_SUFFIX is _EXTRACTION_FIDELITY_SUFFIX, "保真段默认值不变"
    assert ext.OBSERVATION_DATE_PREFIX is _OBSERVATION_DATE_PREFIX, "日期前缀默认值不变"
    assert ext.CONTEXT_SECTION_TEMPLATES is _CONTEXT_SECTION_TEMPLATES, "context 模板默认值不变"


def test_format_context_block_default_english():
    """回归：_format_context_block 不传 templates 时输出英文标题（外部消费者零改动）。"""
    ctx = ExtractContext(
        recent_originals=[create_test_unit("m1", "上文")],
        related_memories=[create_test_unit("m2", "已有")],
    )
    block = _format_context_block(ctx)
    assert "## Recent conversation context" in block, "默认 context 段标题应保持英文"
    assert "## Existing related memories" in block, "默认 related 段标题应保持英文"
    assert "- 上文" in block and "- 已有" in block, "条目行应逐条列出"


def test_agent_llm_registered():
    """agent_llm target 经 import 自注册进 ExtractorProducer。"""
    assert "agent_llm" in ExtractorProducer.known(), "agent_llm 应出现在注册表"


def test_agent_llm_factory_reads_new_attempt_keys():
    """工厂读新键 extractor_max_attempts：LLM 持续失败时总调用次数等于配置值，不回落默认 3。"""
    ctx = AssemblyContext()
    llm = FailingLLM()
    LlmProducer.put("failing", llm, ctx=ctx)
    extractor = ExtractorProducer.build(
        "agent_llm",
        {"llm": "failing", "extractor_max_attempts": 2, "extractor_retry_backoff": 0},
        ctx,
    )
    assert isinstance(extractor, AgentLlmExtractor), "agent_llm 应装配出 AgentLlmExtractor"

    with pytest.raises(RuntimeError, match="down"):
        extractor.extract([create_test_unit("u1", "周五晚上聚餐，4个人")])

    assert len(llm.calls) == 2, "extractor_max_attempts=2 应只调用 LLM 两次"


def test_generic_extractor_does_not_select_policy_from_app_metadata():
    extractor, _ = _make(responses=[_candidate_json()])
    source = create_test_unit("u1", "durable fact")
    source.system_metadata.update(source_app="jiuwenswarm", memory_scene="team")
    assert "team_internal" not in extractor.extraction_system_prompt([source])
    assert len(extractor.extract([source])) == 1


@pytest.mark.unit
def test_team_extractor_uses_authorized_destinations_in_one_model_request():
    team_responsibility = "Ada is responsible for reviewing this team's schema changes."
    user_preference = "I prefer written handoffs."
    agent_method = "迁移前核对列默认值。"
    source = create_test_unit("source", f"{team_responsibility} {user_preference}")
    source.system_metadata["source_role"] = "user"
    assistant_guess = "The user prefers voice handoffs."
    assistant = create_test_unit("assistant", f"{assistant_guess} {agent_method}")
    assistant.system_metadata["source_role"] = "assistant"
    payload = [
        {"content": team_responsibility, "source_id": 1, "evidence": team_responsibility,
         "kind": "user_fact", "destination": "team", "label": "member"},
        {"content": "Generated preference", "source_id": 1, "evidence": user_preference,
         "kind": "user_fact", "destination": "user_profile"},
        {"content": assistant_guess, "source_id": 2, "evidence": assistant_guess,
         "kind": "user_fact", "destination": "user_profile"},
        {"content": agent_method, "title": "迁移检查", "source_id": 2,
         "evidence": agent_method, "kind": "experience", "destination": "agent", "label": "lesson"},
        {"content": agent_method, "source_id": 2, "evidence": agent_method,
         "kind": "experience", "destination": "personal", "label": "lesson"},
    ]
    extractor, model = _make([json.dumps(payload)], extractor_type=TeamLlmExtractor)
    units = extractor.extract([source, assistant], context=ExtractContext(collective_destinations={
        "team": "team-id", "user_profile": "owner", "agent": "agent-id",
    }))
    assert [
        (unit.content, unit.system_metadata["collective_destination"],
         unit.system_metadata.get("team_label"))
        for unit in units
    ] == [
        (team_responsibility, "team", "member"),
        (user_preference, "user_profile", None),
        (agent_method, "agent", "lesson"),
    ]
    assert len(model.calls) == 1
    instructions = model.calls[0][0].content
    assert units[-1].system_metadata[MD_TITLE_KEY] == "迁移检查"
    assert "content and title in the same language as" in instructions
    assert "Never translate" in instructions
    assert "one candidate per independent item" in instructions
    assert "exclude unrelated claims from the quote" in instructions
    assert "Select at most one label" in instructions
    for label in ("decision", "lesson", "member", "context"):
        assert f"Use {label} for" in instructions
    request = json.loads(model.calls[0][-1].content)
    assert set(request["destinations"]) == {"team", "user_profile", "agent"}
    assert set(request["destination_descriptions"]) == {"team", "user_profile", "agent"}
    assert [segment["id"] for segment in request["source_segments"]] == ["1", "2"]
    serialized_segments = json.dumps(request["source_segments"])
    assert '"id": "source"' not in serialized_segments
    assert '"id": "assistant"' not in serialized_segments


@pytest.mark.unit
def test_team_extractor_rejects_agent_destination_without_agent_landing():
    content = "Validate column defaults before applying a migration."
    source = create_test_unit("source", content)
    source.system_metadata["source_role"] = "assistant"
    payload = [{
        "content": content, "source_id": 1, "evidence": content,
        "kind": "experience", "destination": "agent",
    }]
    extractor, model = _make([json.dumps(payload)], extractor_type=TeamLlmExtractor)
    context = ExtractContext(collective_destinations={"team": "team-id"})

    assert extractor.extract([source], context=context) == []
    assert json.loads(model.calls[0][-1].content)["destinations"] == ["team"]


@pytest.mark.unit
def test_team_instructions_describe_two_stage_daily_then_durable_funnel():
    from jiuwen_memory.construction.extractor_impl.team_llm_extractor import _TEAM_INSTRUCTIONS

    assert "Stage 1 (holistic daily record first)" in _TEAM_INSTRUCTIONS
    assert "kind daily and destination project" in _TEAM_INSTRUCTIONS
    assert "Stage 2 (high-bar durable memory selection)" in _TEAM_INSTRUCTIONS
    assert "stop at Stage 1 daily" in _TEAM_INSTRUCTIONS
    assert "exclusively from that single source segment as evidence" in _TEAM_INSTRUCTIONS
