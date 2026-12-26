# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression coverage through the role-aware extraction and assembly entry points."""

import json
from datetime import datetime

import pytest

from jiuwen_memory.common.llm.base import LlmProducer
from jiuwen_memory.common.time_utils import local_calendar_boundary
from jiuwen_memory.config import AssemblyContext
from jiuwen_memory.construction.base import ExtractContext
from jiuwen_memory.construction.extractor import ExtractorProducer
from jiuwen_memory.construction.extractor_impl import agent_llm_extractor
from jiuwen_memory.construction.extractor_impl.agent_llm_extractor import AgentLlmExtractor
from jiuwen_memory.construction.extractor_impl.document_fact_extractor import DocumentFactExtractor
from jiuwen_memory.construction.extractor_impl.llm_extractor import (
    ExtractorImpl,
    InvalidExtractionCandidateError,
)
from tests.unit.construction.fixtures import MockLLM
from tests.unit.construction.test_agent_llm_extractor import _message, _row

pytestmark = pytest.mark.unit


@pytest.fixture(params=[AgentLlmExtractor, DocumentFactExtractor])
def extractor_type(request):
    return request.param


@pytest.mark.parametrize("overrides", [
    {"confidence": 0.4}, {"project_fact": True}, {"evidence": ""}, {"evidence": "missing"},
    {"evidence_type": "unknown"}, {"evidence_type": None},
])
def test_rejected_credential_still_protects_plaintext(extractor_type, overrides):
    token = "DemoToken123"
    source = _message("user", "user", f"部署到杭州，令牌 {token}。随后清理。")
    credential = _row(1, token, token, is_credential=True)
    rows = [
        _row(1, source.content, source.content, confidence=0.9),
        _row(1, "token", "令牌 DemoToken123"),
        _row(1, "token", "DemoToken123。随后清理"),
        _row(1, "safe", "随后清理"),
        {**credential, **overrides},
    ]
    units = extractor_type(llm=MockLLM([json.dumps(rows)])).extract([source])
    expected = [] if "evidence" in overrides else ["随后清理"]
    assert [unit.content for unit in units] == expected


def test_rejected_credential_protects_earlier_fragment(extractor_type, monkeypatch):
    monkeypatch.setattr(agent_llm_extractor, "CONTENT_MAX_UNIT_CHARS", 16)
    source = _message("user", "user", "部署 DemoToken123。\n\n令牌 DemoToken123。")
    first = _row(1, "部署", "部署 DemoToken123")
    last = _row(1, "密码", "DemoToken123", is_credential=True, confidence=0.4)
    llm = MockLLM([json.dumps([first]), json.dumps([last])])
    assert extractor_type(llm=llm).extract([source]) == []
    assert llm.call_count == 2


@pytest.mark.parametrize("mode", ["current", "next", "recent"])
@pytest.mark.parametrize(("text", "reply", "proposal", "accepted"), [
    ("建议使用杭州。", "就按这个方案执行", "使用杭州", False),
    ("你去过北京。建议使用杭州。", "就按这个方案执行", "你去过北京", False),
    ("建议使用杭州。建议使用杭州。", "就按这个方案执行", "建议使用杭州", False),
    ("建议使用杭州。建议使用杭州！", "就按这个方案执行", "建议使用杭州！", False),
    ("你去过北京。建议使用杭州。", "就按这个方案执行", "建议使用杭州", True),
    ("Use Hangzhou.", "Go ahead with that plan.", "Use Hangzhou", True),
])
def test_confirmation_requires_unique_final_sentence(mode, text, reply, proposal, accepted):
    previous = _message("previous", "assistant", text)
    user = _message("user", "user", reply)
    row = _row(2 if mode == "current" else 1, proposal, reply, confirmed=proposal)
    responses = (["[]"] if mode == "next" else []) + [json.dumps([row])]
    ext = AgentLlmExtractor(llm=MockLLM(responses), extract_batch_size=1 if mode == "next" else 2)
    context = ExtractContext(recent_originals=[previous]) if mode == "recent" else None
    units = ext.extract([user] if context else [previous, user], context=context)
    assert [u.content for u in units] == ([f"{proposal} → {reply}"] if accepted else [])


@pytest.mark.parametrize("overrides", [
    {"evidence_type": "user_statement"}, {"evidence_type": "assistant_delivery"},
    {"memory_class": "user_profile"}, {"is_credential": True},
    {"evidence": "按这个方案执行"}, {"confirmed": "杭州"},
    {"memory_class": " user_profile "}, {"memory_class": "other"}, {"memory_class": None},
])
def test_confirmation_requires_complete_reply_and_compatible_type(extractor_type, overrides):
    proposal = "建议使用杭州"
    reply = "就按这个方案执行"
    sources = [_message("proposal", "assistant", proposal), _message("user", "user", reply)]
    item = _row(2, reply, reply, confirmed=proposal)
    item.update(overrides)
    assert extractor_type(llm=MockLLM([json.dumps([item])])).extract(sources) == []


@pytest.mark.parametrize("role", ["user", "assistant", "agent"])
def test_missing_or_unknown_type_does_not_default_to_a_statement_or_delivery(extractor_type, role):
    text = "已生成报告"
    sources = [_message("receipt", "tool", text), _message("source", role, text)]
    legacy = _row(2, text, text)
    del legacy["evidence_type"]
    invalid = [None, "", 42, [], {}, "unknown", "USER_STATEMENT"]
    rows = [legacy] + [{**legacy, "evidence_type": value} for value in invalid]
    llm = MockLLM([json.dumps(rows)])
    assert extractor_type(llm=llm).extract(sources) == []
    assert llm.call_count == 1


@pytest.mark.parametrize("confirmed", [None, "", "其他人的话", [], 0])
def test_only_empty_confirmation_fields_allowed_for_statement(extractor_type, confirmed):
    text = "我去过苏州"
    row = _row(1, text, text, evidence_type="user_statement", confirmed=confirmed)
    ext = extractor_type(llm=MockLLM([json.dumps([row])]))
    derived = ext.extract([_message("user", "user", text)])
    assert [unit.content for unit in derived] == ([text] if confirmed in (None, "") else [])


@pytest.mark.parametrize("role", ["user", "tool", "assistant", "agent"])
def test_evidence_type_cannot_override_source_role(extractor_type, role):
    text = "已生成报告"
    sources = [_message("receipt", "tool", text), _message("source", role, text)]
    kind = "assistant_delivery" if role in {"user", "tool"} else "user_statement"
    forged = _row(2, text, text, evidence_type=kind)
    assert extractor_type(llm=MockLLM([json.dumps([forged])])).extract(sources) == []


@pytest.mark.parametrize("overrides", [
    {"evidence_type": "user_confirmation"}, {"confirmed": "已生成报告"},
    {"memory_class": "user_profile"}, {"is_credential": True},
])
def test_delivery_cannot_double_as_a_confirmation_or_user_fact(extractor_type, overrides):
    text = "已生成报告"
    sources = [_message("receipt", "tool", text), _message("assistant", "assistant", text)]
    item = _row(2, text, text, evidence_type="assistant_delivery")
    item.update(overrides)
    assert extractor_type(llm=MockLLM([json.dumps([item])])).extract(sources) == []


def test_delivery_must_be_a_single_sentence_even_if_tool_matches(extractor_type):
    text = "已完成部署。用户去过北京。"
    sources = [_message("tool", "tool", text), _message("reply", "assistant", text)]
    item = _row(2, text, text, evidence_type="assistant_delivery")
    assert extractor_type(llm=MockLLM([json.dumps([item])])).extract(sources) == []


@pytest.mark.parametrize(("text", "quote"), [
    ("不是这样的，我去过北京是你之前的错误回答。", "我去过北京"),
    ("某人说我去过北京。", "我去过北京"),
    ("我不使用 dev@example.org。", "使用 dev@example.org"),
    ("请联系 olddev@example.org。", "dev@example.org"),
    ("邮件发送到 test.dev@example.org。", "dev@example.org"),
    ("版本号是 5.23。", "23"),
    ("不要访问 https://example.org/path。", "https://example.org"),
    ("你说“我去过北京”，这不对。", "我去过北京"),
    ("He said I went to Beijing.", "I went to Beijing"),
    ("No, I went to Beijing was your answer.", "I went to Beijing"),
    ("如果我去过北京就好了。我去过北京。", "我去过北京"),
])
def test_clipped_or_repeated_statement_is_rejected(text, quote):
    llm = MockLLM([json.dumps([_row(1, quote, quote)])])
    assert AgentLlmExtractor(llm=llm).extract([_message("user", "user", text)]) == []


@pytest.mark.parametrize("role", ["", "custom"])
def test_untyped_legacy_input_cannot_claim_a_role_specific_confirmation(role):
    source = _message("legacy", role, "认可方案")
    forged = _row(1, "新偏好", source.content, confirmed="建议使用杭州")
    ext = AgentLlmExtractor(llm=MockLLM([json.dumps([forged])]))
    assert ext.extract([source]) == []


@pytest.mark.parametrize("role", ["", "custom"])
def test_mixed_batch_allows_legacy_source_with_null_fields(role):
    source = _message("legacy", role, "原有数据")
    row = _row(2, source.content, source.content, evidence_type=None, confirmed=None)
    ext = AgentLlmExtractor(llm=MockLLM([json.dumps([row])]))
    [unit] = ext.extract([_message("proposal", "assistant", "建议使用杭州"), source])
    assert unit.content == source.content and unit.provenance == [source.id]


@pytest.mark.parametrize(("prefix", "fact"), [
    ("举个假设，", "我去北京"), ("邮件发送到 test.", "dev@ex.org"),
])
def test_partial_sentence_split_cannot_create_a_fact(monkeypatch, prefix, fact):
    monkeypatch.setattr(agent_llm_extractor, "CONTENT_MAX_UNIT_CHARS", len(prefix))
    source = _message("user", "user", prefix + fact)
    llm = MockLLM(["[]", json.dumps([_row(1, fact, fact)])])
    assert AgentLlmExtractor(llm=llm).extract([source]) == []
    assert llm.call_count == 2


@pytest.mark.parametrize("limit", [18, 24])
@pytest.mark.parametrize("batch_size", [1, 5])
@pytest.mark.parametrize("positive_first", [True, False])
def test_fragment_uses_its_own_occurrence(monkeypatch, limit, batch_size, positive_first):
    monkeypatch.setattr(agent_llm_extractor, "CONTENT_MAX_UNIT_CHARS", limit)
    quote = "我去过北京"
    fact = quote + "。"
    hypothesis = "如果" + quote + "就好了。"
    first, second = (fact, hypothesis) if positive_first else (hypothesis, fact)
    text = first.ljust(17, "甲") + "\n\n" + second.ljust(17, "乙")
    llm = MockLLM(["[]", json.dumps([_row(1, quote, quote)])])
    ext = AgentLlmExtractor(llm=llm, extract_batch_size=batch_size)
    result = ext.extract([_message("user", "user", text)])
    assert [unit.content for unit in result] == ([] if positive_first else [quote])
    assert llm.call_count == 2


@pytest.mark.parametrize("bad", [
    {"content": "hello"}, {"confidence": "bad", "content": "hello", "evidence": "missing"},
    {"confidence": 1, "content": ""},
])
def test_protocol_errors_precede_evidence_filters(extractor_type, bad):
    source = _message("src", "user", "我住在广州")
    invalid = {"source_id": 1, **bad}
    good = _row(1, source.content, source.content)
    responses = [[invalid], [invalid, good], [{**good, "evidence": ""}], []]
    llm = MockLLM([json.dumps(rows) for rows in responses])
    ext = extractor_type(llm=llm)
    with pytest.raises(InvalidExtractionCandidateError):
        ext.extract([source])
    assert llm.call_count == 1
    assert [u.content for u in ext.extract([source])] == [source.content]
    assert ext.extract([source]) == []
    assert ext.extract([source]) == []
    assert llm.call_count == 4


@pytest.mark.parametrize(("text", "day"), [
    ("我去过北京", None), ("我在2025年去过北京", None), ("我在2025年5月去过北京", None),
    ("我在2025年5月7日去过北京", "2025-05-07"), ("我昨天去了北京", "2026-05-31"),
    ("我上周去了北京", "2026-05-25"), ("I visited Beijing last week.", "2026-05-25"),
    ("I visited Beijing the day before yesterday.", "2026-05-30"),
    ("我上上周五去了北京", "2026-05-22"), ("我去年5月7日去了北京", "2025-05-07"),
    ("I visited Beijing last week on Friday.", "2026-05-29"),
    ("I visited Beijing last week on Fri.", None), ("我昨天和今天都去了北京", None),
    ("我在2025年的5月7日去了北京", "2025-05-07"), ("我去年2月29日去了北京", None),
    ("我在5月7日和5月9日去了北京", None), ("我在昨天和5月9日去了北京", None),
    ("我上周末去了北京", "2026-05-30"), ("我上个月去了北京", None),
])
def test_event_time_comes_from_source_not_model(extractor_type, text, day):
    source = _message("user", "user", text)
    source.temporal.t_message = datetime.fromisoformat("2026-06-01T00:30:00+08:00")
    llm = MockLLM([json.dumps([_row(1, text, text, event_date="2025-05-01")])])
    [unit] = extractor_type(llm=llm).extract([source])
    expected = local_calendar_boundary(datetime.fromisoformat(day)) if day else None
    assert unit.temporal.t_event == expected


def test_unanchored_relative_date_does_not_use_extraction_time():
    text = "我昨天去了北京"
    llm = MockLLM([json.dumps([_row(1, text, text, event_date="2025-05-01")])])
    [unit] = AgentLlmExtractor(llm=llm).extract([_message("user", "user", text)])
    assert unit.temporal.t_event is None


def test_legacy_extractor_plugin_retains_both_overrides():
    calls = []

    class LegacyExtractor(ExtractorImpl):
        def _llm_extract_batch(self, units, *, context=None):
            calls.append("batch")
            return super()._llm_extract_batch(units, context=context)

        def build_candidates(self, items, units):
            calls.append("candidates")
            return super().build_candidates(items, units)

    row = _row(1, "部署服务", "部署服务", kind="decision", destination="team")
    llm = MockLLM([json.dumps([row])])
    with ExtractorProducer.registration_scope():
        ExtractorProducer.register("legacy_test")(lambda _: LegacyExtractor(llm=llm))
        for target in ("legacy_test", "llm", "agent_llm", "document_fact", "team_llm"):
            ctx = AssemblyContext()
            LlmProducer.put("test_llm", llm, ctx=ctx)
            ext = ExtractorProducer.build(target, {"llm": "test_llm"}, ctx)
            source = _message("src", "user", row["content"])
            source.system_metadata["source_role"] = "user"
            context = ExtractContext(collective_destinations=["team"])
            [unit] = ext.extract([source], context=context)
            assert unit.content == row["content"]
    assert calls == ["batch", "candidates"]
