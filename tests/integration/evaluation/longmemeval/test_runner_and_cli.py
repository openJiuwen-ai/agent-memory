# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Python Runner、目录/锁保护、清理边界与代理入口回归。"""

import json
import subprocess
import sys
from contextlib import closing
from io import BytesIO
from types import SimpleNamespace

import pytest

from evaluation import __main__ as eval_main
from evaluation.locomo import entry as locomo_entry
from evaluation.longmemeval import entry, run, runtime
from evaluation.longmemeval.adapter import LongMemEvalDataset
from evaluation.longmemeval.checkpoint import CheckpointStore, digest
from evaluation.longmemeval.metrics import build_metric_suite, qa_accuracy
from evaluation.longmemeval.metrics.llm_judge import LLMJudge, OpenAIChat
from evaluation.longmemeval.plan import OUTPUT_LOCK
from evaluation.longmemeval.report import to_json
from evaluation.longmemeval.runner import Runner
from evaluation.longmemeval.runtime.file_lock import try_lock
from evaluation.longmemeval.types import RunOptions, RunScope
from jiuwen_memory.common.type_def import MEMORY_KEY_PREFIX
from jiuwen_memory.config.config import Config
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
from tests.integration.evaluation.longmemeval.fixtures import cli_args, run_cli

pytestmark = pytest.mark.integration


def _store(output, source=None, retrieval="r"):
    return CheckpointStore(
        output,
        source,
        run_id=output.name,
        scope_org="org",
        query_ids=["a", "b"],
        retrieval=retrieval,
        qa="q",
    )


def test_python_runner_sqlite_resume_and_directory_lock(tmp_path):
    cli_args(tmp_path, "ab")
    dataset = LongMemEvalDataset(str(tmp_path / "data.json"), infer=False)
    database = str(tmp_path / "memory.db")
    sqlite_cfg = {"target": "sqlite", "params": {"db_path": database, "fixed_path": True}}
    config = Config.from_dict({"kv_store": {"default": sqlite_cfg}})
    first, second = tmp_path / "first", tmp_path / "second"
    lock_states = []

    def judge(*_):
        with (first / OUTPUT_LOCK).open("a+") as handle:
            lock_states.append(try_lock(handle))
        return 1.0

    runner = Runner([qa_accuracy(judge)])
    assert runner.run(dataset, config, options=RunOptions(checkpoint=_store(first))).n_queries == 2
    assert lock_states == [False, False]
    with (first / OUTPUT_LOCK).open("a+") as handle:
        assert try_lock(handle)

    (first / "checkpoints/retrieval" / f"{digest('b')}.json").unlink()
    result = Runner([]).run(dataset, config, options=RunOptions(checkpoint=_store(second, first)))
    assert result.state.retrieval_hits == {"a"}
    old = json.loads((first / "manifest.json").read_text())["scope_org"]
    new = json.loads((second / "manifest.json").read_text())["scope_org"]
    assert old != new
    with closing(SQLiteKVStore(database)) as kv:
        counts = {(s.org, s.user): len(kv.scan(s, MEMORY_KEY_PREFIX)) for s in kv.scopes()}
    assert counts == {(old, "a"): 1, (old, "b"): 1, (new, "b"): 1}


def test_python_runner_resume_qa_and_failure_reporting(tmp_path):
    cli_args(tmp_path, "ab")
    calls = []

    class Judge:
        checkpoint_id = "offline"

        @staticmethod
        def evaluate(query, expected, contents, meta):
            calls.append(meta["query_id"])
            return {"query_id": meta["query_id"], "cutoffs": {"1": {"score": 1}}}

    runner = Runner(build_metric_suite(concurrency=2, judge=Judge()))
    dataset = LongMemEvalDataset(
        str(tmp_path / "data.json"), answer_cutoff=1, answer_cutoffs=[1]
    )
    first = runner.run(
        dataset, concurrency=2, options=RunOptions(checkpoint=_store(tmp_path / "first"))
    )
    second = runner.run(
        dataset,
        concurrency=2,
        options=RunOptions(checkpoint=_store(tmp_path / "second", tmp_path / "first")),
    )
    assert sorted(calls) == ["a", "b"]
    report = to_json(second)
    assert report["execution"]["retrieval_hits"] == report["execution"]["qa_hits"] == 2
    assert "memory_retrieval_e2e_wall_ms.avg" not in report["metrics"]
    assert first.summary()["completed"] == 2


def test_python_runner_empty_run_clears_judge_records_and_protects_dir(bench, tmp_path):
    _, calls, failures = bench
    judge = LLMJudge(chat=lambda *_: '{"label": "CORRECT"}')
    runner = Runner([qa_accuracy(judge)])
    dataset = LongMemEvalDataset(str(tmp_path / "data.json"), samples=[0, 1])
    first = tmp_path / "first"
    first_result = runner.run(dataset, options=RunOptions(checkpoint=_store(first)))
    assert first_result.summary()["qa_completed"] == 2
    assert len(judge.records) == 2

    calls.clear()
    with pytest.raises(ValueError):
        runner.run(
            dataset, options=RunOptions(checkpoint=_store(first, first, retrieval="changed"))
        )
    assert not calls

    # 兼容原有 artifact_dir 位置与关键字参数，且参数不合法时不得先建目录写 manifest。
    rejected = tmp_path / "rejected"
    with pytest.raises(ValueError, match="artifact-dir"):
        runner.run(
            dataset, None, 1, tmp_path / "audit", options=RunOptions(checkpoint=_store(rejected))
        )
    assert not rejected.exists()
    single = LongMemEvalDataset(str(tmp_path / "data.json"), samples=[0])
    assert runner.run(single, artifact_dir=None).n_queries == 1

    failures.update({"a", "b"})
    empty = runner.run(dataset)
    assert empty.n_queries == empty.summary()["qa_completed"] == 0
    assert judge.records == []


def test_cleanup_namespace_isolation_and_failure_keeps_report(tmp_path, bench, monkeypatch):
    dataset = LongMemEvalDataset(str(tmp_path / "data.json"), samples=[0])
    namespace = RunScope()
    runner = Runner([])
    runner.run(dataset, options=RunOptions(namespace=namespace))
    with pytest.raises(ValueError, match="新的运行空间"):
        runner.run(dataset, options=RunOptions(namespace=namespace, cleanup_after_run=True))

    execute, _, _ = bench

    def fail_purge(self):
        raise TimeoutError("secret")

    monkeypatch.setattr("evaluation.longmemeval.harness.EvalHarness.purge_run_data", fail_purge)
    result = execute("cleanup-fail", "--cleanup-after-run", code=1)
    assert result["execution"]["status"] == "partial"
    assert result["evaluation_protocol"]["cleanup"] == {
        "requested": True,
        "status": "failed",
        "error_type": "TimeoutError",
    }
    assert "secret" not in json.dumps(result)


@pytest.mark.parametrize("kind", ["file", "dangling_symlink", "partial_artifact"])
def test_artifact_dir_rejects_file_or_dangling_symlink(audit_bench, tmp_path, kind):
    target = tmp_path / "bad-audit"
    if kind == "file":
        target.write_text("occupied")
    elif kind == "dangling_symlink":
        target.symlink_to(tmp_path / "missing")
    else:
        target.mkdir()
        (target / "pre_dedup_candidates.json").write_text("{}")
    audit_bench("first", "--samples=0", "--artifact-dir", str(target), code=2)
    assert not (tmp_path / "first").exists()


def test_output_directory_protection_and_concurrent_lock(tmp_path, bench, monkeypatch):
    execute, _, _ = bench
    execute("old")
    old = tmp_path / "old"
    report = (old / "result.json").read_bytes()
    for dest in ("old", "old/nested"):
        execute(dest, "--no-checkpoint", code=2)
    execute("new", "--json", str(old / "result.json"), "--no-checkpoint", code=2)
    execute("new", "--json", str(old / "extra.json"), "--no-checkpoint", code=2)
    execute("new", "--json", str(tmp_path / "new/manifest.json"), code=2)
    execute(
        "new", "--samples=0", "--artifact-dir", str(tmp_path / "new/checkpoints/retrieval"), code=2
    )
    assert not (tmp_path / "new").exists()
    assert not (old / "extra.json").exists()
    assert (old / "result.json").read_bytes() == report

    for bad_audit in (old / "audit.jsonl", tmp_path / "new/manifest.json", tmp_path):
        monkeypatch.setenv("LME_CLIENT_API_AUDIT_PATH", str(bad_audit))
        execute("new", code=2)
    monkeypatch.delenv("LME_CLIENT_API_AUDIT_PATH", raising=False)
    assert not (tmp_path / "new").exists()

    # 父级为普通文件时，--json 与 --artifact-dir 均应在执行前返回 2。
    reports_file = tmp_path / "reports"
    reports_file.write_text("not a dir")
    execute("new", "--samples=0", "--json", str(reports_file / "run.json"), code=2)
    execute("new", "--samples=0", "--artifact-dir", str(reports_file / "audit"), code=2)
    assert not (tmp_path / "new").exists()

    # 关闭断点 + 自定义 --json 后，同一输出目录第二轮仍被拒绝。
    args = [*cli_args(tmp_path, "a", answer=""), "--judge-api-key=", "--no-checkpoint"]
    custom = tmp_path / "custom-out"
    assert run.main([*args, f"--output-dir={custom}", f"--json={tmp_path / 'r1.json'}"]) == 0
    assert run.main([*args, f"--output-dir={custom}", f"--json={tmp_path / 'r2.json'}"]) == 2
    assert not (tmp_path / "r2.json").exists()

    args = [*cli_args(tmp_path, "a", answer=""), "--judge-api-key="]
    shared = tmp_path / "locked"
    start = run.Runner.run
    seen = []

    def race(runner_self, *pos, **kw):
        child = subprocess.run(
            [sys.executable, "-m", "evaluation.longmemeval.run", *args, f"--output-dir={shared}"],
            timeout=60,
            capture_output=True,
        )
        seen.append(child.returncode)
        return start(runner_self, *pos, **kw)

    monkeypatch.setattr(run.Runner, "run", race)
    assert run_cli(args, shared)["execution"]["completed"] == 1
    assert seen == [2]


def test_proxy_entry_validation_health_and_effective_params(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(entry.os, "environ", entry.os.environ.copy())
    monkeypatch.setenv("LONGMEMEVAL_QA_PROXY_PORT", "18939")
    monkeypatch.setenv("LONGMEMEVAL_EXTRACT_PROXY_PORT", "18938")
    monkeypatch.setenv("LONGMEMEVAL_EMBED_PROXY_PORT", "18937")
    monkeypatch.setattr(entry, "require_env", lambda *names: dict.fromkeys(names, "stub"))
    monkeypatch.setattr(entry, "_stop", lambda process: None)
    cli_args(tmp_path, "a")

    for bad_cfg in (
        "embedder: {default: bogus}",
        "classifier: {default: {target: llm, params: {llm: {target: bogus}}}}",
        "extractor: {default: {target: dynamic_llm, params: {fallback: {target: bogus}}}}",
    ):
        (tmp_path / "config.yml").write_text(bad_cfg)
        monkeypatch.setattr(entry.subprocess, "Popen", lambda *a, **kw: pytest.fail("不应启动代理"))
        assert entry.main(["--config=config.yml", "--data=data.json", "--output-dir=bad"]) == 2
        assert not (tmp_path / "bad").exists()

    (tmp_path / "config.yml").write_text("memory_api: {}")
    instances = []

    def spawn(command, *, env, **kwargs):
        instances.append(env.get("LONGMEMEVAL_PROXY_INSTANCE_ID"))
        return SimpleNamespace(poll=lambda: None)

    def health(url, *, timeout):
        port = int(url.split(":")[-1].split("/")[0])
        payload = {"instance_id": instances[port - 18937]}
        response = BytesIO(json.dumps(payload).encode())
        response.status = 200
        return response

    calls = []
    monkeypatch.setattr(entry.subprocess, "Popen", spawn)
    monkeypatch.setattr(runtime, "_open_local", health)

    def fake_chat(url, model, key, opts):
        def respond(*args):
            calls.append((url, model))
            return "ok" if opts.audit_category == "answer" else "yes"

        return OpenAIChat(respond, close=lambda: None)

    monkeypatch.setattr(run, "openai_chat", fake_chat)
    argv = ["--config=config.yml", "--data=data.json", "--output-dir=ok", "--answer-cutoffs=50"]
    assert entry.main(argv) == 0
    assert calls == [("http://127.0.0.1:18939/v1", "stub")] * 2
    assert len(set(instances)) == 3


@pytest.mark.parametrize("benchmark", ["longmemeval", "locomo"])
def test_smoke_config_compatibility(monkeypatch, benchmark):
    def check(args):
        for key, rel in [
            ("--data", f"datasets/{benchmark}/{benchmark}_mini.json"),
            ("--config", f"{benchmark}/config.yml"),
        ]:
            path = entry.EVALUATION_DIR / rel
            assert args[args.index(key) + 1] == str(path)
            assert path.is_file()
        return 0

    monkeypatch.setattr(entry.os, "environ", entry.os.environ.copy())
    monkeypatch.setattr(entry if benchmark == "longmemeval" else locomo_entry, "main", check)
    config = entry.EVALUATION_DIR / "configs/e2e_smoke.yml"
    assert eval_main.main(["--config", str(config), "--benchmark", benchmark]) == 0
