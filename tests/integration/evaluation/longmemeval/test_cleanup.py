# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""跨轮保留内存，验证真实 CLI 续跑时的清理边界。"""

import json
from types import SimpleNamespace

import pytest

from evaluation.longmemeval import run

pytestmark = pytest.mark.integration


@pytest.fixture
def cleanup_bench(tmp_path, monkeypatch):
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
                for user in ("a", "b")
            ]
        )
    )
    config = tmp_path / "config.yml"
    config.write_text("memory_api: {}")
    units = {}
    calls = []

    def add(text, scope, **kwargs):
        key = (scope.org, scope.user)
        calls.append(("add", key))
        units[key] = [SimpleNamespace(id=scope.user)]
        return units[key]

    def list_units(scope, **kwargs):
        key = (scope.org, scope.user)
        calls.append(("list", key))
        items = units.get(key, [])
        return SimpleNamespace(items=items, count=len(items))

    def delete(selector, **kwargs):
        key = (selector.scope.org, selector.scope.user)
        calls.append(("delete", key))
        return units.pop(key)

    def assemble(**kwargs):
        calls.append(("assemble", None))
        api = SimpleNamespace(
            _engine=SimpleNamespace(_kv=SimpleNamespace(scan=lambda *a, **kw: [])),
            add=add,
            search=lambda *a, **kw: SimpleNamespace(items=[], errors=[], trajectory=[]),
            list=list_units,
            delete=delete,
        )
        return SimpleNamespace(api=api, close=lambda: None)

    monkeypatch.setattr("evaluation.longmemeval.harness.assemble_runtime", assemble)

    def execute(name, run_id, source=None, cleanup=False):
        calls.clear()
        out = tmp_path / name
        argv = [
            "--data",
            str(data),
            "--config",
            str(config),
            "--output-dir",
            str(out),
            "--run-id",
            run_id,
            "--max-questions",
            "0",
            "--concurrency",
            "2",
            "--judge-api-key",
            "",
        ]
        if source:
            argv.extend(["--resume-from", str(tmp_path / source)])
        if cleanup:
            argv.append("--cleanup-after-run")
        assert run.main(argv) == 0
        return json.loads((out / "result.json").read_text())

    return execute, units, calls


@pytest.mark.parametrize("damaged_manifest", [False, True])
@pytest.mark.parametrize("partial", [False, True])
def test_resume_cleanup_never_touches_historical_scopes(
    cleanup_bench, tmp_path, damaged_manifest, partial
):
    execute, units, calls = cleanup_bench
    first = execute("first", "A")
    historical = units.copy()
    assert len(historical) == 2
    if damaged_manifest:
        source = "first"
        (tmp_path / source / "manifest.json").write_text("{")
    else:
        source = "second"
        execute(source, "B", source="first")
    if partial:
        for path in (tmp_path / source / "checkpoints/retrieval").glob("*.json"):
            if json.loads(path.read_text())["query_id"] == "b":
                path.write_text("{}")

    result = execute("resumed", "A", source=source, cleanup=True)
    assert result["execution"]["retrieval_hits"] == (1 if partial else 2)
    assert units == historical
    org = result["evaluation_protocol"]["scope_org"]
    # 显式标签可重复，恢复结果归属原空间，只有重新摄入的题目属于本轮。
    original_org = first["evaluation_protocol"]["scope_org"]
    assert org != original_org
    assert result["evaluation_protocol"]["run_id"] == first["evaluation_protocol"]["run_id"]
    sources = {case["query_id"]: case["source_scope_org"] for case in result["cases"]}
    assert sources == {"a": original_org, "b": org if partial else original_org}
    cleanup = result["evaluation_protocol"]["cleanup"]
    assert cleanup["scopes"] == cleanup["memory_units"] == int(partial)
    if partial:
        assert cleanup["status"] == "purged"
        assert calls.count(("assemble", None)) == 1
        for method in ("add", "list", "delete"):
            assert {key for action, key in calls if action == method} == {(org, "b")}
    else:
        assert cleanup["status"] == "skipped"
        assert calls == []
