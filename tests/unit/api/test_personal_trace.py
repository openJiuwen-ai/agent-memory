# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Personal diagnostics must not alter results or disclose raw retrieval metadata."""

import json
from dataclasses import asdict
from unittest.mock import AsyncMock

import pytest

from jiuwen_memory.api import (
    BackendError,
    Context,
    Scope,
    ValidationError,
    assemble_runtime,
    build_dev_authenticator,
    internal_context,
    personal_error_trace,
)
from jiuwen_memory.common.errors import StorageRetrievalError
from jiuwen_memory.common.type_def import ChannelError, RecallChannel
from jiuwen_memory.control.application.personal_trace import PersonalTraceBuilder
from jiuwen_memory.control.application.query import MemoryQueryService
from jiuwen_memory.retrieval.types import RetrievalResult, TrajectoryStep
from jiuwen_memory_entry.core.api_contract import to_jsonable
from jiuwen_memory_entry.core.error_response import error_response

pytestmark = pytest.mark.unit


@pytest.fixture
def search_data():
    runtime = assemble_runtime()
    try:
        api = runtime.api
        security = internal_context(build_dev_authenticator())
        for name in ("private-a", "private-b", "private-c"):
            scope = Scope(org="local", user="developer", agent="sample", session=name)
            api.add("needle private content", scope, security=security)
        yield api, security, Context(extensions={"personal": {}})
    finally:
        runtime.close()


def test_trace_is_opt_in_and_retains_the_same_authorized_order(search_data):
    api, security, context = search_data
    default = api.search("needle", context, security=security, top_k=2)
    assert set(to_jsonable(default)) == {"items", "scores_comparable"}
    result = api.search("needle", context, security=security, top_k=2, with_trajectory=True)
    assert [(h.scope, h.item.unit_id) for h in result.items] == [
        (h.scope, h.item.unit_id) for h in default.items
    ]
    trace = to_jsonable(result)["retrieval_trace"]
    assert trace["version"] == 1 and trace["elapsed_ms"] >= 0
    assert trace["selection"] == [{"group": 1, "rank": 1}, {"group": 2, "rank": 1}]
    assert trace["steps"][-1]["reason"] == "top_k"
    assert trace["steps"][-1]["candidate_count"] == 2
    assert {"eligible", "parse", "recall", "fuse", "authorize", "merge"} <= {
        step["stage"] for step in trace["steps"]
    }
    encoded = json.dumps(trace)
    for secret in ("private", "needle", "developer", result.items[0].item.unit_id):
        assert secret not in encoded
    with pytest.raises(ValidationError, match="boolean"):
        api.search("needle", context, security=security, with_trajectory="true")


def test_unrelated_scopes_are_excluded_before_tracing(search_data, monkeypatch):
    api, security, context = search_data
    scopes = [hit.scope for hit in api.search("needle", context, security=security).items]
    assert len(scopes) == 3
    outsiders = [Scope(org="other", user="developer"), Scope(org="local", user="someone")]
    monkeypatch.setattr(
        MemoryQueryService, "candidate_scopes", lambda _: [*outsiders, *scopes],
    )
    original = MemoryQueryService.list_with_permission_contexts

    async def authorized_only(self, scope, **kwargs):
        assert scope not in outsiders
        return await original(self, scope, **kwargs)

    monkeypatch.setattr(MemoryQueryService, "list_with_permission_contexts", authorized_only)
    result = api.search("needle", context, security=security, with_trajectory=True)
    groups = [step.group for step in result.retrieval_trace.steps if step.stage == "eligible"]
    assert groups == [1, 2, 3]
    assert [hit.scope for hit in result.items] == scopes


def test_empty_source_does_not_disclose_group_count(search_data):
    api, security, _ = search_data
    result = api.search(
        "needle", Context(extensions={"personal": {"source": "missing"}}),
        security=security, with_trajectory=True,
    )
    assert result.items == []
    assert [s.stage for s in result.retrieval_trace.steps] == ["merge"]
    assert result.retrieval_trace.selection == []


def test_scope_limit_is_distinct_from_round_robin(search_data):
    api, security, context = search_data
    scope = Scope(org="local", user="developer", agent="sample", session="private-a")
    for index in range(3):
        api.add(f"needle private content {index}", scope, security=security)
    for k in (1, 2, 4):
        plain = api.search("needle", context, security=security, top_k=k)
        data = to_jsonable(api.search(
            "needle", context, security=security, top_k=k, with_trajectory=True,
        ))
        trace = data.pop("retrieval_trace")
        assert data == to_jsonable(plain)
        steps = trace["steps"]
        limits = [s for s in steps if s["stage"] == "limit"]
        assert [(s["group"], s["candidate_count"]) for s in limits] == (
            [(1, k)] if k < 4 else []
        )
        if limits:
            assert steps.index(limits[0]) < next(
                i for i, step in enumerate(steps) if step["stage"] == "disclose"
            )
        assert steps[-1]["reason"] == "top_k"


def test_successful_rerank_is_not_a_second_rewrite_failure(search_data, monkeypatch):
    api, security, context = search_data
    steps = [TrajectoryStep(stage, detail={"rewrite": "fallback"}) for stage in ("parse", "rerank")]
    monkeypatch.setattr(
        MemoryQueryService, "recall", AsyncMock(return_value=RetrievalResult(trajectory=steps)),
    )
    trace = api.search("needle", context, security=security, with_trajectory=True).retrieval_trace
    assert trace.status == "degraded"
    assert [(s.stage, s.status) for s in trace.steps if s.group == 1][1:] == [
        ("parse", "degraded"), ("rerank", "ok"),
    ]


@pytest.mark.parametrize("cut, packed, expected", [
    ({}, 2, [("content_pack", 2)]),
    ({"top_k_cut": "2"}, 1, [("limit", 2), ("content_pack", 1)]),
])
def test_packing_is_not_mistaken_for_top_k(search_data, monkeypatch, cut, packed, expected):
    api, security, context = search_data
    stages = [
        TrajectoryStep("secondary_rank", candidate_count=4),
        TrajectoryStep("content_pack", candidate_count=packed, detail=cut),
    ]
    monkeypatch.setattr(
        MemoryQueryService, "recall", AsyncMock(return_value=RetrievalResult(trajectory=stages)),
    )
    trace = api.search("needle", context, security=security, top_k=2, with_trajectory=True)
    assert [(s.stage, s.candidate_count) for s in trace.retrieval_trace.steps
            if s.group == 1 and s.stage in ("limit", "content_pack")] == expected


def test_diagnostics_are_bounded_and_exclude_private_details():
    trace = PersonalTraceBuilder()
    trace.collect(RetrievalResult(trajectory=[
        TrajectoryStep("secret-stage", detail={"source": "secret"}),
        TrajectoryStep("parse", detail={"rewrite": "fallback", "raw": "secret"}),
        TrajectoryStep("rerank", detail={"error": "secret", "skipped": "degraded"}),
        TrajectoryStep("rerank", detail={"skipped": "no_reranker_configured"}),
        TrajectoryStep("recall", RecallChannel.VECTOR, detail={"source": "vector_l1"}),
        TrajectoryStep("trace_truncated"),
        *[TrajectoryStep("recall", detail={"source": "secret"}) for _ in range(150)],
    ]))
    error = BackendError("down")
    trace.attach_failure(error)
    data = asdict(personal_error_trace(error))
    assert len(data["steps"]) == 128
    assert data["truncated"] and data["steps"][-1]["status"] == "failed"
    assert data["steps"][0]["reason"] == "rewrite_fallback"
    assert data["steps"][1]["status"] == "degraded"
    assert data["steps"][2]["status"] == "degraded"
    assert data["steps"][3]["layer"] == "l1"
    assert "secret" not in json.dumps(data)
    failure = StorageRetrievalError([
        ChannelError(channel, "secret", "error", "secret")
        for channel in (RecallChannel.KEYWORD, RecallChannel.VECTOR)
    ])
    trace.attach_failure(failure)
    failed = personal_error_trace(failure)
    assert failed.truncated and len(failed.steps) == 128
    assert [s.channel for s in failed.steps[-2:]] == ["keyword", "vector"]


def test_failed_channel_keeps_http_failure_and_omits_backend_message(search_data, monkeypatch):
    api, security, context = search_data
    error = ChannelError(RecallChannel.VECTOR, "private-source", "secret", "private error")
    monkeypatch.setattr(
        MemoryQueryService, "recall", AsyncMock(return_value=RetrievalResult(errors=[error])),
    )
    with pytest.raises(BackendError) as ordinary:
        api.search("needle", context, security=security)
    assert ordinary.type is BackendError
    assert personal_error_trace(ordinary.value) is None
    with pytest.raises(BackendError) as caught:
        api.search("needle", context, security=security, with_trajectory=True)
    status, body, _ = error_response(type(caught.value), caught.value)
    assert status == 503 and body["error"] == "BackendError"
    trace = body["retrieval_trace"]
    assert trace["selection"] == [] and trace["status"] == "failed"
    assert trace["steps"][-1]["channel"] == "vector"
    assert "private" not in json.dumps(body)
    assert "secret" not in json.dumps(body)


def test_all_channels_failed_keeps_original_error_type(search_data, monkeypatch):
    api, security, context = search_data

    async def unavailable(*args, **kwargs):
        raise StorageRetrievalError([
            ChannelError(RecallChannel.KEYWORD, "private-source", "secret", "private error"),
            ChannelError(RecallChannel.KEYWORD, "another-source", "secret", "private error"),
            ChannelError(RecallChannel.VECTOR, "private-source", "secret", "private error"),
        ])

    monkeypatch.setattr(MemoryQueryService, "recall", unavailable)
    with pytest.raises(StorageRetrievalError) as caught:
        api.search("needle", context, security=security, with_trajectory=True)
    status, body, _ = error_response(type(caught.value), caught.value)
    assert status == 400 and body["error"] == "StorageRetrievalError"
    failures = [s for s in body["retrieval_trace"]["steps"] if s["stage"] == "failure"]
    assert [s["channel"] for s in failures] == ["keyword", "vector"]
    assert body["retrieval_trace"]["selection"] == []
    assert "private" not in json.dumps(body)


@pytest.mark.parametrize("error", [
    BackendError("private"),
    StorageRetrievalError([ChannelError(RecallChannel.KEYWORD, "secret", "error", "private")]),
])
def test_diagnostics_do_not_follow_reused_provider_exceptions(search_data, monkeypatch, error):
    api, security, context = search_data

    monkeypatch.setattr(MemoryQueryService, "recall", AsyncMock(side_effect=error))
    for enabled in (True, False, True):
        with pytest.raises(type(error)) as caught:
            api.search("needle", context, security=security, with_trajectory=enabled)
        _, body, _ = error_response(type(caught.value), caught.value)
        assert ("retrieval_trace" in body) is enabled
        assert "private" not in json.dumps(body)


def test_trace_preserves_results_across_scope_and_limit_boundaries(search_data):
    api, security, context = search_data
    for k in (1, 2, 3, 4, 100):
        ordinary = api.search("needle", context, security=security, top_k=k)
        traced = api.search("needle", context, security=security, top_k=k, with_trajectory=True)
        data = to_jsonable(traced)
        trace = data.pop("retrieval_trace")
        assert data == to_jsonable(ordinary)
        n = min(k, 3)
        assert trace["selection"] == [{"group": i + 1, "rank": 1} for i in range(n)]
        assert trace["steps"][-1]["reason"] == ("top_k" if k < 3 else "round_robin")


def test_bad_optional_diagnostics_cannot_break_a_valid_search(search_data, monkeypatch):
    api, security, context = search_data
    original = MemoryQueryService.recall

    async def odd_metadata(*args, **kwargs):
        result = await original(*args, **kwargs)
        result.trajectory.extend([
            TrajectoryStep("parse", detail=None),
            TrajectoryStep("recall", cost_ms=10**500, candidate_count=10**500),
            TrajectoryStep("recall", cost_ms=True, candidate_count=False),
            TrajectoryStep("recall", cost_ms=float("nan"), candidate_count=1.5),
            TrajectoryStep("resolve", detail={"degraded": "private reason"}),
        ])
        return result

    expected = api.search("needle", context, security=security)
    monkeypatch.setattr(MemoryQueryService, "recall", odd_metadata)
    result = api.search("needle", context, security=security, with_trajectory=True)
    data = to_jsonable(result)
    trace = data.pop("retrieval_trace")
    assert data == to_jsonable(expected)
    assert trace["status"] == "degraded"
    invalid = [s for s in trace["steps"] if s["stage"] == "recall" and s["channel"] is None]
    assert invalid and all(s["candidate_count"] is None and s["cost_ms"] is None for s in invalid)
    encoded = json.dumps(trace, allow_nan=False)
    assert "private" not in encoded and str(10**500) not in encoded


def test_missing_plugin_trajectory_keeps_authorized_hits(search_data, monkeypatch):
    api, security, context = search_data
    expected = to_jsonable(api.search("needle", context, security=security))
    original = MemoryQueryService.recall

    async def without_steps(*args, **kwargs):
        result = await original(*args, **kwargs)
        result.trajectory = None
        return result

    monkeypatch.setattr(MemoryQueryService, "recall", without_steps)
    data = to_jsonable(api.search("needle", context, security=security, with_trajectory=True))
    trace = data.pop("retrieval_trace")
    assert trace["status"] == "degraded"
    assert any(s["stage"] == "trajectory" and s["status"] == "degraded" for s in trace["steps"])
    assert data == expected


@pytest.mark.parametrize("size", [126, 127, 128, 129, 512])
def test_late_degradation_and_terminal_step_survive_the_trace_budget(size):
    trace = PersonalTraceBuilder()
    trace.collect(RetrievalResult(trajectory=[
        *[TrajectoryStep("recall") for _ in range(size)],
        TrajectoryStep("rerank", detail={"error": "private"}),
    ]))
    trace.merged(trace.started, limited=False)
    result = trace.finish()
    assert result.status == "degraded"
    assert len(result.steps) == min(128, size + 2)
    assert result.truncated is (size + 2 > 128)
    assert result.steps[-1].stage == "merge"
