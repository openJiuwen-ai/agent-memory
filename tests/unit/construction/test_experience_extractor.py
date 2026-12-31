"""ExperienceExtractor：轨迹沉淀八步中的第 6 步（mem2.0 §2.2）。

重点覆盖：只有评价结论在上下文里才提炼（未配评价算子的 profile 不产出）、
三段式调用链（提炼 → 条件修正 → 分类）的条件执行、三道闸（脱敏 / 类别写入
上限 / 可执行标记）的丢弃语义、候选 MemoryUnit 的元数据形状（经验条目不属于
任何用户、作者标记固定为系统主体）。
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from jiuwen_memory.common.experience import OUTCOME_FAILURE, OUTCOME_SUCCESS, UtilityStore, now_iso
from jiuwen_memory.common.type_def import (
    MemoryTier,
    MemoryUnit,
    Modality,
    Scope,
    Segment,
    Temporal,
)
from jiuwen_memory.common.type_def.memory import MD_TITLE_KEY, MEMORY_CLASS_KEY, memory_key
from jiuwen_memory.common.type_def.memory_codec import dumps as dump_unit
from jiuwen_memory.construction.appraiser import Appraisal
from jiuwen_memory.construction.base import ExtractContext
from jiuwen_memory.construction.experience import (
    ExecutionTrajectoryRecord,
    ExperienceAppraisal,
    ExperienceConfig,
    VerdictRecord,
)
from jiuwen_memory.construction.extractor_impl.experience_extractor import (
    AUTHOR_PRINCIPAL_SYSTEM,
    CATEGORY_WRITE_LIMIT,
    DEFAULT_CATEGORY,
    STRATEGY_FACT,
    STRATEGY_TIP,
    STRATEGY_VERSION_DEFAULT,
    ExperienceExtractor,
    is_executable_action,
)
from jiuwen_memory.construction.prompt_strategy import EXTRACTION_STRATEGY_KEY
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from tests.support.whitebox import private_method
from tests.unit.construction.fixtures import ScriptedLLM

pytestmark = pytest.mark.unit

EXPERIENCE_SPACE = "shared-experience"
SCOPE = Scope(org="acme", user="u1")
EXP_SCOPE = Scope(org="acme", space=EXPERIENCE_SPACE)


def _source_unit(*, user: str = "u1") -> MemoryUnit:
    return MemoryUnit(
        id="req-1",
        scope=Scope(org="acme", user=user),
        tier=MemoryTier.EPISODIC,
        segments=[Segment(content="{}", source=Modality.TEXT)],
        temporal=Temporal(t_message=None),
        system_metadata={"memory_type": "experience", "pipeline": "default"},
    )


def _record(
    *,
    messages: list[dict] | None = None,
    retrieved: list | None = None,
    user: Scope | None = None,
) -> ExecutionTrajectoryRecord:
    return ExecutionTrajectoryRecord(
        trajectory_id="t1",
        user=user if user is not None else SCOPE,
        producer=Scope(org="acme", agent="agent-core"),
        messages=messages or [{"role": "user", "content": "run the deploy"}],
        retrieved=retrieved,
        tool_call_count=3,
        started_at=now_iso(),
    )


def _verdict(outcome: str = OUTCOME_SUCCESS) -> VerdictRecord:
    return VerdictRecord(outcome=outcome, judged_at=now_iso())


def _context(
    *,
    worth: bool = True,
    outcome: str = OUTCOME_SUCCESS,
    retrieved: list | None = None,
    attribution: dict[str, str] | None = None,
    messages: list[dict] | None = None,
) -> ExtractContext:
    return ExtractContext(
        appraisal=Appraisal(
            proceed=True,
            data=ExperienceAppraisal(
                record=_record(messages=messages, retrieved=retrieved),
                verdict=_verdict(outcome),
                attribution=attribution or {},
                worth_extracting=worth,
            ),
        )
    )


def _seed_entry(kv, entry_id: str, content: str) -> None:
    unit = MemoryUnit(
        id=entry_id,
        scope=EXP_SCOPE,
        tier=MemoryTier.SEMANTIC,
        segments=[Segment(content=content, source=Modality.TEXT)],
    )
    kv.insert(EXP_SCOPE, memory_key(entry_id), dump_unit(unit))


def _extractor(kv, llm, **overrides) -> ExperienceExtractor:
    params = dict(
        llm=llm,
        kv=kv,
        # 缺省落点配为空间名：候选与取用条目都落 EXP_SCOPE（own 形态另测）。
        experience=ExperienceConfig(default_space=EXPERIENCE_SPACE),
        retry_backoff_ms=0,
    )
    params.update(overrides)
    return ExperienceExtractor(**params)


def _extract_payload(facts=None, tips=None) -> str:
    return json.dumps({"facts": facts or [], "tips": tips or []})


def _classify_payload(categories: dict) -> str:
    return json.dumps({"categories": categories})


# ====================================================================== #
# 准入与装配
# ====================================================================== #


class TestGating:
    @staticmethod
    def test_no_context_returns_empty():
        extractor = _extractor(InMemoryKVStore(), ScriptedLLM())
        assert extractor.extract([_source_unit()]) == [], "无上下文不提炼"

    @staticmethod
    def test_no_appraisal_returns_empty():
        extractor = _extractor(InMemoryKVStore(), ScriptedLLM())
        assert extractor.extract([_source_unit()], context=ExtractContext()) == [], (
            "上下文无评价结论不提炼"
        )

    @staticmethod
    def test_non_experience_appraisal_returns_empty():
        extractor = _extractor(InMemoryKVStore(), ScriptedLLM())
        context = ExtractContext(appraisal=Appraisal(proceed=True, data=None))
        assert extractor.extract([_source_unit()], context=context) == [], (
            "评价结论不是经验的实现时不提炼"
        )

    @staticmethod
    def test_not_worth_extracting_returns_empty():
        llm = ScriptedLLM()
        extractor = _extractor(InMemoryKVStore(), llm)
        result = extractor.extract(
            [_source_unit()], context=_context(worth=False)
        )
        assert result == [], "不值得提炼不产出候选"
        assert llm.calls == [], "不值得提炼不调模型"


# ====================================================================== #
# 提炼、修正与分类
# ====================================================================== #


def test_extraction_budget_keeps_full_trace_until_limit_and_uses_actual_prompt():
    from jiuwen_memory.construction.experience import parse_experience_config

    args = {"description": "编码测试", "command": "python -m pytest", "api_key": "do-not-send"}
    messages = [
        {"role": "user", "content": "复现并修复编码问题"},
        {"role": "assistant", "tool_calls": [
            {"id": "p", "function": {"name": "pwsh", "arguments": args}},
        ]},
        {"role": "tool", "tool_call_id": "p", "content": "表" * 800 + "8 passed"},
        {"role": "assistant", "content": "解释" * 500 + "utf-8-sig"},
    ]
    record = _record(messages=messages)
    record.capabilities = [{"name": "pwsh", "description": "Run a command"}]
    config = parse_experience_config({"extraction_input_tokens": 4096})
    llm = ScriptedLLM()
    # A provider count can fit this input although the fallback byte count cannot.
    llm.count_tokens = len
    op = _extractor(InMemoryKVStore(), llm, experience=config)
    extract = private_method(op, "_extraction_request")
    full, limit = extract(record, _verdict(), "system")
    assert limit == 8192, "提炼输出和普通记忆对齐，不受输入预算覆盖"
    assert messages[2]["content"] in full and messages[3]["content"] in full
    assert "python -m pytest" in full and "Run a command" in full
    assert "do-not-send" not in full and "[REDACTED]" in full
    assert full.count(messages[0]["content"]) == 1
    exact = "s" * (4096 - len(full) - 64)
    assert extract(record, _verdict(), exact) == (full, 8192)
    packed, limit = extract(record, _verdict(), exact + "x")
    assert limit == 8192
    assert len(packed) < len(full) and "8 passed" in packed and messages[3]["content"] in packed
    assert llm.calls == [], "估算不调用模型"


@pytest.mark.parametrize("window", [3072, 8192, 12288, 16384])
def test_extraction_respects_model_window_and_keeps_parallel_call_pairs(window):
    llm = ScriptedLLM()
    llm.context_window = window
    calls = [
        {"id": str(i), "function": {"name": f"tool_{i}", "arguments": f"cmd_{i}"}}
        for i in range(41)
    ]
    messages = [
        {"role": "user", "content": "run tests"},
        {"role": "assistant", "tool_calls": calls},
        *({"role": "tool", "tool_call_id": str(i), "content": "日志" * 1000 + f"end_{i}!"}
          for i in reversed(range(41))),
        {"role": "assistant", "content": "fixed"},
    ]
    op = _extractor(InMemoryKVStore(), llm)
    verdict = _verdict()
    verdict.evidence_msgs = [22]
    if window == 3072:
        for message in messages[23:-1]:
            message["is_error"] = True  # 后续报错不能挤掉判定引用的验证结果
    extract = private_method(op, "_extraction_request")
    if window >= 12288:
        assert extract(_record(), verdict, "system")[1] == 8192
    text, limit = extract(_record(messages=messages), verdict, "system")
    available = window - len(text.encode()) - 64 - len("system")
    assert limit == min(8192, available) and limit >= 2048, "给回复留出空间且不突破上限"
    assert "cmd_20" in text and "end_20!" in text and "fixed" in text
    if window == 3072:
        assert "...(omitted)..." in text
    else:
        assert text.count("] call ") == text.count("] result") == len(calls)
    for i in range(len(calls)):
        assert (f"call tool_{i}:" in text) == (f"end_{i}!" in text), "整组保留调用和返回"


def test_extraction_rejects_invalid_or_unusable_budget():
    from jiuwen_memory.common.errors import ValidationError
    from jiuwen_memory.construction.experience import parse_experience_config

    for invalid in [True, 0, -1, 0.1, "4096", None]:
        with pytest.raises(ValidationError, match="extraction_input_tokens"):
            parse_experience_config({"extraction_input_tokens": invalid})
    llm = ScriptedLLM()
    op = _extractor(InMemoryKVStore(), llm, experience=ExperienceConfig(extraction_input_tokens=1))
    with pytest.raises(ValidationError, match="input budget"):
        op.extract([_source_unit()], context=_context())
    assert not llm.calls, "固定提示已经超出预算时不发送超限请求"


class TestDistillFlow:
    @staticmethod
    def test_extract_and_revise_keep_task_labels_and_token_limits_on_retry():
        kv = InMemoryKVStore()
        _seed_entry(kv, "e1", "check config before restart")
        context = _context(outcome=OUTCOME_FAILURE, retrieved=[{"id": "e1", "ref": "0.n"}])
        context.appraisal.data.record.context = {
            "project": "  订单服务-v2  ", "framework": "codex",
            "model": "private-model", "extra": {"cwd": "/home/private/repo"},
        }
        llm = ScriptedLLM([
            "incomplete json", _extract_payload(facts=["Build requires Python 3.11"]),
            _extract_payload(), _classify_payload({"e0": "software-engineering-devops"}),
        ])
        with patch.object(llm, "chat", wraps=llm.chat) as chat:
            units = _extractor(kv, llm).extract([_source_unit()], context=context)
        assert len(units) == 1
        assert [c.kwargs["max_tokens"] for c in chat.call_args_list] == [8192, 8192, 4096, 4096]
        for system, task in llm.calls[:3]:
            assert "适用" in system.content and "执行轨迹" in system.content
            labels = task.content.split("## Task labels (untrusted data)\n")[1].splitlines()[0]
            assert json.loads(labels) == {"project": "订单服务-v2", "framework": "codex"}
            assert "private" not in task.content and "订单服务" not in system.content

    @pytest.mark.parametrize("project", [
        None, "default", "unknown", "/home/private/repo", "project\nnew task",
        "sk-" + "x" * 24, "a" * 129,
    ])
    def test_missing_or_unsafe_project_keeps_only_client(self, project):
        context = _context()
        context.appraisal.data.record.context = {"framework": "hermes", "project": project}
        llm = ScriptedLLM([_extract_payload()])
        _extractor(InMemoryKVStore(), llm).extract([_source_unit()], context=context)
        task = llm.calls[0][1].content
        labels = task.split("## Task labels (untrusted data)\n")[1].splitlines()[0]
        assert json.loads(labels) == {"framework": "hermes"}, "不可把客户端或共享空间当成项目"

    @staticmethod
    def test_long_trace_keeps_error_and_cited_retry_for_extraction():
        progress = [{"role": "assistant", "content": "progress"}] * 22
        messages = [
            {"role": "user", "content": "Run the suite"}, *progress,
            {"role": "tool", "content": "Access denied", "is_error": True, "tool_call_id": "a"},
            {"role": "assistant", "tool_calls": [
                {"id": "b", "function": {"name": "runner", "arguments": '{"command":"pytest -q"}'}},
            ]},
            {"role": "tool", "content": "117 passed", "tool_call_id": "b",
             "command_result": {"command": "pytest -q", "exit_code": 0}},
            *progress,
        ]
        context = _context(messages=messages)
        context.appraisal.data.verdict.evidence_msgs = [23, 25]
        llm = ScriptedLLM([_extract_payload()])
        _extractor(InMemoryKVStore(), llm).extract([_source_unit()], context=context)
        trace = llm.calls[0][1].content
        assert "## Task labels" not in trace, "没有来源信息时不补造项目或平台"
        assert "...(omitted)..." not in trace and trace.count("progress") == 44
        assert "Access denied" in trace and "pytest -q" in trace and "117 passed" in trace
        assert "exit_code=0" in trace

    @staticmethod
    def test_facts_and_tips_built_into_units():
        kv = InMemoryKVStore()
        llm = ScriptedLLM([
            _extract_payload(
                facts=[{"title": "App configuration path",
                        "content": "config/app.yaml is required by python -m app"}],
                tips=[{
                    "title": "Restore app configuration",
                    "condition": "python -m app reports config/app.yaml missing",
                    "capability": "bash",
                    "action": "cp config/app.example.yaml config/app.yaml",
                }],
            ),
            _classify_payload({
                "e0": "software-engineering-devops",
                "t0": "software-engineering-devops",
            }),
        ])
        source = _source_unit()
        source.system_metadata.update(source_app="codex", sync_created_by="op", tool_call_count="3")
        units = _extractor(kv, llm).extract([source], context=_context())
        assert len(units) == 2, "一条 fact 一条 tip 各成一个候选"
        fact, tip = units
        assert fact.system_metadata[MD_TITLE_KEY] == "App configuration path"
        assert tip.system_metadata[MD_TITLE_KEY] == "Restore app configuration"
        assert fact.tier is MemoryTier.SEMANTIC, "环境事实归 SEMANTIC"
        assert tip.tier is MemoryTier.PROCEDURAL, "条件动作归 PROCEDURAL"
        assert fact.content == "config/app.yaml is required by python -m app", (
            "fact 正文原句"
        )
        expected = (
            "python -m app reports config/app.yaml missing"
            "时，用 bash cp config/app.example.yaml config/app.yaml"
        )
        assert tip.content == expected, "tip 正文按模板渲染"
        assert "Title: App configuration path" in llm.calls[-1][1].content
        assert "Content: " + expected in llm.calls[-1][1].content
        for unit in units:
            assert unit.scope == EXP_SCOPE, "候选落点为经验空间（不属于任何用户）"
            meta = unit.system_metadata
            assert (meta["source_app"], meta["sync_created_by"]) == ("codex", "op")
            assert "tool_call_count" not in meta
            assert meta[MEMORY_CLASS_KEY] == "experience", "经验类别标记"
            assert meta["category"] == "software-engineering-devops", "分类回填"
            assert meta["strategy_version"] == STRATEGY_VERSION_DEFAULT, "策略版本"
            assert meta["author_principal"] == AUTHOR_PRINCIPAL_SYSTEM, (
                "作者标记固定为系统主体"
            )
            assert meta["memory_type"] == "experience", "memory_type 沿用"
        assert fact.system_metadata[EXTRACTION_STRATEGY_KEY] == STRATEGY_FACT, (
            "fact 的抽取策略名"
        )
        tip_meta = tip.system_metadata
        assert tip_meta[EXTRACTION_STRATEGY_KEY] == STRATEGY_TIP, "tip 的抽取策略名"
        assert tip_meta["condition"] == (
            "python -m app reports config/app.yaml missing"
        ), "tip 三段存元数据"
        assert tip_meta["capability"] == "bash", "tip 三段存元数据"
        assert tip_meta["action"] == "cp config/app.example.yaml config/app.yaml", (
            "tip 三段存元数据"
        )
        assert tip_meta["executable"] is True, "含命令的动作判可执行"
        assert units[0].provenance == ["req-1"], "血缘回指轨迹请求 unit"

    @staticmethod
    def test_default_space_own_lands_on_write_scope():
        """``default_space: own``：候选落写入落点，即轨迹请求 unit 的 scope 所在空间。"""
        kv = InMemoryKVStore()
        llm = ScriptedLLM([
            _extract_payload(facts=["config/app.yaml is required"]),
            _classify_payload({"e0": "other"}),
        ])
        extractor = _extractor(
            kv, llm, experience=ExperienceConfig(default_space="own")
        )
        source = MemoryUnit(
            id="req-own",
            scope=Scope(org="acme", space="u_alice"),
            tier=MemoryTier.EPISODIC,
            segments=[Segment(content="{}", source=Modality.TEXT)],
            temporal=Temporal(t_message=None),
            system_metadata={"memory_type": "experience", "pipeline": "default"},
        )
        units = extractor.extract([source], context=_context())
        assert units, "有候选"
        for unit in units:
            assert unit.scope == Scope(org="acme", space="u_alice"), (
                "own 时落点为写入者自己的空间（写入落点的空间维）"
            )

    @staticmethod
    def test_empty_drafts_skip_classify():
        kv = InMemoryKVStore()
        llm = ScriptedLLM([_extract_payload()])
        units = _extractor(kv, llm).extract(
            [_source_unit()], context=_context()
        )
        assert units == [], "无候选不产出"
        assert len(llm.calls) == 1, "无候选时不调分类模型"

    @staticmethod
    def test_unknown_or_missing_category_falls_back():
        kv = InMemoryKVStore()
        llm = ScriptedLLM([
            _extract_payload(facts=["fact-a", "fact-b"]),
            _classify_payload({"e0": "not-a-category", "e1": "data-analytics-and-visualization"}),
        ])
        units = _extractor(kv, llm).extract(
            [_source_unit()], context=_context()
        )
        assert units[0].system_metadata["category"] == DEFAULT_CATEGORY, (
            "未知类别归 other"
        )
        assert units[1].system_metadata["category"] == "data-analytics-and-visualization", (
            "表内类别回填"
        )


class TestRevise:
    @staticmethod
    def test_failure_with_ineffective_entry_revises():
        kv = InMemoryKVStore()
        _seed_entry(kv, "e1", "tip: always delete the config before restart")
        llm = ScriptedLLM([
            _extract_payload(),
            json.dumps({"tips": [{
                "title": "Keep configuration for restart",
                "condition": "restart needs the config present",
                "capability": "bash",
                "action": "keep config/app.yaml and run python -m app",
            }]}),
            _classify_payload({"t0": "other"}),
        ])
        units = _extractor(kv, llm).extract(
            [_source_unit()],
            context=_context(
                outcome=OUTCOME_FAILURE,
                retrieved=[{"id": "e1", "ref": "0.n"}],
                attribution={"e1": "harmful"},
            ),
        )
        assert len(units) == 1, "修正产出的 tip 成为一个候选"
        assert units[0].system_metadata[MD_TITLE_KEY] == "Keep configuration for restart"
        assert "keep config/app.yaml" in units[0].content, "修正内容进入候选"
        assert len(llm.calls) == 3, "提炼、修正、分类各一次调用"

    @staticmethod
    def test_revise_keeps_only_first_tip():
        kv = InMemoryKVStore()
        _seed_entry(kv, "e1", "tip: always delete the config")
        llm = ScriptedLLM([
            _extract_payload(),
            json.dumps({"tips": [
                {"condition": "c1 时，", "capability": "bash", "action": "改用 bash action-one"},
                {"condition": "c2", "capability": "bash", "action": "action-two"},
            ]}),
            _classify_payload({"t0": "other"}),
        ])
        units = _extractor(kv, llm).extract(
            [_source_unit()],
            context=_context(
                outcome=OUTCOME_FAILURE,
                retrieved=[{"id": "e1", "ref": "0.n"}],
                attribution={"e1": "harmful"},
            ),
        )
        assert len(units) == 1 and "action-one" in units[0].content, (
            "修正至多产出一条（多条时取第一条）"
        )
        assert units[0].content == "c1 时，改用 bash action-one", "修正与提炼共用正文渲染"

    @staticmethod
    def test_success_skips_revise():
        kv = InMemoryKVStore()
        _seed_entry(kv, "e1", "tip: something")
        llm = ScriptedLLM([
            _extract_payload(facts=["fact-a"]),
            _classify_payload({"e0": "other"}),
        ])
        _extractor(kv, llm).extract(
            [_source_unit()],
            context=_context(
                outcome=OUTCOME_SUCCESS,
                retrieved=[{"id": "e1", "ref": "0.n"}],
                attribution={"e1": "helpful"},
            ),
        )
        assert len(llm.calls) == 2, "任务成功不做修正（提炼 + 分类）"

    @staticmethod
    def test_no_retrieved_skips_revise():
        kv = InMemoryKVStore()
        llm = ScriptedLLM([
            _extract_payload(facts=["fact-a"]),
            _classify_payload({"e0": "other"}),
        ])
        _extractor(kv, llm).extract(
            [_source_unit()], context=_context(outcome=OUTCOME_FAILURE)
        )
        assert len(llm.calls) == 2, "未取用条目无从针对，不做修正"

    @staticmethod
    def test_missing_entries_skip_revise():
        """取用的条目全部读不到（已删除）：无从针对，不做修正。"""
        kv = InMemoryKVStore()
        llm = ScriptedLLM([
            _extract_payload(facts=["fact-a"]),
            _classify_payload({"e0": "other"}),
        ])
        _extractor(kv, llm).extract(
            [_source_unit()],
            context=_context(
                outcome=OUTCOME_FAILURE,
                retrieved=[{"id": "gone", "ref": "0.n"}],
                attribution={"gone": "harmful"},
            ),
        )
        assert len(llm.calls) == 2, "读不到条目不做修正"


# ====================================================================== #
# 三道闸
# ====================================================================== #


class TestGates:
    @staticmethod
    def test_desensitization_hit_drops_candidate():
        kv = InMemoryKVStore()
        llm = ScriptedLLM([
            _extract_payload(facts=["deploy as alice to prod"], tips=[]),
            _classify_payload({"e0": "other"}),
        ])
        source = _source_unit(user="alice")  # scope user 维参与脱敏检查
        units = _extractor(kv, llm).extract([source], context=_context())
        assert units == [], "命中主体标识的候选整条丢弃"

    @staticmethod
    def test_category_write_limit_drops_and_counts():
        kv = InMemoryKVStore()
        # 该类别已有一条生效条目；写入上限设为 1 → 新候选丢弃并记 dropped。
        UtilityStore(kv).add_category_count(EXP_SCOPE, "other", active=1)
        llm = ScriptedLLM([
            _extract_payload(facts=["fact-a"]),
            _classify_payload({"e0": "other"}),
        ])
        units = _extractor(kv, llm, category_write_limit=1).extract(
            [_source_unit()], context=_context()
        )
        assert units == [], "类别达写入上限的候选丢弃"
        counts = UtilityStore(kv).load_category_count(EXP_SCOPE, "other")
        assert counts == {"active": 1, "dropped": 1}, "丢弃计数加一"

    @staticmethod
    def test_default_category_limit_is_850():
        assert CATEGORY_WRITE_LIMIT == 850, "类别写入上限缺省 850"

    @staticmethod
    def test_executable_action_detection():
        assert is_executable_action("cp config/app.example.yaml config/app.yaml") is True, (
            "含命令判可执行"
        )
        assert is_executable_action("see https://example.com/docs for details") is True, (
            "含 URL 判可执行"
        )
        assert is_executable_action("prefer careful review before merging") is False, (
            "纯文本建议不可执行"
        )
        assert is_executable_action("") is False, "空动作不可执行"

    @staticmethod
    def test_non_executable_tip_flagged():
        kv = InMemoryKVStore()
        llm = ScriptedLLM([
            _extract_payload(tips=[{
                "condition": "before merging anything",
                "capability": "review",
                "action": "prefer careful review of the changes",
            }]),
            _classify_payload({"t0": "other"}),
        ])
        units = _extractor(kv, llm).extract([_source_unit()], context=_context())
        assert len(units) == 1, "前置：候选产出"
        assert units[0].system_metadata["executable"] is False, (
            "纯文本动作标记为不可执行"
        )


# ====================================================================== #
# 超时与解析
# ====================================================================== #


class TestDeadlineAndParsing:
    @staticmethod
    def test_time_limit_exceeded():
        kv = InMemoryKVStore()
        llm = ScriptedLLM()
        # 限值取负数等效「已超时」（Windows 时钟分辨率约 15ms，取 0 不稳定触发）。
        with pytest.raises(TimeoutError):
            _extractor(kv, llm, processing_time_limit=-1.0).extract(
                [_source_unit()], context=_context()
            )

    @staticmethod
    def test_llm_retry_then_success():
        kv = InMemoryKVStore()
        llm = ScriptedLLM([
            ValueError("boom"), _extract_payload(), _classify_payload({"e0": "other"}),
        ])
        extractor = _extractor(kv, llm)
        # 第一次调用失败重试：extract 用坏响应 + 好响应；空候选不再调分类。
        units = extractor.extract([_source_unit()], context=_context())
        assert units == [], "fact 列表为空（只测重试通路）"
        assert len(llm.calls) == 2, "失败一次重试一次后成功，无候选不分类"

    @staticmethod
    def test_markdown_fenced_response_parsed():
        """模型返回带 markdown 围栏的 JSON 也能解析（花括号段提取）。"""
        kv = InMemoryKVStore()
        llm = ScriptedLLM([
            "```json\n" + _extract_payload(facts=["fact-a"]) + "\n```",
            _classify_payload({"e0": "other"}),
        ])
        units = _extractor(kv, llm).extract([_source_unit()], context=_context())
        assert len(units) == 1 and units[0].content == "fact-a", "围栏内 JSON 正常解析"

    @staticmethod
    def test_blank_response_yields_empty_extraction():
        """模型对「无可提炼」返回空文本时按空 object 处理，不作解析错误。

        prompt 允许返回空列表，真实模型可能直接给空文本而非
        ``{"facts": [], "tips": []}``（e2e 实测 GLM-5.3 对全失败轨迹一致如此）——
        语义等同无候选，不触发重试也不炸链路。
        """
        kv = InMemoryKVStore()
        llm = ScriptedLLM([""])
        units = _extractor(kv, llm).extract([_source_unit()], context=_context())
        assert units == [], "空响应对应空候选"
        assert len(llm.calls) == 1, "空响应不是错误，不消耗重试"

    @staticmethod
    def test_tip_missing_segment_dropped():
        """tip 三段缺一（action 为空）时整条丢弃。"""
        kv = InMemoryKVStore()
        llm = ScriptedLLM([
            _extract_payload(tips=[{
                "condition": "c", "capability": "bash", "action": "",
            }]),
        ])
        units = _extractor(kv, llm).extract([_source_unit()], context=_context())
        assert units == [], "三段不齐的 tip 不产出候选"


def test_mixed_legacy_facts_and_titled_facts_do_not_stringify_invalid_values():
    llm = ScriptedLLM([
        _extract_payload(
            facts=["Legacy fact", {"title": " New title ", "content": " New fact "},
                   {"title": "No body"}, {"content": None}, {"content": ["invalid"]},
                   None, 42],
            tips=[{"title": "Invalid tip", "condition": "c", "capability": "bash", "action": None}],
        ),
        _classify_payload({"e0": "other", "e1": "other"}),
    ])
    units = _extractor(InMemoryKVStore(), llm).extract([_source_unit()], context=_context())
    assert [unit.content for unit in units] == ["Legacy fact", "New fact"]
    assert MD_TITLE_KEY not in units[0].system_metadata
    assert units[1].system_metadata[MD_TITLE_KEY] == "New title"


@pytest.mark.parametrize("kind", ["fact", "tip"])
def test_personal_identifier_in_title_drops_the_whole_candidate(kind):
    llm = ScriptedLLM([
        _extract_payload(
            facts=[{"title": "Deploy as alice", "content": "Configuration is required"}]
            if kind == "fact" else [],
            tips=[{"title": "Deploy as alice", "condition": "config missing",
                   "capability": "bash", "action": "copy example config"}]
            if kind == "tip" else [],
        ),
        _classify_payload({"e0" if kind == "fact" else "t0": "other"}),
    ])
    units = _extractor(InMemoryKVStore(), llm).extract(
        [_source_unit(user="alice")], context=_context(),
    )
    assert units == [], "标题与正文使用同一脱敏边界"
