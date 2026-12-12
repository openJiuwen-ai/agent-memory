# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""真实 CLI、数据适配、并发调度、判分和文件系统。只替换外部模型与记忆后端。"""

import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from evaluation.longmemeval import plan, run
from jiuwen_memory.common.type_def.retrieval import ChannelError, RecallChannel
from jiuwen_memory.retrieval.types import TrajectoryStep

pytestmark = pytest.mark.integration


@pytest.fixture(name="backend")
def make_backend():
    extractor = SimpleNamespace()
    retriever = SimpleNamespace(storage=SimpleNamespace())
    engine = SimpleNamespace(
        _kv=SimpleNamespace(scan=lambda *a, **kw: []),
        _retriever=retriever,
        _evolver=SimpleNamespace(_extractor=extractor),
    )
    return SimpleNamespace(engine=engine, retriever=retriever, extractor=extractor)


@pytest.fixture(name="bench")
def make_bench(tmp_path, monkeypatch, backend):
    data = tmp_path / "data.json"
    data.write_text(
        json.dumps(
            [
                {
                    "question_id": user,
                    "question": f"question-{user}",
                    "answer": "ok",
                    "haystack_sessions": [[{"role": "user", "content": user}]],
                    "haystack_session_ids": ["session"],
                    "answer_session_ids": ["session"],
                    "haystack_dates": ["2023/04/01 (Sat) 12:00"],
                }
                for user in ("a", "b", "c", "d")
            ]
        )
    )
    config = tmp_path / "config.yml"
    config.write_text("memory_api: {}")
    calls = []
    failures = set()

    def add(text, scope, **kwargs):
        calls.append(("add", scope.user))
        if scope.user in failures:
            raise TimeoutError("secret")
        return [SimpleNamespace(id=scope.user)]

    def recall(text):
        errors = []
        if "degraded-" + text[-1] in failures:
            errors.append(ChannelError(RecallChannel.VECTOR, "store", "TimeoutError", "secret"))
        return SimpleNamespace(
            errors=errors,
            items=[SimpleNamespace(unit_id=text[-1], content=text)],
            trajectory=[TrajectoryStep(stage="recall", cost_ms=2.0)],
        )

    storage = backend.retriever.storage
    storage.recall = recall
    api = SimpleNamespace(
        _engine=backend.engine,
        add=add,
        search=lambda text, *a, **kw: storage.recall(text),
        inspect=lambda *a, **kw: [],
    )
    monkeypatch.setattr(
        "evaluation.longmemeval.harness.assemble_runtime",
        lambda **kw: SimpleNamespace(api=api, close=lambda: None),
    )

    def chat(url, model, key, options):
        def respond(system, prompt):
            user = next(u for u in "abcd" if f"question-{u}" in prompt)
            calls.append((options.audit_category, user))
            if options.audit_category == "answer":
                if "blank-" + user in failures:
                    return "  \n\t"
                return "ok"
            if "bad-" + user in failures:
                return "unclear"
            if "unfinished-" + user in failures:
                return "<judge_thinking>I have no final conclusion yet"
            return "no" if user == "b" else "yes"

        return respond

    monkeypatch.setattr(run, "openai_chat", chat)

    def execute(name, *args, source=None, code=0):
        calls.clear()
        out = tmp_path / name
        argv = [
            "--data",
            str(data),
            "--config",
            str(config),
            "--output-dir",
            str(out),
            "--samples",
            "0,1",
            "--max-questions",
            "0",
            "--judge-model",
            "judge",
            "--judge-base-url",
            "http://localhost",
            "--judge-api-key",
            "private-key",
            "--answer-cutoff",
            "1",
            "--answer-cutoffs",
            "1,2",
            *args,
        ]
        if source:
            argv.extend(["--resume-from", str(tmp_path / source)])
        assert run.main(argv) == code
        if code == 2:
            return None
        return json.loads((out / "result.json").read_text())

    return execute, calls, failures


@pytest.mark.parametrize("first,second", [(1, 2), (2, 1), (2, 2)])
def test_resume_across_concurrency_and_multiple_generations(bench, first, second):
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
        assert [case["query_id"] for case in result["cases"]] == ["a", "b"]
        assert "storage_recall_wall_ms" not in result["cases"][0]
        assert result["execution"]["retrieval_hits"] == 2
        assert result["execution"]["qa_hits"] == 2


@pytest.mark.parametrize("n", ["1", "2"])
def test_partial_recovery(bench, n):
    execute, calls, failures = bench
    failures.update(["a", "bad-b"])
    partial = execute("first", "--concurrency", n, code=1)
    assert partial["n_queries"] == 1
    assert partial["execution"]["completed"] == 0
    assert "qa_accuracy" not in partial["metrics"]
    assert {f["stage"] for f in partial["failures"]} == {"retrieval", "qa"}
    assert "secret" not in json.dumps(partial)
    failures.clear()
    result = execute("second", source="first")
    assert result["execution"]["completed"] == 2
    assert Counter(calls) == {
        ("add", "a"): 1,
        ("answer", "a"): 2,
        ("judge", "a"): 2,
        ("answer", "b"): 2,
        ("judge", "b"): 2,
    }


@pytest.mark.parametrize(
    "args",
    [
        ("--granularity", "session"),
        ("--recall-top-k", "100"),
        ("--no-infer",),
        ("--no-oracle-sessions",),
        ("--samples", "2,3"),
        ("--dialogue-turn-max-chars", "1000"),
    ],
)
def test_retrieval_change_invalidates_both_stages(bench, args):
    execute, calls, _ = bench
    execute("first")
    result = execute("next", *args, source="first")
    assert len(calls) == 10
    assert result["execution"]["retrieval_hits"] == 0
    assert result["execution"]["qa_hits"] == 0


@pytest.mark.parametrize(
    "args",
    [
        ("--judge-model", "new"),
        ("--answer-cutoffs", "1"),
        ("--judge-temperature", "0.5"),
        ("--answer-max-tokens", "100"),
    ],
)
def test_qa_change_preserves_retrieval(bench, args):
    execute, calls, _ = bench
    execute("first")
    result = execute("next", *args, source="first")
    assert result["execution"]["retrieval_hits"] == 2
    assert result["execution"]["qa_hits"] == 0
    assert calls and all(stage != "add" for stage, _ in calls)


@pytest.mark.parametrize(
    "args",
    [
        ("--samples", "0,0"),
        ("--concurrency", "0"),
        ("--artifact-dir", "audit", "--concurrency", "2"),
        ("--resume-from", "missing-dir"),
    ],
)
def test_bad_options_fail_before_ingestion(bench, args):
    execute, calls, _ = bench
    execute("first", *args, code=2)
    assert not calls


def test_all_failed_has_no_metrics(bench):
    execute, _, failures = bench
    failures.update(["a", "b"])
    result = execute("first", code=1)
    assert result["metrics"] == {}
    assert result["execution"]["status"] == "failed"


@pytest.mark.parametrize("stage", ["retrieval", "qa"])
def test_checkpoint_write_failure_preserves_results(bench, monkeypatch, stage):
    execute, _, _ = bench
    import os

    original = os.replace

    def replace(src, dst):
        if Path(dst).parent.name == stage:
            raise OSError("disk full")
        original(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    result = execute("first", code=1)
    assert result["n_queries"] == 2
    assert result["metrics"]["qa_accuracy"]["value"] == 0.5
    assert result["execution"]["save_failures"] == 2


@pytest.mark.parametrize("corrupt", [b"[]", b"{}", b"null", b"{", b"\xff", b'{"results":[]}'])
def test_corrupt_retrieval_only_recomputes_one_sample(bench, tmp_path, corrupt):
    execute, calls, _ = bench
    execute("first")
    file = next((tmp_path / "first/checkpoints/retrieval").glob("*.json"))
    file.write_bytes(corrupt)
    result = execute("next", source="first")
    assert len(calls) == 5
    assert result["execution"]["retrieval_hits"] == 1
    assert file.read_bytes() == corrupt


def test_qa_incomplete_recomputes_only_qa(bench, tmp_path):
    execute, calls, _ = bench
    execute("first")
    file = next((tmp_path / "first/checkpoints/qa").glob("*.json"))
    file.write_text("{}")
    result = execute("second", source="first")
    assert len(calls) == 4
    assert result["execution"]["qa_hits"] == 1


def test_disabled_checkpoints_and_yaml(tmp_path, bench):
    from evaluation.__main__ import _longmemeval_args

    execute, _, _ = bench
    args = _longmemeval_args(tmp_path / "config.yml", {"resume_from": "first"})
    assert args[args.index("--resume-from") + 1] == str(tmp_path / "first")
    execute("first", "--no-checkpoint")
    assert not (tmp_path / "first/checkpoints").exists()


def test_reorder_and_rotate_credentials(bench, tmp_path):
    execute, calls, _ = bench
    execute("first")
    result = execute("next", "--samples", "1,0", "--judge-api-key", "new", source="first")
    assert not calls
    assert [r["query_id"] for r in result["qa_records"]] == ["b", "a"]
    assert "private-key" not in (tmp_path / "first/manifest.json").read_text()


def test_completed_retrieval_does_not_require_live_store(bench, monkeypatch):
    execute, calls, _ = bench
    execute("first")

    def unavailable(**kwargs):
        pytest.fail("fully recovered retrieval should not open the backend")

    monkeypatch.setattr("evaluation.longmemeval.harness.assemble_runtime", unavailable)
    result = execute("next", "--judge-model", "other", source="first")
    assert len(calls) == 8
    assert result["execution"]["retrieval_hits"] == 2


def _memory_args(tmp_path, users):
    data = tmp_path / "data.json"
    config = tmp_path / "config.yml"
    config.write_text("memory_api: {}")
    data.write_text(
        json.dumps(
            [
                {
                    "question_id": user,
                    "question": "What fruit?",
                    "haystack_sessions": [[{"role": "user", "content": "I like apples."}]],
                    "haystack_session_ids": ["fruit"],
                    "answer_session_ids": ["fruit"],
                    "haystack_dates": ["2023/04/01 (Sat) 12:00"],
                }
                for user in users
            ]
        )
    )
    return [
        "--data",
        str(data),
        "--config",
        str(config),
        "--max-questions",
        "0",
        "--judge-api-key",
        "",
    ]


@pytest.mark.parametrize("mode", ["--checkpoint", "--no-checkpoint"])
def test_exclusive_output_before_manifest(tmp_path, monkeypatch, mode):
    """首轮已完成目录检查，在发布清单前让另一进程尝试写入同一目录。"""
    import subprocess
    import sys

    out = tmp_path / "shared"
    args = [*_memory_args(tmp_path, ("a",)), "--output-dir", str(out), mode]
    manifest = out / "manifest.json"
    report = out / "result.json"
    begin = run.CheckpointStore.begin
    observations = []

    def race(store, restored):
        assert not manifest.exists()
        child = subprocess.run(
            [sys.executable, "-m", "evaluation.longmemeval.run", *args, "--run-id=other"],
            timeout=60,
            capture_output=True,
        )
        observations.append((child.returncode, manifest.exists(), report.exists()))
        begin(store, restored)

    monkeypatch.setattr(run.CheckpointStore, "begin", race)
    assert run.main([*args, "--run-id=owner"]) == 0
    assert observations == [(2, False, False)], "冲突进程应在写入清单和报告前退出"
    assert json.loads(report.read_text())["evaluation_protocol"]["run_id"] == "owner"
    if mode == "--checkpoint":
        assert json.loads(manifest.read_text())["run_id"] == "owner"
    else:
        assert not manifest.exists()


def test_dataset_replacement_after_parsing_does_not_change_fingerprint(tmp_path, monkeypatch):
    args = _memory_args(tmp_path, ("a",))
    data = tmp_path / "data.json"
    data.write_text(data.read_text().replace("What fruit?", "I like"))
    first = tmp_path / "first"
    second = tmp_path / "second"
    dataset = plan.LongMemEvalDataset

    def replace_after_load(*args, **kwargs):
        loaded = dataset(*args, **kwargs)
        data.write_text(data.read_text().replace("apples", "oranges"))
        return loaded

    with monkeypatch.context() as patch:
        patch.setattr(plan, "LongMemEvalDataset", replace_after_load)
        assert run.main([*args, "--output-dir", str(first)]) == 0
    argv = [*args, "--output-dir", str(second), "--resume-from", str(first)]
    assert run.main(argv) == 0
    assert json.loads((second / "result.json").read_text())["execution"]["retrieval_hits"] == 0
    assert "apples" in next((first / "checkpoints/retrieval").glob("*.json")).read_text()
    assert "oranges" in next((second / "checkpoints/retrieval").glob("*.json")).read_text()


@pytest.mark.parametrize("target", ["--json", "--output-dir", "--artifact-dir"])
def test_preserve_historical_checkpoint_tree(audit_bench, tmp_path, target):
    execute = audit_bench
    execute("old")
    path = next((tmp_path / "old/checkpoints/retrieval").glob("*.json"))
    original = path.read_bytes()
    destination = path if target == "--json" else path.parent / "nested"
    execute("new", "--samples=0", "--no-checkpoint", target, str(destination), code=2)
    assert path.read_bytes() == original
    assert not (path.parent / "nested").exists()


def test_recheck_output_after_another_run_finishes(bench, monkeypatch, tmp_path):
    execute, calls, _ = bench
    out = tmp_path / "shared"
    argv = [f"--data={tmp_path / 'data.json'}", f"--config={tmp_path / 'config.yml'}"]
    prepared = run.prepare_run(
        [*argv, f"--output-dir={out}", "--no-checkpoint", "--judge-api-key="]
    )
    assert prepared is not None
    execute("shared")
    report = (out / "result.json").read_bytes()
    calls.clear()
    monkeypatch.setattr(run, "prepare_run", lambda argv: prepared)
    assert run.main([]) == 2
    assert not calls
    assert (out / "result.json").read_bytes() == report


def test_report_cannot_replace_output_lock(bench, tmp_path):
    execute, calls, _ = bench
    execute("run", "--json", str(tmp_path / "run/.longmemeval.lock"), code=2)
    assert not calls


def test_in_memory_process_interruption(tmp_path):
    """真实内存后端在第一题原子提交后硬退出，再以不同并发度恢复。"""
    import subprocess
    import sys

    first = tmp_path / "first"
    args = _memory_args(tmp_path, ("a", "b"))
    code = """
import os, sys
from evaluation.longmemeval import plan, run
from evaluation.longmemeval.checkpoint import CheckpointStore
original = CheckpointStore.save_retrieval
def crash(store, outcome):
    original(store, outcome)
    os._exit(73)
CheckpointStore.save_retrieval = crash
sys.exit(run.main(sys.argv[1:]))
"""
    child = subprocess.run(
        [sys.executable, "-c", code, *args, "--output-dir", str(first)],
        timeout=60,
        capture_output=True,
    )
    assert child.returncode == 73, child.stderr[-1000:]
    assert not (first / "result.json").exists()
    out = tmp_path / "next"
    assert (
        run.main(
            [*args, "--concurrency", "2", "--output-dir", str(out), "--resume-from", str(first)]
        )
        == 0
    )
    result = json.loads((out / "result.json").read_text())
    assert result["execution"]["retrieval_hits"] == 1
    assert result["execution"]["completed"] == 2
    a, b = result["cases"]
    assert a["source_scope_org"] != b["source_scope_org"]


def test_reject_reusing_run_id(bench):
    execute, calls, _ = bench
    execute("first", "--run-id", "pinned")
    execute("second", "--run-id", "pinned", source="first", code=2)
    assert not calls


def test_fresh_serial_and_concurrent_have_same_scores(bench):
    execute, _, _ = bench
    serial = execute("first")
    concurrent = execute("second", "--concurrency", "2")
    for name, metric in concurrent["metrics"].items():
        assert metric == serial["metrics"][name]
    assert serial["qa_records"] == concurrent["qa_records"]


def test_qa_checkpoint_must_cover_all_cutoffs(bench, tmp_path):
    from evaluation.longmemeval.checkpoint import digest

    execute, calls, _ = bench
    execute("first")
    file = next((tmp_path / "first/checkpoints/qa").glob("*.json"))
    payload = json.loads(file.read_text())
    del payload["result"]["cutoffs"]["2"]
    del payload["checksum"]
    payload["checksum"] = digest(payload)
    file.write_text(json.dumps(payload))
    result = execute("next", source="first")
    assert len(calls) == 4
    assert result["execution"]["qa_hits"] == 1


def test_resume_even_if_first_run_had_no_usable_results(bench):
    execute, calls, failures = bench
    failures.update(["a", "b"])
    execute("first", code=1)
    failures.clear()
    recovered = execute("second", source="first")
    assert len(calls) == 10
    assert recovered["execution"]["completed"] == 2


def test_missing_query_id_rejected(bench, tmp_path):
    execute, calls, _ = bench
    path = tmp_path / "data.json"
    data = json.loads(path.read_text())
    data[0]["question_id"] = None
    path.write_text(json.dumps(data))
    execute("first", code=2)
    assert not calls


def test_no_qa_on_disabled_judge(bench):
    execute, calls, _ = bench
    result = execute("first", "--judge-api-key", "")
    assert len(calls) == 2
    assert result["metrics"]["qa_accuracy"]["detail"]["skipped"] == 1
    assert result["execution"]["qa_completed"] is None


def test_qa_serialization_failure_never_discards_scores(bench, monkeypatch):
    from evaluation.longmemeval.checkpoint import CheckpointStore

    execute, _, _ = bench

    def invalid_key(self, outcome):
        raise TypeError("cannot encode")

    monkeypatch.setattr(CheckpointStore, "_qa_key", invalid_key)
    result = execute("first", code=1)
    assert result["metrics"]["qa_accuracy"]["value"] == 0.5
    assert result["execution"]["save_failures"] == 2
    assert result["execution"]["completed"] == 2


@pytest.mark.parametrize("sample", ["0", "1"])
def test_duplicate_question_ids_rejected_before_selection(bench, tmp_path, sample):
    execute, calls, _ = bench
    path = tmp_path / "data.json"
    rows = json.loads(path.read_text())
    rows[1] = {**rows[0], "haystack_sessions": rows[1]["haystack_sessions"]}
    path.write_text(json.dumps(rows))
    execute("first", "--samples", sample, "--concurrency", "2", code=2)
    assert not calls
    assert not (tmp_path / "first/manifest.json").exists()


@pytest.mark.parametrize("concurrency", ["1", "2"])
def test_degraded_retrieval_retried_after_recovery(bench, tmp_path, concurrency):
    execute, calls, failures = bench
    failures.add("degraded-a")
    partial = execute("first", "--concurrency", concurrency, code=1)
    assert [case["query_id"] for case in partial["cases"]] == ["b"]
    assert partial["failures"] == [
        {
            "query_id": "a",
            "stage": "retrieval",
            "error_type": "DegradedRetrievalError",
            "channels": "vector",
        }
    ]
    assert "secret" not in json.dumps(partial)
    for stage in ("retrieval", "qa"):
        files = (tmp_path / "first/checkpoints" / stage).glob("*.json")
        assert [json.loads(f.read_text())["query_id"] for f in files] == ["b"]
    failures.clear()
    result = execute("second", source="first")
    assert result["execution"]["retrieval_hits"] == result["execution"]["qa_hits"] == 1
    assert Counter(calls) == {("add", "a"): 1, ("answer", "a"): 2, ("judge", "a"): 2}


def test_single_in_memory_question_only_requires_hook_for_explicit_audit(tmp_path):
    args = _memory_args(tmp_path, ("a",))
    out = tmp_path / "auto"
    assert run.main([*args, "--output-dir", str(out)]) == 0
    result = json.loads((out / "result.json").read_text())
    assert result["execution"]["completed"] == 1
    assert result["evaluation_protocol"]["artifact_schema"] is None
    assert not (out / "artifacts").exists()
    assert (
        run.main(
            [
                *args,
                "--output-dir",
                str(tmp_path / "strict"),
                "--artifact-dir",
                str(tmp_path / "audit"),
            ]
        )
        == 2
    )
    assert not (tmp_path / "audit").exists()
    strict = tmp_path / "strict"
    assert not (strict / "manifest.json").exists()
    assert not (strict / "checkpoints").exists()
    assert run.main([*args, "--output-dir", str(strict)]) == 0
    assert (strict / "manifest.json").exists()


def test_cleanup_failure_keeps_report(bench, monkeypatch):
    execute, _, _ = bench

    def fail_purge(self):
        raise TimeoutError("secret")

    monkeypatch.setattr("evaluation.longmemeval.harness.EvalHarness.purge_run_data", fail_purge)
    result = execute("first", "--cleanup-after-run", code=1)
    assert result["execution"]["completed"] == 2
    assert result["evaluation_protocol"]["cleanup"] == {
        "requested": True,
        "status": "failed",
        "error_type": "TimeoutError",
    }
    assert "secret" not in json.dumps(result)


@pytest.fixture(name="audit_bench")
def make_audit_bench(bench, backend, monkeypatch):
    from evaluation.longmemeval import harness

    execute, _, _ = bench
    extractor = backend.extractor
    api = harness.assemble_runtime().api

    def build_units(candidates, sources):
        return candidates

    def add(*args, **kwargs):
        build = getattr(extractor, "_build_units")
        return build([SimpleNamespace(id="a")], [])

    def list_units(*args, **kwargs):
        return SimpleNamespace(items=[], count=0)

    monkeypatch.setattr(extractor, "_build_units", build_units, raising=False)
    api.add = add
    api.list = list_units
    return execute


def test_supported_extractor_still_writes_single_question_audit(audit_bench, tmp_path):
    result = audit_bench("auto", "--samples", "0")
    assert result["evaluation_protocol"]["artifact_schema"] == "longmemeval_lossless_evidence_v1"
    root = tmp_path / "auto/artifacts"
    manifest = json.loads((root / "artifact_manifest.json").read_text())
    assert manifest["pre_dedup_memory_unit_count"] == 1
    assert all((root / filename).is_file() for filename in manifest["files"])


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("checkpoint", [True, False])
def test_protect_existing_audit_directory(audit_bench, tmp_path, explicit, checkpoint):
    audit = tmp_path / "next/artifacts"
    options = ["--artifact-dir", str(audit)]
    if not checkpoint:
        options.append("--no-checkpoint")
    audit_bench("next/artifacts", "--samples=1", *options)
    before = {path: path.read_bytes() for path in audit.rglob("*.json")}
    assert json.loads(before[audit / "artifact_manifest.json"])["query_ids"] == ["b"]
    destination = ["--artifact-dir", str(audit)] if explicit else []
    audit_bench("next", "--samples=0", *destination, code=2)
    assert {path: path.read_bytes() for path in audit.rglob("*.json")} == before
    assert not (tmp_path / "next/manifest.json").exists()


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize(
    "filename",
    [
        "artifact_manifest.json",
        "pre_dedup_candidates.json",
        "persisted_memory_units.json",
        "retrieval_audit.json",
        "RETRIEVAL_AUDIT.JSON",
    ],
)
def test_report_cannot_overwrite_audit(audit_bench, tmp_path, filename, explicit):
    audit = tmp_path / ("external" if explicit else "out/artifacts")
    options = ["--artifact-dir", str(audit)] if explicit else []
    audit_bench("out", "--samples=0", "--json", str(audit / filename), *options, code=2)
    assert not (tmp_path / "out/manifest.json").exists()
    assert not (audit / filename).exists()


def test_unrelated_model_project_allows_evaluation(bench, tmp_path):
    execute, _, _ = bench
    project = tmp_path / "models"
    (project / "checkpoints").mkdir(parents=True)
    (project / "manifest.json").write_text('{"model":"local"}')
    result = execute("models/outputs/run-1")
    assert result["execution"]["completed"] == 2


def test_report_cannot_replace_standalone_audit_through_alias(audit_bench, tmp_path):
    audit = tmp_path / "standalone"
    audit_bench("old", "--samples=1", "--artifact-dir", str(audit), "--no-checkpoint")
    alias = tmp_path / "link"
    alias.symlink_to(audit, target_is_directory=True)
    path = alias / "retrieval_audit.json"
    original = path.read_bytes()
    audit_bench("new", "--json", str(path), "--no-checkpoint", code=2)
    assert path.read_bytes() == original


@pytest.mark.parametrize("target", ["manifest.json", "checkpoints/subdirectory", "result.json"])
def test_artifact_directory_cannot_occupy_another_output(audit_bench, tmp_path, target):
    audit_bench("out", "--samples=0", "--artifact-dir", str(tmp_path / "out" / target), code=2)
    assert not (tmp_path / "out").exists()


def test_report_and_audit_may_share_directory_with_distinct_names(tmp_path, audit_bench):
    import hashlib

    out = tmp_path / "out"
    audit_bench("out", "--samples=0", "--artifact-dir", str(out))
    manifest = json.loads((out / "artifact_manifest.json").read_text())
    for name, info in manifest["files"].items():
        assert hashlib.sha256((out / name).read_bytes()).hexdigest() == info["sha256"]


@pytest.mark.parametrize("owner", ["auto", "explicit", "client"])
def test_audit_directory_excludes_competing_report(audit_bench, tmp_path, monkeypatch, owner):
    import hashlib
    import subprocess
    import sys

    directory = tmp_path / ("first/artifacts" if owner == "auto" else "shared")
    name = "client.jsonl" if owner == "client" else "retrieval_audit.json"
    options = ["--artifact-dir", str(directory)] if owner == "explicit" else []
    if owner == "client":
        monkeypatch.setenv("LME_CLIENT_API_AUDIT_PATH", str(directory / name))
    begin = run.CheckpointStore.begin
    results = []

    def compete(store, restored):
        child = subprocess.run(
            [
                sys.executable,
                "-m",
                "evaluation.longmemeval.run",
                "--data",
                str(tmp_path / "data.json"),
                "--config",
                str(tmp_path / "config.yml"),
                "--output-dir",
                str(tmp_path / "other"),
                "--json",
                str(directory / name),
                "--judge-api-key=",
                "--no-checkpoint",
            ],
            env={**run.os.environ, "LME_CLIENT_API_AUDIT_PATH": ""},
            timeout=60,
            capture_output=True,
        )
        results.append((child.returncode, (directory / name).exists()))
        begin(store, restored)

    monkeypatch.setattr(run.CheckpointStore, "begin", compete)
    audit_bench("first", "--samples=0", *options)
    assert results == [(2, False)]
    if owner != "client":
        manifest = json.loads((directory / "artifact_manifest.json").read_text())
        assert (
            hashlib.sha256((directory / name).read_bytes()).hexdigest()
            == manifest["files"][name]["sha256"]
        )


@pytest.mark.parametrize("path", ["old/deep/client.jsonl", "new/result.json", "new/manifest.json"])
def test_direct_client_audit_cannot_touch_source_or_reserved_paths(
    bench, monkeypatch, tmp_path, path
):
    execute, calls, _ = bench
    execute("old")
    monkeypatch.setenv("LME_CLIENT_API_AUDIT_PATH", str(tmp_path / path))
    execute("new", "--judge-model=changed", source="old", code=2)
    assert not calls
    assert not (tmp_path / path).exists()
    assert not (tmp_path / "new").exists()


def test_disabled_judge_does_not_reserve_client_audit(bench, monkeypatch, tmp_path):
    execute, _, _ = bench
    execute("old")
    path = tmp_path / "old/client.jsonl"
    monkeypatch.setenv("LME_CLIENT_API_AUDIT_PATH", str(path))
    execute("new", "--judge-api-key=", source="old")
    assert not path.exists()


@pytest.mark.parametrize("name", [".audit.longmemeval.lock", ".longmemeval.lock"])
def test_report_cannot_replace_audit_lock(audit_bench, tmp_path, name):
    audit_bench(
        "run",
        "--samples=0",
        "--artifact-dir",
        str(tmp_path / "run/audit"),
        "--json",
        str(tmp_path / "run" / name),
        code=2,
    )
    assert not (tmp_path / "run").exists()


def test_client_audit_path_is_frozen_before_execution(bench, monkeypatch, tmp_path):
    import openai

    from evaluation.longmemeval.metrics import llm_judge

    execute, _, _ = bench
    audit = tmp_path / "client/events.jsonl"
    other = tmp_path / "unplanned.jsonl"
    monkeypatch.setenv("LME_CLIENT_API_AUDIT_PATH", str(audit))
    monkeypatch.setattr(run, "openai_chat", llm_judge.openai_chat)
    choice = SimpleNamespace(message=SimpleNamespace(content="yes"), finish_reason="stop")
    response = SimpleNamespace(choices=[choice], usage=None)
    client = SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: response))
    monkeypatch.setattr(openai, "OpenAI", lambda **kw: SimpleNamespace(chat=client))
    reserve = run.reserve_output

    def change_env(run_plan, stack):
        ok = reserve(run_plan, stack)
        monkeypatch.setenv("LME_CLIENT_API_AUDIT_PATH", str(other))
        return ok

    monkeypatch.setattr(run, "reserve_output", change_env)
    execute("first", "--samples=0", "--answer-cutoffs=1")
    assert not other.exists()
    assert [json.loads(row)["category"] for row in audit.read_text().splitlines()] == [
        "answer",
        "judge",
    ]


@pytest.mark.parametrize("damage", ["none", "manifest", "checkpoints"])
def test_recognize_historical_run_ancestor(bench, tmp_path, damage):
    execute, calls, _ = bench
    execute("old")
    old = tmp_path / "old"
    if damage == "manifest":
        (old / "manifest.json").write_text("{")
    elif damage == "checkpoints":
        (old / "checkpoints").rename(tmp_path / "detached")
    execute("old/subdir/new", code=2)
    assert not calls


@pytest.mark.parametrize("options", [[], ["--json=old/result.json"]])
def test_disabled_checkpoints_cannot_overwrite_existing_run(bench, tmp_path, monkeypatch, options):
    monkeypatch.chdir(tmp_path)
    execute, calls, failures = bench
    original = execute("old")
    failures.update(["a", "b"])
    execute("new" if options else "old", "--no-checkpoint", *options, code=2)
    assert not calls
    assert json.loads((tmp_path / "old/result.json").read_text()) == original


@pytest.mark.parametrize("failure", ["blank-b", "bad-b"])
def test_no_checkpoint_keeps_results_on_qa_failure(bench, tmp_path, failure):
    execute, _, failures = bench
    failures.add(failure)
    result = execute("run", "--no-checkpoint", code=1)
    assert result["execution"]["completed"] == 1
    assert result["execution"]["retrieval_completed"] == 2
    assert result["metrics"]["qa_accuracy"]["detail"]["qa_cases"] == 1
    assert [r["query_id"] for r in result["qa_records"]] == ["a"]
    assert [(f["query_id"], f["stage"]) for f in result["failures"]] == [("b", "qa")]
    assert not (tmp_path / "run/checkpoints").exists()


def test_empty_answer_skips_judge_and_retries_only_qa(bench, tmp_path):
    execute, calls, failures = bench
    failures.add("blank-b")
    result = execute("first", code=1)
    assert ("judge", "b") not in calls
    assert result["metrics"]["qa_accuracy"]["value"] == 1
    assert result["failures"][0]["stage"] == "qa"
    assert len(list((tmp_path / "first/checkpoints/qa").glob("*.json"))) == 1
    failures.clear()
    resumed = execute("next", source="first")
    assert resumed["execution"]["retrieval_hits"] == 2
    assert resumed["execution"]["qa_hits"] == 1
    assert Counter(calls) == {("answer", "b"): 2, ("judge", "b"): 2}


def test_unfinished_verdict_is_retried(bench, tmp_path):
    execute, calls, failures = bench
    failures.add("unfinished-b")
    first = execute("first", code=1)
    assert first["failures"][0]["stage"] == "qa"
    assert len(list((tmp_path / "first/checkpoints/qa").glob("*.json"))) == 1
    failures.clear()
    resumed = execute("next", source="first")
    assert resumed["execution"]["retrieval_hits"] == 2
    assert resumed["execution"]["qa_hits"] == 1
    assert Counter(calls) == {("answer", "b"): 2, ("judge", "b"): 2}


@pytest.mark.parametrize(
    "field,value",
    [
        ("model_answer", ""),
        ("model_answer", " \t"),
        ("judge_output", "<judge_thinking>I have no final conclusion yet"),
        ("judge_output", "I have no final conclusion yet"),
    ],
)
def test_invalid_nonprimary_cutoff_is_retried(bench, tmp_path, field, value):
    from evaluation.longmemeval.checkpoint import digest

    execute, calls, _ = bench
    execute("first")
    path = next((tmp_path / "first/checkpoints/qa").glob("*.json"))
    saved = json.loads(path.read_text())
    saved["result"]["cutoffs"]["2"][field] = value
    del saved["checksum"]
    saved["checksum"] = digest(saved)
    path.write_text(json.dumps(saved))
    result = execute("next", source="first")
    assert result["execution"]["qa_hits"] == 1
    assert len(calls) == 4 and all(user == saved["query_id"] for _, user in calls)


def test_audit_save_failure_preserves_retrieval_and_qa(audit_bench, tmp_path):
    conflict = tmp_path / "audit"
    conflict.write_text("occupied")
    result = audit_bench("first", "--samples", "0", "--artifact-dir", str(conflict), code=1)
    assert result["execution"]["retrieval_completed"] == 1
    assert result["execution"]["qa_completed"] == 1
    assert result["execution"]["save_failures"] == 1
    assert [failure["stage"] for failure in result["failures"]] == ["save_artifact"]
    assert conflict.read_text() == "occupied"
    resumed = audit_bench("next", "--samples", "0", source="first")
    assert resumed["execution"]["retrieval_hits"] == resumed["execution"]["qa_hits"] == 1


def test_default_scope_uses_one_generated_identity(bench):
    execute, _, _ = bench
    protocol = execute("first")["evaluation_protocol"]
    assert protocol["scope_org"] == "longmemeval-0804-" + protocol["run_id"]


def test_old_dataset_name_requires_explicit_path(tmp_path):
    from evaluation.longmemeval import adapter

    current = str(tmp_path / "longmemeval_oracle.json")
    old = tmp_path / "longmemeval_s_cleaned.json"
    old.write_text("[]")
    with pytest.raises(FileNotFoundError):
        adapter.LongMemEvalDataset(current)
    assert not adapter.LongMemEvalDataset(str(old)).queries()


def test_manifest_exists_before_first_write_even_if_ingest_fails(bench, tmp_path, monkeypatch):
    from evaluation.longmemeval import harness

    execute, _, _ = bench
    manifest = tmp_path / "first/manifest.json"
    observed = []

    def add(*args, **kwargs):
        observed.append(manifest.is_file())
        raise TimeoutError

    monkeypatch.setattr(harness.assemble_runtime().api, "add", add)
    execute("first", code=1)
    assert observed == [True, True]


def test_question_ids_preserve_order_without_reloading_data(tmp_path, monkeypatch):
    args = _memory_args(tmp_path, ("a", "b", "c"))
    original = Path.open
    reads = []

    def track_open(path, *args, **kwargs):
        if path == tmp_path / "data.json":
            reads.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", track_open)
    out = tmp_path / "named"
    ids = ["--question-id=c", "--question-id=a", "--question-id=c"]
    assert run.main([*args, "--output-dir", str(out), *ids]) == 0
    result = json.loads((out / "result.json").read_text())
    assert [case["query_id"] for case in result["cases"]] == ["c", "a"]
    assert len(reads) == 1


def test_question_id_selection_cannot_be_silently_truncated(tmp_path):
    args = _memory_args(tmp_path, ("a", "b"))
    out = tmp_path / "limited"
    ids = ["--question-id=b", "--question-id=a"]
    assert run.main([*args, "--output-dir", str(out), "--max-questions=1", *ids]) == 2
    assert not (out / "manifest.json").exists()


def test_duplicate_cutoffs_share_one_qa_identity(bench):
    execute, calls, _ = bench
    execute("first", "--answer-cutoffs=1,2,1")
    result = execute("second", source="first")
    assert result["execution"]["qa_hits"] == 2
    assert not calls


@pytest.mark.parametrize("pipeline", ["recall_get_rank", "recall_and_get_rank", "retrieve"])
def test_in_memory_retrieval_pipelines(tmp_path, pipeline):
    args = _memory_args(tmp_path, ("a", "b"))
    (tmp_path / "config.yml").write_text(
        "store_manager:\n"
        "  default:\n"
        "    target: composite\n"
        "    params:\n"
        "      domain_stores:\n"
        "        default:\n"
        f"          preferred_retrieval_pipeline: {pipeline}\n"
    )

    def execute(name, *options):
        out = tmp_path / name
        assert run.main([*args, "--output-dir", str(out), *options]) == 0
        result = json.loads((out / "result.json").read_text())
        assert [case["query_id"] for case in result["cases"]] == ["a", "b"]
        return result

    concurrent = execute("concurrent", "--concurrency=2")
    checkpoint = next((tmp_path / "concurrent/checkpoints/retrieval").glob("*.json"))
    trajectory = json.loads(checkpoint.read_text())["result"]["trajectory"]
    assert {step["detail"]["pipeline"] for step in trajectory if step["stage"] == "recall"} == {
        pipeline
    }
    serial = execute("serial")
    assert serial["metrics"]["storage_recall_wall_ms.avg"]["detail"]["count"] == 2
    for case in serial["cases"]:
        assert 0 < case["storage_recall_wall_ms"] <= case["memory_retrieval_e2e_wall_ms"]
    resumed = execute("resumed", "--resume-from", str(tmp_path / "serial"))
    assert resumed["execution"]["retrieval_hits"] == 2
    for result in (concurrent, resumed):
        assert "storage_recall_wall_ms.avg" not in result["metrics"]
        assert all("storage_recall_wall_ms" not in case for case in result["cases"])


@pytest.mark.parametrize("reason", ["no_retriever", "no_call", "multiple", "unsupported"])
def test_missing_recall_observation_preserves_results(bench, backend, monkeypatch, reason):
    from evaluation.longmemeval import harness

    execute, calls, _ = bench
    api = harness.assemble_runtime().api
    if reason == "no_retriever":
        monkeypatch.setattr(backend.engine, "_retriever", None)
    elif reason == "no_call":
        # 公开 search 仍使用原有存储，当前计时探针不会收到内部调用。
        monkeypatch.setattr(backend.retriever, "storage", SimpleNamespace(recall=lambda: None))
    elif reason == "multiple":
        search = api.search

        def multi_search(*args, **kwargs):
            search(*args, **kwargs)
            return search(*args, **kwargs)

        monkeypatch.setattr(api, "search", multi_search)
    else:

        def unsupported():
            raise RuntimeError("no pipeline information")

        monkeypatch.setattr(
            backend.retriever.storage, "preferred_retrieval_pipeline", unsupported, raising=False
        )
    serial = execute("serial")
    assert serial["execution"]["qa_completed"] == 2
    assert serial["metrics"]["memory_retrieval_e2e_wall_ms.avg"]["detail"]["count"] == 2
    assert "storage_recall_wall_ms.avg" not in serial["metrics"]
    assert all("storage_recall_wall_ms" not in case for case in serial["cases"])
    resumed = execute("resumed", source="serial")
    assert resumed["execution"]["retrieval_hits"] == resumed["execution"]["qa_hits"] == 2
    assert not calls
