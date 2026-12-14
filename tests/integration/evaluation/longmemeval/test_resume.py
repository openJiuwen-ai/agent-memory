# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LongMemEval 端到端断点续跑、并发一致性、降级拦截与 QA 隔离。"""

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from evaluation.longmemeval import harness, run
from jiuwen_memory.common.embedder.embedder_impl.hashing_embedder import HashingEmbedder
from jiuwen_memory.retrieval.types import TrajectoryStep
from tests.integration.evaluation.longmemeval.fixtures import cli_args, mock_openai_hosts, run_cli

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("first,second", [(1, 2), (2, 1)])
def test_resume_across_concurrency_and_generations(bench, first, second):
    execute, calls, _ = bench
    baseline = execute("baseline", "--concurrency", str(first))
    assert baseline["metrics"]["qa_accuracy"]["value"] == 0.5
    assert ("storage_recall_wall_ms.avg" in baseline["metrics"]) == (first == 1)
    expected = {
        k: v
        for k, v in baseline["metrics"].items()
        if not k.startswith(("storage_", "memory_", "trajectory_", "retrieved_tokens"))
    }
    for dest, src in [("second", "baseline"), ("third", "second")]:
        result = execute(dest, "--concurrency", str(second), source=src)
        assert not calls
        assert result["metrics"] == expected
        assert result["qa_records"] == baseline["qa_records"]
        assert result["execution"]["retrieval_hits"] == 2
        assert result["execution"]["qa_hits"] == 2


def test_fresh_serial_and_concurrent_scores_match(bench):
    execute, _, _ = bench
    serial = execute("serial")
    concurrent = execute("concurrent", "--concurrency", "2")
    for name, metric in concurrent["metrics"].items():
        assert metric == serial["metrics"][name]
    assert serial["qa_records"] == concurrent["qa_records"]


@pytest.mark.parametrize("workers", ["1", "2"])
def test_partial_failure_and_corrupt_checkpoint_recovery(bench, tmp_path, workers):
    execute, calls, failures = bench
    failures.update(["a", "bad-b"])
    partial = execute("first", "--concurrency", workers, code=1)
    assert partial["n_queries"] == 1
    assert partial["execution"]["completed"] == 0
    assert {f["stage"] for f in partial["failures"]} == {"retrieval", "qa"}
    assert "secret" not in json.dumps(partial)
    failures.clear()
    recovered = execute("second", source="first")
    assert recovered["execution"]["completed"] == 2
    assert Counter(calls) == {
        ("add", "a"): 1,
        ("answer", "a"): 2,
        ("judge", "a"): 2,
        ("answer", "b"): 2,
        ("judge", "b"): 2,
    }
    target = next((tmp_path / "second/checkpoints/qa").glob("*.json"))
    target.write_bytes(b"{broken")
    repaired = execute("third", source="second")
    assert repaired["execution"]["retrieval_hits"] == 2
    assert repaired["execution"]["qa_hits"] == 1


@pytest.mark.parametrize(
    "change,retrieval_hits,qa_hits",
    [
        ("RETRIEVAL_PROTOCOL", 0, 0),
        ("--granularity=session", 0, 0),
        ("--recall-top-k=100", 0, 0),
        ("--no-infer", 0, 0),
        ("QA_PROTOCOL", 2, 0),
        ("--judge-model=new", 2, 0),
        ("--answer-cutoffs=1", 2, 0),
        ("--judge-temperature=0.5", 2, 0),
        ("--judge-api-key=rotated", 2, 2),
        ("--samples=1,0", 2, 2),
    ],
)
def test_changed_options_invalidate_dependent_stages(
    bench, monkeypatch, change, retrieval_hits, qa_hits
):
    execute, calls, _ = bench
    execute("first")
    options = ["--concurrency=2"]
    if change.startswith("--"):
        options.append(change)
    else:
        monkeypatch.setattr(run, change, "changed")
    result = execute("next", *options, source="first")
    assert result["execution"]["retrieval_hits"] == retrieval_hits
    assert result["execution"]["qa_hits"] == qa_hits
    expected_calls = (2 - qa_hits) * (1 if change == "--answer-cutoffs=1" else 2)
    assert Counter(stage for stage, _ in calls) == Counter(
        add=2 - retrieval_hits, answer=expected_calls, judge=expected_calls
    )
    fresh = execute("fresh", *options, "--no-checkpoint")
    assert result["metrics"] == fresh["metrics"]
    assert result["qa_records"] == fresh["qa_records"]


def test_completed_retrieval_skips_backend_assembly(bench, monkeypatch):
    execute, calls, _ = bench
    execute("first")
    monkeypatch.setattr(
        "evaluation.longmemeval.harness.assemble_runtime",
        lambda **kw: pytest.fail("全部命中检索断点时不应装配后端"),
    )
    result = execute("next", "--judge-model=other", source="first")
    assert result["execution"]["retrieval_hits"] == 2
    assert len(calls) == 8


def _assert_degraded_recovery(execute, tmp_path, expected_failure):
    partial = execute("first", "--concurrency=2", code=1)
    assert [c["query_id"] for c in partial["cases"]] == ["b"]
    assert partial["failures"] == [expected_failure]
    for folder in ("retrieval", "qa"):
        files = (tmp_path / "first/checkpoints" / folder).glob("*.json")
        assert [json.loads(path.read_text())["query_id"] for path in files] == ["b"]


@pytest.mark.parametrize(
    "case",
    [
        ("degraded", "DegradedRetrievalError", "vector"),
        ("all", "StorageRetrievalError", "keyword,vector"),
    ],
)
def test_channel_degradation_retried_after_recovery(bench, tmp_path, case):
    failure, kind, channels = case
    execute, calls, failures = bench
    failures.add(f"{failure}-a")
    _assert_degraded_recovery(
        execute,
        tmp_path,
        {"query_id": "a", "stage": "retrieval", "error_type": kind, "channels": channels},
    )
    failures.clear()
    resumed = execute("second", source="first")
    assert resumed["execution"]["retrieval_hits"] == resumed["execution"]["qa_hits"] == 1
    assert Counter(calls) == {("add", "a"): 1, ("answer", "a"): 2, ("judge", "a"): 2}


@pytest.mark.parametrize(
    "case",
    [
        ("rerank", {"skipped": "reranker_unavailable", "error": "timeout"}, "rerank"),
        ("resolve", {"skipped": "degraded", "error": "timeout"}, "resolve"),
        ("parse", {"rewrite": "fallback", "fallback_reason": "llm_error"}, "rewrite"),
        ("parse", {"rewrite": "fallback", "fallback_reason": "invalid_json"}, "rewrite"),
    ],
)
def test_trajectory_degradation_blocks_checkpoint(bench, tmp_path, monkeypatch, case):
    stage, detail, expected_channel = case
    execute, calls, _ = bench
    api = harness.assemble_runtime().api
    search = api.search
    degrade = True

    def flaky_search(text, *args, **kwargs):
        result = search(text, *args, **kwargs)
        if degrade and text.endswith("a"):
            result.trajectory.append(TrajectoryStep(stage=stage, detail=detail))
        return result

    monkeypatch.setattr(api, "search", flaky_search)
    _assert_degraded_recovery(
        execute,
        tmp_path,
        {
            "query_id": "a",
            "stage": "retrieval",
            "error_type": "DegradedRetrievalError",
            "channels": expected_channel,
        },
    )
    degrade = False
    resumed = execute("second", source="first")
    assert resumed["execution"]["retrieval_hits"] == resumed["execution"]["qa_hits"] == 1
    assert Counter(calls) == {("add", "a"): 1, ("answer", "a"): 2, ("judge", "a"): 2}


def test_real_backend_embedding_timeout_and_keyword_only_resume(tmp_path, monkeypatch):
    args = [*cli_args(tmp_path, "ab", answer=""), "--judge-api-key="]
    embed = HashingEmbedder.embed_query

    def timeout(self, text):
        if text == "question-a":
            raise TimeoutError("down")
        return embed(self, text)

    first = tmp_path / "first"
    with monkeypatch.context() as patch:
        patch.setattr(HashingEmbedder, "embed_query", timeout)
        partial = run_cli(args, first, "--concurrency=2", code=1)
    assert partial["failures"] == [
        {
            "query_id": "a",
            "stage": "retrieval",
            "error_type": "DegradedRetrievalError",
            "channels": "vector",
        }
    ]
    resumed = run_cli(args, tmp_path / "next", source=first)
    assert resumed["execution"]["retrieval_hits"] == 1
    assert resumed["execution"]["completed"] == 2

    (tmp_path / "config.yml").write_text("globals: {vector_enabled: false}")
    kw_first = tmp_path / "kw-first"
    assert run_cli(args, kw_first)["execution"]["completed"] == 2
    assert run_cli(args, tmp_path / "kw-next", source=kw_first)["execution"]["retrieval_hits"] == 2


def test_in_memory_crash_recovery_and_openai_endpoint_fingerprint(tmp_path, monkeypatch):
    args = [*cli_args(tmp_path, "ab", answer=""), "--judge-api-key="]
    first = tmp_path / "crashed"
    snippet = (
        "import os, sys\n"
        "from evaluation.longmemeval import run\n"
        "from evaluation.longmemeval.checkpoint import CheckpointStore\n"
        "orig = CheckpointStore.save_retrieval\n"
        "def crash(store, outcome):\n"
        "    orig(store, outcome)\n"
        "    os._exit(73)\n"
        "CheckpointStore.save_retrieval = crash\n"
        "sys.exit(run.main(sys.argv[1:]))\n"
    )
    child = subprocess.run(
        [sys.executable, "-c", snippet, *args, "--output-dir", str(first)],
        timeout=60,
        capture_output=True,
    )
    assert child.returncode == 73, child.stderr[-500:]
    resumed = run_cli(args, tmp_path / "recovered", "--concurrency=2", source=first)
    assert resumed["execution"]["retrieval_hits"] == 1
    assert resumed["execution"]["completed"] == 2

    cfg = {
        "llm": {"default": "openai"},
        "globals": {"llm_api_key": "stub"},
        "classifier": {"default": {"target": "llm", "params": {"llm": "default"}}},
    }
    (tmp_path / "config.yml").write_text(json.dumps(cfg))
    hosts = mock_openai_hosts(monkeypatch)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://a.example/v1")
    run_cli([*args, "--no-infer", "--samples=0"], tmp_path / "ep-1")
    assert set(hosts) == {"a.example"}
    hosts.clear()
    monkeypatch.setenv("OPENAI_BASE_URL", "https://b.example/v1")
    ep2 = run_cli([*args, "--no-infer", "--samples=0"], tmp_path / "ep-2", source=tmp_path / "ep-1")
    assert ep2["execution"]["retrieval_hits"] == 0
    assert set(hosts) == {"b.example"}


def test_qa_disabled_incomplete_and_save_failures_preserve_results(bench, audit_bench, monkeypatch):
    execute, calls, failures = bench
    disabled = execute("disabled", "--judge-api-key=")
    assert disabled["metrics"]["qa_accuracy"]["detail"]["skipped"] == 1
    assert disabled["execution"]["qa_completed"] is None

    failures.add("unfinished-b")
    partial = execute("qa-fail", code=1)
    assert partial["metrics"]["qa_accuracy"]["value"] == 1
    assert partial["failures"][0]["stage"] == "qa"
    failures.clear()
    resumed = execute("qa-ok", source="qa-fail")
    assert resumed["execution"]["retrieval_hits"] == 2
    assert resumed["execution"]["qa_hits"] == 1

    original_replace = os.replace

    def fail_qa_save(src, dst):
        if Path(dst).parent.name == "qa":
            raise OSError("disk full")
        original_replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_qa_save)
        saved = execute("save-fail", code=1)
    assert saved["metrics"]["qa_accuracy"]["value"] == 0.5
    assert saved["execution"]["save_failures"] == 2

    def fail_artifact(*args, **kwargs):
        raise OSError("full")

    with monkeypatch.context() as patch:
        patch.setattr(harness, "write_json", fail_artifact)
        art = audit_bench("art-fail", "--samples=0", code=1)
    assert art["execution"]["retrieval_completed"] == 1
    assert art["execution"]["qa_completed"] == 1
    assert [f["stage"] for f in art["failures"]] == ["save_artifact"]


def test_client_audit_failure_keeps_scores_and_resume(bench, monkeypatch, tmp_path):
    import openai

    from evaluation.longmemeval.metrics import llm_judge

    execute, _, _ = bench
    audit = tmp_path / "client/events.jsonl"
    monkeypatch.setenv("LME_CLIENT_API_AUDIT_PATH", str(audit))
    monkeypatch.setattr(run, "openai_chat", llm_judge.openai_chat)
    choice = SimpleNamespace(message=SimpleNamespace(content="yes"), finish_reason="stop")
    response = SimpleNamespace(choices=[choice], usage=None)
    client = SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: response))
    monkeypatch.setattr(
        openai, "OpenAI", lambda **kw: SimpleNamespace(chat=client, close=lambda: None)
    )
    original_open = Path.open

    def fail_audit_open(path, *args, **kwargs):
        if path == audit:
            raise OSError("disk full")
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", fail_audit_open)
        first = execute("first", "--samples=0", "--answer-cutoffs=1", code=1)
    assert first["execution"]["qa_completed"] == 1
    assert first["execution"]["save_failures"] == 2
    assert first["metrics"]["qa_accuracy"]["value"] == 1
    resumed = execute("second", "--samples=0", "--answer-cutoffs=1", source="first")
    assert resumed["execution"]["qa_hits"] == 1
