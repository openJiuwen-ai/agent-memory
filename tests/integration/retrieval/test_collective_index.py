# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Collective turns use the same hybrid index as personal memories, with distinct visibility."""

import json
from contextlib import closing
from dataclasses import replace
from datetime import datetime

import pytest

from jiuwen_memory.api import Context, Dimension, Member, assemble_runtime, bind_collective_context
from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
from tests.unit.api.fixtures import HOME, ROOT_SECURITY, security_for

pytestmark = pytest.mark.integration
PEER = replace(HOME, agent="reviewer")
OTHER_USER = replace(PEER, user="bob")
COORDS = {"project": "payments", "team": "engineering"}


@pytest.fixture
def indexed():
    config = {"engine": {"default": "agent"}, "globals": {"write_document": False}}
    with closing(assemble_runtime(config=config)) as runtime:
        api = runtime.api
        user = security_for(api, replace(HOME, agent=""))
        for kind, key in COORDS.items():
            api.init_collective_dimension(
                Dimension(HOME.org, HOME.space, kind, key),
                [Member(HOME, "manager"), Member(PEER), Member(OTHER_USER)],
                security=ROOT_SECURITY,
            )
        yield api, user, bind_collective_context(user, COORDS)


def _recall(api, scope, security):
    result = api.search("retail", Context(scope), security=security)
    assert not result.errors, result.errors
    return {item.unit_id for item in result.items}


@pytest.mark.parametrize("destination", ["project", "team"])
def test_collective_turn_follows_its_destination_across_agents(indexed, monkeypatch, destination):
    api, user, bound = indexed
    personal, = api.add("retail notes", HOME, security=user)
    text = "retail transfers require approval above 68000 USD"

    def extract(_self, messages, **_kwargs):
        source = json.loads(messages[-1].content)["source_segments"][0]
        return json.dumps([{
            "kind": "experience", "destination": destination, "source_id": source["id"],
            "evidence": source["text"], "content": text,
        }])

    with monkeypatch.context() as patch:
        patch.setattr(EchoLLM, "chat", extract)

        def submit(turn):
            return api.add("", HOME, security=bound, system_metadata={
                "infer": True, "source_app": "jiuwenswarm",
                "sources": [{"id": turn, "role": "user", "text": text}],
            })

        decision, = submit("turn-1")
        assert submit("turn-2") == []

    assert _recall(api, PEER, bound) == {decision.id}
    other_user = security_for(api, replace(OTHER_USER, agent=""))
    assert not _recall(api, OTHER_USER, bind_collective_context(other_user, COORDS))
    for kind in COORDS:
        other = bind_collective_context(user, {**COORDS, kind: "other"})
        assert _recall(api, PEER, other) == (set() if kind == destination else {decision.id})
    assert _recall(api, HOME, user) == {personal.id}
    assert [unit.id for unit in api.list(HOME, security=user).items] == [personal.id]


def test_indexed_diary_requires_matching_project_team_and_group(indexed):
    api, user, bound = indexed
    metadata = {
        "infer": False, "record_kind": "daily", "source_app": "jiuwenswarm",
        "sources": [{"id": "tool", "role": "assistant", "text": "retail review scheduled"}],
    }
    diary, = api.add("", HOME, security=bound, system_metadata=metadata)
    assert api.add("", HOME, security=bound, system_metadata=metadata) == []
    assert _recall(api, PEER, bound) == {diary.id}
    for kind in ("project", "team", "group"):
        # Keep the reader enrolled so only the mismatch in coordinates excludes this diary.
        api.init_collective_dimension(
            Dimension(HOME.org, HOME.space, kind, "other"),
            [Member(PEER, "manager")], security=ROOT_SECURITY,
        )
        other = bind_collective_context(user, {**COORDS, kind: "other"})
        assert not _recall(api, PEER, other)


def test_same_collective_text_respects_landing_and_author(indexed, monkeypatch):
    api, user, bound = indexed
    for kind in ("project", "team"):
        api.init_collective_dimension(
            Dimension(HOME.org, HOME.space, kind, "other"),
            [Member(HOME, "manager")], security=ROOT_SECURITY,
        )
    other_project = bind_collective_context(user, {**COORDS, "project": "other"})
    other_team = bind_collective_context(user, {**COORDS, "team": "other"})
    text = "retail transfer standard approved"

    def extract(_self, messages, **_kwargs):
        source, = json.loads(messages[-1].content)["source_segments"]
        return json.dumps([{
            "kind": "experience", "destination": "team", "source_id": source["id"],
            "evidence": text, "content": text,
        }])

    monkeypatch.setattr(EchoLLM, "chat", extract)

    def submit(scope, security, shareable=False):
        return api.add("", scope, security=security, system_metadata={
            "shareable": shareable, "sources": [{"id": "turn", "role": "user", "text": text}],
        })

    decision, = submit(HOME, bound)
    assert submit(HOME, other_project) == []
    assert _recall(api, HOME, other_project) == {decision.id}
    assert len(submit(HOME, other_team)) == 1
    assert len(submit(PEER, bound)) == 1
    assert len(submit(HOME, bound, shareable=True)) == 1
    assert submit(HOME, bound) == []
    assert submit(HOME, other_team) == []


def test_only_current_sources_can_supply_collective_evidence(indexed, monkeypatch):
    api, _, bound = indexed
    previous = "retail limit proposed at 68000 effective tomorrow"
    current = "approve that version"

    def extract(_self, messages, **_kwargs):
        payload = json.loads(messages[-1].content)
        assert payload["observation_date"] == "2026-12-30"
        assert payload["recent_user_context"] == [
            {"text": previous, "observation_date": "2026-12-29"},
        ]
        source, = payload["source_segments"]
        assert source["text"] == current
        decision = {
            "kind": "experience", "destination": "project", "source_id": source["id"],
            "evidence": current, "content": "retail limit approved at 68000",
        }
        return json.dumps([
            decision, dict(decision, evidence=previous, content=previous),
            dict(decision, source_id="prior-0", evidence=previous, content=previous),
        ])

    monkeypatch.setattr(EchoLLM, "chat", extract)
    approved_at = datetime.fromisoformat("2026-12-30T00:10:00+08:00")
    sources = [
        {"id": "prior-0", "role": "user_context", "text": previous,
         "observed_at": "2026-12-29T23:50:00+08:00"},
        {"id": "turn", "role": "user", "text": current},
    ]
    decision, = api.add(
        "", HOME, security=bound, occurred_at=approved_at, system_metadata={"sources": sources},
    )
    assert decision.content == "retail limit approved at 68000"
    assert "sources" not in decision.system_metadata
    assert _recall(api, PEER, bound) == {decision.id}
