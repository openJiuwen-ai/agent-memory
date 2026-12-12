# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""代理入口的路径保护、请求参数与 QA 断点身份。"""

import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from evaluation.longmemeval import entry

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "args",
    [
        ["--output-dir", "old", "--resume-from", "old"],
        ["--output-dir", "old", "--resume-from=old"],
        ["--output-dir", "old/new", "--resume-from=old"],
        ["--output-dir", "old", "--resume-from", "other", "--resume-from", "old"],
        ["--output-dir", "new", "--output-dir=old", "--resume-from=old"],
        ["--output-dir", "new", "--resume-from=old", "--json=old/result.json"],
        ["--output-dir", "old", "--no-checkpoint"],
    ],
)
def test_conflicting_paths_rejected_before_proxy_start(tmp_path, monkeypatch, args):
    monkeypatch.chdir(tmp_path)
    for name in ("old", "other"):
        (tmp_path / name / "checkpoints").mkdir(parents=True)
    log = tmp_path / "old/embed_proxy.log"
    log.write_text("historical log")
    (tmp_path / "config.yml").write_text("memory_api: {}")
    (tmp_path / "data.json").write_text('[{"question_id":"a","question":"q"}]')

    def unexpected_proxy(*args, **kwargs):
        assert log.read_text() == "historical log"
        pytest.fail("启动代理前应先拒绝冲突路径")

    monkeypatch.setattr(entry, "require_env", lambda *names: dict.fromkeys(names, "stub"))
    monkeypatch.setattr(entry.subprocess, "Popen", unexpected_proxy)
    assert entry.main(["--config", "config.yml", "--data", "data.json", *args]) == 2
    assert log.read_text() == "historical log"
    assert not (tmp_path / "new").exists()
    assert not (tmp_path / "old/new").exists()


@pytest.fixture(name="proxy_env")
def make_proxy_env(tmp_path, monkeypatch):
    from evaluation.longmemeval import run

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(entry.os, "environ", entry.os.environ.copy())
    monkeypatch.setenv("LONGMEMEVAL_QA_PROXY_PORT", "18939")
    monkeypatch.setenv("LONGMEMEVAL_EXTRACT_PROXY_PORT", "18938")
    monkeypatch.setenv("LONGMEMEVAL_EMBED_PROXY_PORT", "18937")
    monkeypatch.setenv("LONGMEMEVAL_LOCAL_TOKEN", "local-test")
    monkeypatch.setenv("JUDGE_MODEL", "must-not-use-before-proxy")
    upstream = {"LONGMEMEVAL_CHAT_MODEL": "stub"}
    monkeypatch.setattr(
        entry, "require_env", lambda *names: dict.fromkeys(names, "stub") | upstream
    )
    monkeypatch.setattr(entry, "_stop", lambda process: None)
    (tmp_path / "config.yml").write_text("memory_api: {}")
    (tmp_path / "data.json").write_text(
        '[{"question_id":"a","question":"q","answer":"ok","haystack_sessions":'
        '[[{"role":"user","content":"ok"}]],"haystack_session_ids":["s"],'
        '"answer_session_ids":["s"],"haystack_dates":["2023/04/01 (Sat) 12:00"]}]'
    )
    calls = []

    def chat(url, model, key, options):
        def respond(*args):
            calls.append((url, model, key))
            return "ok" if options.audit_category == "answer" else "yes"

        return respond

    monkeypatch.setattr(run, "openai_chat", chat)
    return calls, upstream


@pytest.fixture(name="proxy_bench")
def make_proxy_bench(tmp_path, monkeypatch, proxy_env):
    calls, upstream = proxy_env
    monkeypatch.setattr(entry, "_wait_ready", lambda *a: None)
    monkeypatch.setattr(
        entry.subprocess, "Popen", lambda *a, **kw: SimpleNamespace(poll=lambda: None)
    )

    def execute(label, *options, source=None):
        calls.clear()
        args = [
            "--config=config.yml",
            "--data=data.json",
            f"--run-id={label}",
            "--output-root=outputs",
            "--answer-cutoffs=50",
            *options,
        ]
        if source:
            args.append(f"--resume-from=outputs/{source}")
        assert entry.main(args) == 0
        out = tmp_path / "outputs" / label
        assert (out / "embed_proxy.log").exists()
        assert (out / "manifest.json").exists()
        return json.loads((out / "result.json").read_text())

    return execute, calls, upstream


@pytest.mark.parametrize("failure", ["spawn", "occupied", "exited", "late_exit", None])
@pytest.mark.usefixtures("proxy_env")
def test_proxy_health_must_match_live_child(monkeypatch, tmp_path, failure):
    instances = []
    exited = False

    def start(command, *, env, **kwargs):
        instances.append(env.get("LONGMEMEVAL_PROXY_INSTANCE_ID"))
        if failure == "spawn":
            raise OSError("cannot start")
        exit_after_next_start = failure == "late_exit" and len(instances) == 1

        def poll():
            if exited or (exit_after_next_start and len(instances) > 1):
                return 1
            return None

        return SimpleNamespace(poll=poll)

    def health(url, timeout):
        nonlocal exited
        exited = failure == "exited"
        identity = "previous" if failure == "occupied" else instances[-1]
        response = BytesIO(json.dumps({"instance_id": identity}).encode())
        response.status = 200
        return response

    monkeypatch.setattr(entry.subprocess, "Popen", start)
    monkeypatch.setattr(entry.urllib.request, "urlopen", health)
    code = entry.main(["--config=config.yml", "--data=data.json", "--output-dir=out"])
    if failure:
        assert code == 1
        assert len(instances) == (3 if failure == "late_exit" else 1)
        assert not (tmp_path / "out/manifest.json").exists()
    else:
        assert code == 0
        assert all(instances) and len(set(instances)) == 3


def test_proxy_uses_parsed_paths_and_local_judge_defaults(proxy_bench):
    execute, calls, _ = proxy_bench
    result = execute("label")
    assert calls == [("http://127.0.0.1:18939/v1", "stub", "local-test")] * 2
    assert result["evaluation_protocol"]["judge_model"] == "stub"
    assert result["execution"]["qa_completed"] == 1


def test_proxy_client_audit_is_local_to_the_plan(proxy_bench, monkeypatch, tmp_path):
    from evaluation.longmemeval import run

    execute, _, _ = proxy_bench
    paths = []
    chat = run.openai_chat

    def observe(url, model, key, options):
        paths.append(options.audit_path)
        return chat(url, model, key, options)

    monkeypatch.setattr(run, "openai_chat", observe)
    monkeypatch.setenv("LME_CLIENT_API_AUDIT_PATH", "direct.jsonl")
    execute("first")
    assert paths == [tmp_path / "outputs/first/client_api_audit.jsonl"] * 2
    assert entry.os.environ["LME_CLIENT_API_AUDIT_PATH"] == "direct.jsonl"


def test_disabled_proxy_judge_has_no_client_audit(proxy_bench):
    from evaluation.longmemeval import run

    args = ["--config=config.yml", "--data=data.json", "--judge-base-url="]
    plan = run.prepare_run(args, with_proxies=True)
    assert plan is not None and plan.client_audit is None


@pytest.mark.parametrize("referenced", [True, False])
def test_embedding_dimension_controls_resume(proxy_bench, monkeypatch, tmp_path, referenced):
    execute, calls, _ = proxy_bench
    if referenced:
        (tmp_path / "config.yml").write_text(
            'memory_api:\n  globals:\n    embedder_base_url: "${EMBED_BASE_URL}"\n'
        )
    dimensions = []

    def start(command, **kwargs):
        if "--dimension" in command:
            dimensions.append(command[command.index("--dimension") + 1])
        return SimpleNamespace(poll=lambda: None)

    monkeypatch.setattr(entry.subprocess, "Popen", start)
    monkeypatch.setenv("LONGMEMEVAL_EMBED_DIMENSION", "1024")
    execute("first")
    monkeypatch.setenv("LONGMEMEVAL_EMBED_DIMENSION", "768")
    result = execute("next", source="first")
    assert dimensions == ["1024", "768"]
    assert result["execution"]["retrieval_hits"] == int(not referenced)
    assert result["execution"]["qa_hits"] == int(not referenced)
    assert len(calls) == (2 if referenced else 0)


@pytest.mark.parametrize("dimension", ["invalid", "0"])
def test_invalid_embedding_dimension_rejected_before_start(
    proxy_bench, monkeypatch, tmp_path, dimension
):
    monkeypatch.setenv("LONGMEMEVAL_EMBED_DIMENSION", dimension)
    assert entry.main(["--config=config.yml", "--data=data.json", "--output-dir=out"]) == 2
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "filename", ["artifacts/retrieval_audit.json", "embed_proxy.log", "client_api_audit.jsonl"]
)
def test_proxy_rejects_overlapping_outputs_before_start(
    proxy_bench, monkeypatch, tmp_path, filename
):
    monkeypatch.setattr(entry, "_start_proxy", lambda *a: pytest.fail("启动了代理"))
    args = ["--data=data.json", "--config=config.yml", "--output-dir=out"]
    assert entry.main([*args, f"--json=out/{filename}"]) == 2
    assert not (tmp_path / "out").exists()


def test_output_reserved_before_opening_proxy_logs(proxy_bench, monkeypatch, tmp_path):
    execute, _, _ = proxy_bench
    output = tmp_path / "outputs/first"
    log = output / "embed_proxy.log"
    original_open = Path.open
    conflicts = []

    def compete(path, mode="r", *args, **kwargs):
        if path == log and mode == "w":
            argv = ["--config=config.yml", "--data=data.json", "--no-checkpoint"]
            with monkeypatch.context() as patch:
                patch.setattr(Path, "open", original_open)
                patch.setattr(entry.subprocess, "Popen", lambda *a, **kw: pytest.fail("启动了代理"))
                log.write_text("owner")
                conflicts.append(entry.main([*argv, f"--output-dir={output}"]))
                conflicts.append(entry.main([*argv, "--output-dir=other", f"--json={log}"]))
                assert log.read_text() == "owner"
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", compete)
    execute("first")
    assert conflicts == [2, 2]


@pytest.mark.parametrize(
    "change, hit",
    [
        ("model", False),
        ("answer_cap", False),
        ("judge_cap", False),
        ("port", True),
        ("nonbinding_cap", True),
        ("direct", True),
    ],
)
def test_proxy_resume_uses_effective_qa_parameters(proxy_bench, monkeypatch, change, hit):
    execute, calls, upstream = proxy_bench
    monkeypatch.setenv("LONGMEMEVAL_ANSWER_MAX_TOKENS", "8192")
    answer, judge = (1024, 8192) if change == "judge_cap" else (8192, 1024)
    options = [
        "--judge-model=client",
        f"--answer-max-tokens={answer}",
        f"--judge-max-tokens={judge}",
    ]
    if change == "direct":
        options.append("--judge-base-url=http://example.org:18939/v1")
    execute("first", *options)
    if change in ("model", "direct"):
        upstream["LONGMEMEVAL_CHAT_MODEL"] = "changed"
    if change in ("answer_cap", "judge_cap", "direct"):
        monkeypatch.setenv("LONGMEMEVAL_ANSWER_MAX_TOKENS", "2048")
    if change == "nonbinding_cap":
        monkeypatch.setenv("LONGMEMEVAL_ANSWER_MAX_TOKENS", "16384")
    if change == "port":
        monkeypatch.setenv("LONGMEMEVAL_QA_PROXY_PORT", "18949")
    result = execute("next", *options, source="first")
    assert result["execution"]["retrieval_hits"] == 1
    assert result["execution"]["qa_hits"] == int(hit)
    assert len(calls) == (0 if hit else 2)


@pytest.mark.parametrize(
    "base", ["localhost", "http://LOCALHOST", "http://127.0.0.1", "http://[::1]"]
)
def test_qa_loopback_alias_respects_proxy_limit(proxy_bench, monkeypatch, base):
    execute, calls, _ = proxy_bench
    options = [f"--judge-base-url={base}:18939/v1/", "--answer-max-tokens=8192"]
    monkeypatch.setenv("LONGMEMEVAL_ANSWER_MAX_TOKENS", "8192")
    execute("first", *options)
    monkeypatch.setenv("LONGMEMEVAL_ANSWER_MAX_TOKENS", "2048")
    result = execute("capped", *options, source="first")
    assert result["execution"]["retrieval_hits"] == 1
    assert result["execution"]["qa_hits"] == 0
    assert result["evaluation_protocol"]["answer_max_tokens"] == 2048
    assert len(calls) == 2
    same = execute("default", "--answer-max-tokens=8192", source="capped")
    assert same["execution"]["qa_hits"] == 1
    assert not calls


@pytest.mark.parametrize("limit", [1024, 8192])
def test_extract_proxy_and_qa_never_share_answers(proxy_bench, monkeypatch, limit):
    execute, calls, _ = proxy_bench
    monkeypatch.setenv("LONGMEMEVAL_ANSWER_MAX_TOKENS", "8192")
    options = [f"--answer-max-tokens={limit}", "--judge-max-tokens=1024"]
    execute("qa", *options)
    result = execute("extract", *options, "--judge-base-url=http://127.0.0.1:18938/v1", source="qa")
    assert result["execution"]["retrieval_hits"] == 1
    assert result["execution"]["qa_hits"] == 0
    assert len(calls) == 2
    protocol = result["evaluation_protocol"]
    assert protocol["disable_thinking_injection"] is True
    assert protocol["answer_max_tokens"] == min(limit, 4096)
    same = execute(
        "alias", *options, "--judge-base-url=http://localhost:18938/v1/", source="extract"
    )
    assert same["execution"]["qa_hits"] == 1
    assert not calls


@pytest.mark.parametrize(
    "first_url, next_url, next_cap, hit",
    [
        ("${API_BASE}", "${JUDGE_BASE_URL}", "8192", False),
        ("${API_BASE}", "https://example.org/v1", "8192", False),
        ("${API_BASE}", "http://localhost:18948/v1/", "8192", True),
        ("${JUDGE_BASE_URL}", "${JUDGE_BASE_URL}", "4096", False),
        ("${API_BASE}", "${API_BASE}", "4096", True),
    ],
)
def test_retrieval_matches_only_effective_memory_proxy(
    proxy_bench, monkeypatch, tmp_path, first_url, next_url, next_cap, hit
):
    from evaluation.longmemeval import harness
    from jiuwen_memory.config.config import Config

    execute, calls, upstream = proxy_bench
    upstream["LONGMEMEVAL_CHAT_UPSTREAM_URL"] = "https://example.org/v1"
    config = entry.EVALUATION_DIR / "longmemeval/config.yml"
    template = config.read_text()
    assemble = harness.assemble_runtime
    starts = []

    def in_memory(**kwargs):
        starts.append(kwargs["config"])
        return assemble(config=Config())

    monkeypatch.setattr(harness, "assemble_runtime", in_memory)
    options = ("--answer-max-tokens=1024", "--judge-max-tokens=1024")
    path = tmp_path / "config.yml"
    path.write_text(template.replace("${API_BASE}", first_url))
    monkeypatch.setenv("LONGMEMEVAL_ANSWER_MAX_TOKENS", "8192")
    execute("first", *options)

    path.write_text(template.replace("${API_BASE}", next_url))
    monkeypatch.setenv("LONGMEMEVAL_EXTRACT_PROXY_PORT", "18948")
    monkeypatch.setenv("LONGMEMEVAL_ANSWER_MAX_TOKENS", next_cap)
    result = execute("next", *options, source="first")
    assert result["execution"]["retrieval_hits"] == int(hit)
    assert result["execution"]["qa_hits"] == int(hit)
    assert len(starts) == (1 if hit else 2)
    assert len(calls) == (0 if hit else 2)
