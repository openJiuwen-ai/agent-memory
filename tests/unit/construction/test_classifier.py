"""Classifier 单元测试（LLMClassifier + KeywordClassifier）。

LLMClassifier 重写为纯 LLM tier+tags 抽取后，测试覆盖：
- 单条/批量 classify → LLM 返 tier+tags JSON → 写回 unit.tier/tags
- tier 限定 episodic/semantic/procedural，非法值兜底 EPISODIC
- tags 清洗（去空/去重/去纯数字/截断 ≤3）
- LLM 返回非 JSON → 降级空 tags + EPISODIC，不崩
- 空 units / 非 ACTIVE / 空 content 跳过
"""

import hashlib
import json
import logging
import threading
from unittest.mock import Mock

import pytest

from jiuwen_memory.common.errors import LLMTimeoutError
from jiuwen_memory.common.type_def import (
    LifecycleState,
    MemoryTier,
    MemoryUnit,
    Modality,
    Scope,
    Segment,
    Temporal,
)
from jiuwen_memory.construction.base import OperatorType
from jiuwen_memory.construction.classifier_impl import llm_classifier
from jiuwen_memory.construction.classifier_impl.keyword_classifier import KeywordClassifier
from jiuwen_memory.construction.classifier_impl.llm_classifier import LLMClassifier
from jiuwen_memory.construction.message_role import DialogueActions, InvalidDialogueAction
from tests.unit.construction.fixtures import MockLLM

_CLASSIFY_PROMPT_48BE7B3_SHA256 = "366045fdafc5acd1b7323e289f7b21020d5df9027ca269c1d82b0bd5f09ff222"


def _make_unit(
    unit_id: str = "u1",
    content: str = "x",
    *,
    tags_override: list[str] | None = None,
    **overrides,
) -> MemoryUnit:
    """构造测试 unit：默认 EPISODIC/ACTIVE，支持 tags_override 与
    scope/tier/lifecycle/provenance 覆盖。"""
    unit = MemoryUnit(
        id=unit_id,
        scope=overrides.get("scope") or Scope(org="test", user="alice"),
        tier=overrides.get("tier", MemoryTier.EPISODIC),
        segments=[Segment(content=content, source=Modality.TEXT)],
        lifecycle=overrides.get("lifecycle", LifecycleState.ACTIVE),
        temporal=Temporal(),
        provenance=overrides.get("provenance") or [],
    )
    if tags_override is not None:
        unit.tags = list(tags_override)
    return unit


def _make_classifier(llm_responses: list[str] | None = None) -> LLMClassifier:
    return LLMClassifier(
        llm=MockLLM(responses=llm_responses),
        max_attempts=3,
        retry_backoff_ms=1000,
    )


def _classify_response(items: list[dict]) -> str:
    """构造 LLM 返回的 JSON 数组字符串。"""
    return json.dumps(items)


@pytest.mark.parametrize(("fields", "category", "tier", "credential"), [
    ({}, "user_profile", MemoryTier.SEMANTIC, False),
    ({"memory_class": "daily_memory", "tier": "semantic"},
     "daily_memory", MemoryTier.EPISODIC, False),
    ({"memory_class": "long_term_memory", "tier": "procedural"},
     "long_term_memory", MemoryTier.PROCEDURAL, False),
    ({"project_fact": True}, "long_term_memory", MemoryTier.SEMANTIC, False),
    ({"is_credential": "True"}, "long_term_memory", MemoryTier.SEMANTIC, True),
    ({"memory_class": "daily_memory", "is_credential": True},
     "long_term_memory", MemoryTier.SEMANTIC, True),
    ({"is_credential": True, "tier": None, "memory_class": "invalid"},
     "long_term_memory", MemoryTier.SEMANTIC, True),
    ({"is_credential": None}, "long_term_memory", MemoryTier.SEMANTIC, False),
    ({"project_fact": "unknown"}, "long_term_memory", MemoryTier.SEMANTIC, False),
    ({"memory_class": "../../USER.md"}, "long_term_memory", MemoryTier.SEMANTIC, False),
    ({"tier": "invalid"}, "long_term_memory", MemoryTier.SEMANTIC, False),
])
def test_direct_document_classification_enforces_boundaries(fields, category, tier, credential):
    original = "original content"
    unit = _make_unit(content=original)
    unit.system_metadata.update(project="source", importance="0.75", author_principal="user:alice")
    response = _classify_response([{
        "source_id": 1, "tier": "episodic", "tags": ["demo"], "memory_class": "user_profile",
        "is_credential": False, "project_fact": False, "content": "rewrite", "project": "other",
        "author_principal": "user:bob", "md_filename": "path.md", **fields,
    }])
    model = MockLLM(responses=[response])
    LLMClassifier(model, classify_memory_class=True).classify([unit])
    assert unit.content == original and unit.tier is tier
    assert unit.scope == Scope(org="test", user="alice")
    assert unit.system_metadata == {
        "author_principal": "user:alice", "importance": "0.75", "memory_class": category,
        "project": "" if category == "user_profile" else "source",
        **({"is_credential": "true"} if credential else {}),
    }


@pytest.mark.parametrize("reply", ["invalid", "[]", '[{"source_id":2,"tier":"semantic"}]'])
def test_direct_malformed_reply_keeps_original_with_fallback(reply):
    unit = _make_unit()
    LLMClassifier(MockLLM(responses=[reply]), classify_memory_class=True).classify([unit])
    assert unit.content == "x"
    assert unit.system_metadata["memory_class"] == "long_term_memory"
    assert unit.tier is MemoryTier.SEMANTIC
    assert unit.system_metadata["importance"]


def test_agent_credential_flag_wins_over_conflicting_duplicate_and_discards_model_tags():
    unit = _make_unit()
    item = {
        "source_id": 1, "tier": "semantic", "tags": ["sensitive-value"],
        "memory_class": "user_profile", "is_credential": False, "project_fact": False,
    }
    reply = _classify_response([item, {**item, "is_credential": True}])
    LLMClassifier(MockLLM(responses=[reply]), classify_memory_class=True).classify([unit])
    assert unit.system_metadata["memory_class"] == "long_term_memory"
    assert unit.system_metadata["is_credential"] == "true"
    assert not unit.tags


def test_ordinary_classifier_ignores_document_fields():
    unit = _make_unit()
    response = _classify_response([{
        "source_id": 1, "tier": "episodic", "memory_class": "user_profile",
        "is_credential": True, "project_fact": False,
    }])
    _make_classifier([response]).classify([unit])
    assert unit.tier is MemoryTier.EPISODIC
    assert "is_credential" not in unit.system_metadata
    assert "memory_class" not in unit.system_metadata


# ---------------------------------------------------------------------------
# 基础
# ---------------------------------------------------------------------------


def test_operator_type_and_health():
    clf = _make_classifier()
    assert clf.operator_type() == OperatorType.CLASSIFIER
    assert clf.health() is None


def test_empty_units():
    clf = _make_classifier()
    assert clf.classify([]) == []


# ---------------------------------------------------------------------------
# 单条/批量 classify
# ---------------------------------------------------------------------------


def test_single_unit_tier_and_tags():
    """单条 → LLM 返 tier=semantic tags=[python,preference] → 写回 unit。"""
    resp = _classify_response([
        {"source_id": 1, "tier": "semantic", "tags": ["python", "preference"]},
    ])
    clf = _make_classifier([resp])
    unit = _make_unit("u1", "用户偏好用 Python 写代码")
    result = clf.classify([unit])
    assert result[0].tier == MemoryTier.SEMANTIC
    assert "python" in [t.lower() for t in result[0].tags]
    assert "preference" in [t.lower() for t in result[0].tags]


def test_batch_classify_preserves_order():
    """3 条批量 → 一次 LLM 调用返 3 条，各 tier/tags 回写正确源 unit。"""
    resp = _classify_response([
        {"source_id": 1, "tier": "semantic", "tags": ["coffee"]},
        {"source_id": 2, "tier": "episodic", "tags": ["meeting"]},
        {"source_id": 3, "tier": "procedural", "tags": ["deploy"]},
    ])
    clf = _make_classifier([resp])
    units = [
        _make_unit("u1", "Alice 喜欢咖啡"),
        _make_unit("u2", "Alice 参加了会议"),
        _make_unit("u3", "Alice 部署了服务"),
    ]
    result = clf.classify(units)
    by_id = {u.id: u for u in result}
    assert by_id["u1"].tier == MemoryTier.SEMANTIC
    assert by_id["u2"].tier == MemoryTier.EPISODIC
    assert by_id["u3"].tier == MemoryTier.PROCEDURAL


# ---------------------------------------------------------------------------
# tier 兜底
# ---------------------------------------------------------------------------


def test_unknown_tier_fallback_episodic():
    """LLM 返非法 tier（core）→ 兜底 EPISODIC。"""
    resp = _classify_response([{"source_id": 1, "tier": "core", "tags": []}])
    clf = _make_classifier([resp])
    unit = _make_unit("u1")
    clf.classify([unit])
    assert unit.tier == MemoryTier.EPISODIC


def test_missing_tier_fallback_episodic():
    """LLM 缺失 tier → 兜底 EPISODIC。"""
    resp = _classify_response([{"source_id": 1, "tags": ["x"]}])
    clf = _make_classifier([resp])
    unit = _make_unit("u1")
    clf.classify([unit])
    assert unit.tier == MemoryTier.EPISODIC


# ---------------------------------------------------------------------------
# tags 清洗
# ---------------------------------------------------------------------------


def test_tags_dedup_and_truncate():
    """tags 去重 + 截断到 ≤3。"""
    resp = _classify_response([
        {"source_id": 1, "tier": "semantic", "tags": ["python", "Python", "code", "extra"]},
    ])
    clf = _make_classifier([resp])
    unit = _make_unit("u1")
    clf.classify([unit])
    assert len(unit.tags) <= 3
    lower_tags = [t.lower() for t in unit.tags]
    assert len(lower_tags) == len(set(lower_tags))  # 无重复


def test_tags_skip_empty_and_digit():
    """tags 跳过空串/纯数字。"""
    resp = _classify_response([
        {"source_id": 1, "tier": "semantic", "tags": ["", "123", "python"]},
    ])
    clf = _make_classifier([resp])
    unit = _make_unit("u1")
    clf.classify([unit])
    assert "python" in [t.lower() for t in unit.tags]
    assert "123" not in unit.tags
    assert "" not in unit.tags


def test_tags_merge_with_existing():
    """tags 追加到已有 tags（去重）。"""
    resp = _classify_response([
        {"source_id": 1, "tier": "semantic", "tags": ["python", "preference"]},
    ])
    clf = _make_classifier([resp])
    unit = _make_unit("u1", tags_override=["existing"])
    clf.classify([unit])
    lower = [t.lower() for t in unit.tags]
    assert "existing" in lower
    assert "python" in lower


# ---------------------------------------------------------------------------
# LLM 失败降级
# ---------------------------------------------------------------------------


def test_non_json_response_fallback():
    """LLM 返非 JSON → 降级空 tags + tier 保持/兜底 EPISODIC，不崩。"""
    clf = _make_classifier(["this is not json"])
    unit = _make_unit("u1", "some content")
    clf.classify([unit])
    # 非 JSON 解析失败 → tier 兜底 EPISODIC，tags 空
    assert unit.tier == MemoryTier.EPISODIC
    assert unit.tags == []


def test_skips_non_active_and_empty_content():
    """非 ACTIVE / 空 content 的 unit 跳过（不调 LLM）。"""
    resp = _classify_response([])
    clf = _make_classifier([resp])
    u_active = _make_unit("u1", "active content")
    u_inactive = _make_unit("u2", "inactive")
    u_inactive.lifecycle = LifecycleState.FORGOTTEN
    u_empty = _make_unit("u3", "")
    result = clf.classify([u_active, u_inactive, u_empty])
    # 只 active+非空 进 LLM 批次（u_active），其余原样返回未改
    assert len(result) == 3


# ---------------------------------------------------------------------------
# KeywordClassifier（保留既有规则实现）
# ---------------------------------------------------------------------------


def test_keyword_classifier_basic():
    clf = KeywordClassifier()
    assert clf.operator_type() == OperatorType.CLASSIFIER
    assert clf.health() is None


# ---------------------------------------------------------------------------
# 超长内容护栏与重试策略（BUG2026092802777）
# ---------------------------------------------------------------------------


class _RecordingLLM(MockLLM):
    """捕获 chat 入参后委托 MockLLM 返回预定义响应。"""

    def __init__(self, responses: list[str] | None = None) -> None:
        super().__init__(responses)
        self.captured_messages: list[list] = []

    def chat(self, messages, **options):
        self.captured_messages.append(messages)
        return super().chat(messages, **options)


@pytest.mark.unit
@pytest.mark.parametrize("attempts", [1, 3])
def test_classifier_corrects_action_before_applying_any_classification(attempts):
    unit = _make_unit(content="I like hiking.")
    unit.system_metadata["role"] = "user"
    dialogue = DialogueActions({unit.id: unit})
    llm = _RecordingLLM([
        _classify_response([
            {"source_id": 1, "tier": "episodic", "tags": ["discard"]},
            {"source_id": 1, "action": "acknowledge", "text": unit.content},
        ]),
        _classify_response([{"source_id": 1, "tier": "semantic", "action": None}]),
    ])
    classifier = LLMClassifier(llm, max_attempts=attempts)
    if attempts == 1:
        with pytest.raises(InvalidDialogueAction):
            classifier.classify_dialogue([unit], dialogue)
        assert llm.call_count == 1
    else:
        classifier.classify_dialogue([unit], dialogue)
        first, second = llm.captured_messages
        hint = second[0].content.removeprefix(first[0].content)
        assert "JSON array" in hint and "tier" in hint and "confidence" not in hint
        assert "forget" in hint and "acknowledge" in hint
        assert first[1:] == second[1:] and unit.tier is MemoryTier.SEMANTIC
    assert not unit.tags and not dialogue.failures
    assert not dialogue.subjects and not dialogue.acknowledgements


@pytest.mark.unit
@pytest.mark.parametrize("action", [None, "", "none", " None "])
def test_empty_action_with_subject_rejects_classification(action):
    unit = _make_unit(content="Forget my bike.")
    unit.system_metadata["role"] = "user"
    dialogue = DialogueActions({unit.id: unit})
    llm = _RecordingLLM([_classify_response([
        {"source_id": 1, "tier": "semantic", "action": action, "text": "my bike"},
    ])])
    with pytest.raises(InvalidDialogueAction):
        LLMClassifier(llm).classify_dialogue([unit], dialogue)
    assert llm.call_count == 2 and unit.tier is MemoryTier.EPISODIC
    assert not dialogue.subjects and not dialogue.acknowledgements


class _FailingLLM(MockLLM):
    """chat 固定抛指定异常并计数（验证超时/非超时的重试分叉）。"""

    def __init__(self, exc: Exception) -> None:
        super().__init__()
        self._exc = exc

    def chat(self, messages, **options):
        self._call_count += 1
        raise self._exc


class _FlakyThenSuccessLLM(MockLLM):
    """前 N 次 chat 抛非超时异常，之后委托 MockLLM 正常返回。"""

    def __init__(self, responses: list[str], failures: int) -> None:
        super().__init__(responses)
        self._remaining_failures = failures

    def chat(self, messages, **options):
        if self._remaining_failures > 0:
            self._remaining_failures -= 1
            self._call_count += 1
            raise ValueError("transient llm error")
        return super().chat(messages, **options)


@pytest.mark.parametrize("error", [TimeoutError(), ValueError("service unavailable")])
def test_direct_classification_never_retries_failed_request(error):
    llm = _FailingLLM(error)
    unit = _make_unit()
    LLMClassifier(llm, classify_memory_class=True).classify([unit])
    assert llm.call_count == 1
    assert unit.tier is MemoryTier.SEMANTIC
    assert unit.system_metadata["memory_class"] == "long_term_memory"


def test_direct_classification_shares_one_budget_across_batches(monkeypatch):
    from types import SimpleNamespace

    model = MockLLM(responses=["[]"])
    chat = Mock(wraps=model.chat)
    monkeypatch.setattr(model, "chat", chat)
    clock = SimpleNamespace(monotonic=lambda: model.call_count * 10.0)
    monkeypatch.setattr(llm_classifier, "time", clock)
    units = [_make_unit(str(index)) for index in range(25)]
    LLMClassifier(model, classify_memory_class=True).classify(units)
    assert [call.kwargs["timeout"] for call in chat.call_args_list] == pytest.approx([15, 5])
    assert all(unit.system_metadata["memory_class"] == "long_term_memory" for unit in units)


def test_direct_classification_releases_slot_if_worker_cannot_start(monkeypatch):
    monkeypatch.setattr(llm_classifier, "_AGENT_CLASSIFY_SLOTS", threading.BoundedSemaphore(1))
    model = MockLLM(responses=["[]"])
    classifier = LLMClassifier(model, classify_memory_class=True)
    unit = _make_unit()
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError("no threads")))
        classifier.classify([unit])
    assert unit.system_metadata["memory_class"] == "long_term_memory"
    assert model.call_count == 0
    classifier.classify([_make_unit()])
    assert model.call_count == 1


def test_direct_timeout_discards_late_response_and_limits_outstanding_calls(monkeypatch):
    release = threading.Event()
    workers = []
    reply = _classify_response([{
        "source_id": 1, "tier": "semantic", "tags": ["late"], "memory_class": "user_profile",
        "is_credential": False, "project_fact": False,
    }])

    def blocked_chat(messages, **options):
        workers.append(threading.current_thread())
        release.wait(3)
        return reply

    monkeypatch.setattr(llm_classifier, "_AGENT_CLASSIFY_SECONDS", 0.2)
    monkeypatch.setattr(llm_classifier, "_AGENT_CLASSIFY_SLOTS", threading.BoundedSemaphore(1))
    model = MockLLM()
    chat = Mock(side_effect=blocked_chat)
    monkeypatch.setattr(model, "chat", chat)
    classifier = LLMClassifier(model, classify_memory_class=True)
    units = [_make_unit(str(index)) for index in range(11)]
    try:
        classifier.classify(units)
        assert len(workers) == 1 and workers[0].is_alive()
        assert all(unit.system_metadata["memory_class"] == "long_term_memory" for unit in units)
        saturated = _make_unit("saturated")
        classifier.classify([saturated])
        assert saturated.system_metadata["memory_class"] == "long_term_memory"
        chat.assert_called_once()
    finally:
        release.set()
        for worker in workers:
            if worker is not threading.current_thread():
                worker.join(timeout=3)
    assert not workers[0].is_alive()
    assert units[0].system_metadata["memory_class"] == "long_term_memory"
    assert not units[0].tags
    recovered = _make_unit("recovered")
    classifier.classify([recovered])
    assert recovered.system_metadata["memory_class"] == "user_profile"


def test_large_content_prompt_is_truncated_not_full():
    """~180KB unit → 进 LLM 的 user prompt 有界且带截断标记，首尾信息保留。"""
    big = "标题段落。\n\n" + ("中" * 100 + "\n\n") * 1800  # ≈180K chars
    resp = _classify_response([{"source_id": 1, "tier": "semantic", "tags": ["big"]}])
    llm = _RecordingLLM([resp])
    clf = LLMClassifier(llm=llm, max_attempts=3, retry_backoff_ms=0)
    unit = _make_unit("u1", big)
    clf.classify([unit])

    assert llm.captured_messages, "LLM 应被调用"
    user_text = llm.captured_messages[0][-1].content
    assert len(user_text) < 10000, f"prompt 应有界，实际 {len(user_text)} chars"
    assert "TRUNCATED" in user_text
    assert big[:50] in user_text  # 头部保留
    assert big[-50:] in user_text  # 尾部保留
    assert unit.tier == MemoryTier.SEMANTIC  # 分类照常完成


def test_prompt_uses_batch_number_instead_of_internal_id():
    internal_id = "11111111-1111-1111-1111-111111111111"
    llm = _RecordingLLM([
        _classify_response([{"source_id": 1, "tier": "semantic", "tags": ["short-ref"]}]),
    ])
    classifier = LLMClassifier(llm=llm, max_attempts=1, retry_backoff_ms=0)
    unit = _make_unit(internal_id, "用户偏好短引用")

    classifier.classify([unit])

    system_text = llm.captured_messages[0][0].content
    user_text = llm.captured_messages[0][1].content
    assert "[ID: 1]" in user_text
    assert internal_id not in system_text + user_text
    assert '"source_id": 1' in system_text


def test_classifier_rejects_invalid_batch_references(caplog):
    """布尔、零、前导零、真实 UUID 是序号协议违规；越界只走缺判跳过。

    批内序号协议是 ``[1-9]\\d*``：把校验放宽成 ``\\d+`` 时，``0``/``01`` 会落进
    「越界」分支（只有 debug 日志），本用例的违规告警计数随之失败。
    """
    true_uuid = "22222222-2222-2222-2222-222222222222"
    llm = _RecordingLLM([
        _classify_response([
            {"source_id": 1, "tier": "semantic", "tags": ["valid"]},
            {"source_id": 0, "tier": "procedural", "tags": ["zero"]},
            {"source_id": "01", "tier": "procedural", "tags": ["leading-zero"]},
            {"source_id": true_uuid, "tier": "procedural", "tags": ["uuid"]},
            {"source_id": True, "tier": "procedural", "tags": ["bool"]},
            {"source_id": 3, "tier": "procedural", "tags": ["out-of-range"]},
        ]),
    ])
    classifier = LLMClassifier(llm=llm, max_attempts=1, retry_backoff_ms=0)
    first, second = _make_unit("u1", "第一条"), _make_unit("u2", "第二条")

    component_logger = logging.getLogger("agent_memory")
    old_propagate = component_logger.propagate
    component_logger.propagate = True
    try:
        with caplog.at_level(logging.WARNING):
            classifier.classify([first, second])
    finally:
        component_logger.propagate = old_propagate

    assert first.tier == MemoryTier.SEMANTIC
    assert first.tags == ["valid"]
    assert second.tier == MemoryTier.EPISODIC
    assert second.tags == [], "非法引用不得把 tier/tags 写到任何来源上"
    invalid_warnings = [
        record
        for record in caplog.records
        if "invalid batch reference" in record.getMessage()
    ]
    assert len(invalid_warnings) == 4, "0/01/UUID/布尔违规告警；越界 3 只 debug"


@pytest.mark.unit
def test_mixed_classification_timeout_only_fails_dialogue_sources():
    user, document = _make_unit("user"), _make_unit("document")
    user.system_metadata["role"] = "user"
    document.source_ref = "doc:1"
    dialogue = DialogueActions({user.id: user})
    LLMClassifier(_FailingLLM(TimeoutError())).classify_dialogue([user, document], dialogue)
    assert set(dialogue.failures) == {user.id}
    assert isinstance(dialogue.failures[user.id], LLMTimeoutError)
    assert document.system_metadata["importance"] == "0.50"


def test_timeout_exception_is_not_retried():
    """超时类异常是确定性失败：retry_max_retries=3 也只调 1 次（批降级跳过）。"""
    llm = _FailingLLM(TimeoutError("llm timeout"))
    clf = LLMClassifier(llm=llm, max_attempts=3, retry_backoff_ms=0)
    unit = _make_unit("u1", "content")
    clf.classify([unit])
    assert llm.call_count == 1


def test_non_timeout_exception_is_retried():
    """非超时异常仍按 retry_max_retries 重试（重试耗尽 → 批降级跳过）。"""
    llm = _FailingLLM(ValueError("boom"))
    clf = LLMClassifier(llm=llm, max_attempts=3, retry_backoff_ms=0)
    unit = _make_unit("u1", "content")
    clf.classify([unit])
    assert llm.call_count == 3


def test_transient_failure_recovers_within_retries():
    """前 2 次瞬时失败、第 3 次成功 → 分类照常写回 tier/tags。"""
    resp = _classify_response([{"source_id": 1, "tier": "semantic", "tags": ["ok"]}])
    llm = _FlakyThenSuccessLLM([resp], failures=2)
    clf = LLMClassifier(llm=llm, max_attempts=3, retry_backoff_ms=0)
    unit = _make_unit("u1", "content")
    clf.classify([unit])
    assert llm.call_count == 3
    assert unit.tier == MemoryTier.SEMANTIC
    assert "ok" in [t.lower() for t in unit.tags]


def test_timeout_subclass_is_not_retried():
    """类名不在清单内的内建 TimeoutError 子类，经 isinstance 兜底同样不重试。"""
    class SdkTimeoutSubclass(TimeoutError):
        """模拟 SDK 自定义超时类型（类名不在 _TIMEOUT_EXC_NAMES 内）。"""

    llm = _FailingLLM(SdkTimeoutSubclass("sdk timeout subclass"))
    clf = LLMClassifier(llm=llm, max_attempts=3, retry_backoff_ms=0)
    unit = _make_unit("u1", "content")
    clf.classify([unit])
    assert llm.call_count == 1


def test_contract_timeout_error_is_not_retried():
    """LLMTimeoutError（适配器转换后的契约超时）是确定性失败，max_attempts=3 也只调 1 次。"""
    llm = _FailingLLM(LLMTimeoutError("contract timeout"))
    clf = LLMClassifier(llm=llm, max_attempts=3, retry_backoff_ms=0)
    unit = _make_unit("u1", "content")
    clf.classify([unit])
    assert llm.call_count == 1


# ---------------------------------------------------------------------------
# 重要度 F12 重要度：LLM 判类别 + 配置查表；只补缺不覆盖调用方显式值
# ---------------------------------------------------------------------------


_CUSTOM_MAP = {"identity": "0.95", "billing": "0.70", "default": "0.40"}


def _importance_classifier(
    items: list[dict], category_map: dict[str, str] | None = None
) -> LLMClassifier:
    return LLMClassifier(
        llm=MockLLM(responses=[_classify_response(items)]),
        max_attempts=1,
        retry_backoff_ms=0,
        importance_category_map=category_map,
        importance_category_prompt_enabled=True,
    )


def test_llm_classifier_writes_importance_by_category_from_config():
    unit = _make_unit("u1", "我叫张三")
    clf = _importance_classifier(
        [{"source_id": 1, "tier": "semantic", "importance_category": "billing"}],
        _CUSTOM_MAP,
    )
    clf.classify([unit])
    assert unit.system_metadata["importance"] == "0.70", "业务自定义类别按配置查表"


def test_llm_classifier_category_parsing_is_case_insensitive():
    unit = _make_unit("u1", "我叫张三")
    clf = _importance_classifier(
        [{"source_id": 1, "tier": "semantic", "importance_category": " Identity "}]
    )
    clf.classify([unit])
    assert unit.system_metadata["importance"] == "0.95"


def test_llm_classifier_preserves_caller_supplied_importance():
    unit = _make_unit("u1", "我叫张三")
    unit.system_metadata["importance"] = "0.33"
    clf = _importance_classifier(
        [{"source_id": 1, "tier": "semantic", "importance_category": "identity"}]
    )
    clf.classify([unit])
    assert unit.system_metadata["importance"] == "0.33", "调用方显式值不得被 LLM 类别覆盖"


def test_llm_classifier_unknown_category_falls_back_to_default():
    unit = _make_unit("u1", "x")
    clf = _importance_classifier(
        [{"source_id": 1, "tier": "episodic", "importance_category": "galaxy"}],
        _CUSTOM_MAP,
    )
    clf.classify([unit])
    assert unit.system_metadata["importance"] == "0.40", "未知类别取 category_map['default']"


def test_llm_classifier_missing_category_map_falls_back_to_default_importance():
    unit = _make_unit("u1", "x")
    clf = _importance_classifier(
        [{"source_id": 1, "tier": "episodic", "importance_category": "identity"}], {}
    )
    clf.classify([unit])
    assert unit.system_metadata["importance"] == "0.50", "配置未提供类别时兜底 DEFAULT_IMPORTANCE"


def test_llm_classifier_failed_batch_still_gets_default_importance():
    unit = _make_unit("u1", "x")
    clf = LLMClassifier(llm=MockLLM(responses=["not json"]), max_attempts=1, retry_backoff_ms=0)
    clf.classify([unit])
    assert unit.system_metadata["importance"] == "0.50", "LLM 未判出类别也要有起始重要度"


def test_llm_classifier_prompt_lists_configured_categories():
    llm = MockLLM(responses=[_classify_response([])])
    calls: list = []
    original_chat = llm.chat

    def recording_chat(messages, **kwargs):
        calls.append(messages)
        return original_chat(messages, **kwargs)

    llm.chat = recording_chat
    LLMClassifier(
        llm=llm,
        max_attempts=1,
        retry_backoff_ms=0,
        importance_category_map=_CUSTOM_MAP,
        importance_category_prompt_enabled=True,
    ).classify([_make_unit("u1", "x")])
    system_prompt = calls[0][0].content
    assert '"importance_category"' in system_prompt
    assert '"billing"' in system_prompt, "业务追加的类别须同步出现在提示词"


def test_llm_classifier_category_prompt_off_matches_baseline_and_ignores_category():
    # pylint: disable=protected-access
    clf = LLMClassifier(
        llm=MockLLM(
            responses=[
                _classify_response(
                    [{"source_id": 1, "tier": "semantic", "importance_category": "identity"}]
                )
            ]
        ),
        max_attempts=1,
        retry_backoff_ms=0,
    )
    digest = hashlib.sha256(clf._system_prompt.encode("utf-8")).hexdigest()
    assert digest == _CLASSIFY_PROMPT_48BE7B3_SHA256, "同 48be7b3"
    [unit] = clf.classify([_make_unit("u1", "x")])
    assert unit.system_metadata["importance"] == "0.50", "关时 LLM 判类被忽略"


def test_keyword_classifier_writes_importance_by_category():
    rule = _make_unit("u1", "提交前必须跑全量测试")
    pref = _make_unit("u2", "我喜欢美式咖啡")
    plain = _make_unit("u3", "今天下雨")
    KeywordClassifier().classify([rule, pref, plain])
    assert rule.system_metadata["importance"] == "0.90"
    assert pref.system_metadata["importance"] == "0.85"
    assert plain.system_metadata["importance"] == "0.50"


def test_keyword_classifier_preserves_caller_supplied_importance():
    unit = _make_unit("u1", "我喜欢美式咖啡")
    unit.system_metadata["importance"] = "0.10"
    KeywordClassifier(importance_category_map=_CUSTOM_MAP).classify([unit])
    assert unit.system_metadata["importance"] == "0.10"


@pytest.mark.parametrize(("enabled", "expected"), [(None, False), (True, True)])
def test_category_prompt_switch_reads_globals_via_assembly(enabled, expected):
    # pylint: disable=protected-access
    from jiuwen_memory.common.bootstrap import register_plugins
    from jiuwen_memory.config.context import AssemblyContext
    from jiuwen_memory.config.defaults import default_config_dict
    from jiuwen_memory.construction.bootstrap import register_constructors
    from jiuwen_memory.construction.classifier import ClassifierProducer
    from jiuwen_memory.construction.extractor import ExtractorProducer

    register_plugins()
    register_constructors()
    raw = default_config_dict()
    if enabled is not None:
        raw["globals"]["importance_category_prompt_enabled"] = enabled
    llm = {"llm": {"target": "echo"}}
    raw["classifier"] = {"default": {"target": "llm", "params": llm}}
    raw["extractor"] = {"default": {"target": "llm", "params": llm}}
    ctx = AssemblyContext.from_dict(raw)
    classifier = ClassifierProducer.build_named("default", ctx)
    extractor = ExtractorProducer.build_named("default", ctx)
    assert ('"importance_category"' in classifier._system_prompt) is expected
    assert extractor._importance_category_prompt_enabled is expected


@pytest.mark.parametrize("direct", [False, True])
def test_echo_llm_skips_json_parse_warning_and_fills_default_importance(caplog, direct):
    """EchoLLM echoes user_text. Skip JSON warnings and preserve default importance."""
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM

    clf = LLMClassifier(
        llm=EchoLLM(), max_attempts=1, retry_backoff_ms=10, classify_memory_class=direct,
    )
    unit = _make_unit("u-echo", "用户今天去了公园")
    with caplog.at_level(
        logging.WARNING, logger="jiuwen_memory.construction.classifier_impl.llm_classifier",
    ):
        result = clf.classify([unit])

    assert result[0].tier == (MemoryTier.SEMANTIC if direct else MemoryTier.EPISODIC)
    assert result[0].system_metadata.get("memory_class") == ("long_term_memory" if direct else None)
    assert result[0].tags == []
    assert "importance" in result[0].system_metadata
    assert "cannot parse LLM response as JSON" not in caplog.text


def test_monkeypatched_echo_llm_still_classifies_normally(monkeypatch):
    """Tests that monkeypatch EchoLLM.chat to return valid JSON continue working."""
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM

    resp = _classify_response([{"source_id": 1, "tier": "semantic", "tags": ["coffee"]}])
    monkeypatch.setattr(EchoLLM, "chat", lambda *_args, **_kwargs: resp)

    clf = LLMClassifier(llm=EchoLLM(), max_attempts=1, retry_backoff_ms=10)
    unit = _make_unit("u-patched", "用户喜欢手冲咖啡")
    result = clf.classify([unit])

    assert result[0].tier == MemoryTier.SEMANTIC
    assert result[0].tags == ["coffee"]

