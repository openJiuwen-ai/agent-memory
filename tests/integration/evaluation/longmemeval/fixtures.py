# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LongMemEval 离线 CLI 输入与报告读取。"""

import json
from types import SimpleNamespace

import pytest

from evaluation.longmemeval import run
from evaluation.longmemeval.metrics.llm_judge import OpenAIChat
from jiuwen_memory.common.errors import StorageRetrievalError
from jiuwen_memory.common.type_def.retrieval import ChannelError, RecallChannel
from jiuwen_memory.retrieval.types import TrajectoryStep


def cli_args(root, users, **overrides):
    question = overrides.get("question")
    content = overrides.get("content")
    session = overrides.get("session", "session")
    answer = overrides.get("answer", "ok")
    data, config = root / "data.json", root / "config.yml"
    config.write_text("memory_api: {}")
    rows = [
        {
            "question_id": user,
            "question": question or f"question-{user}",
            "answer": answer,
            "haystack_sessions": [[{"role": "user", "content": content or user}]],
            "haystack_session_ids": [session],
            "answer_session_ids": [session],
            "haystack_dates": ["2023/04/01 (Sat) 12:00"],
        }
        for user in users
    ]
    data.write_text(json.dumps(rows))
    return [f"--data={data}", f"--config={config}", "--max-questions=0"]


def run_cli(args, out, *options, source=None, code=0):
    argv = [*args, f"--output-dir={out}", *options]
    if source:
        argv.append(f"--resume-from={source}")
    actual = run.main(argv)
    if actual != code:
        pytest.fail(f"评测退出码为 {actual}，预期为 {code}")
    if code == 2:
        return None
    return json.loads((out / "result.json").read_text())


def mock_openai_hosts(monkeypatch):
    """使用 SDK 请求的实际主机，离线返回分类器响应。"""
    import httpx
    import openai

    requests = []
    client = openai.OpenAI

    def reply(request):
        requests.append(request.url.host)
        message = {"role": "assistant", "content": '[{"source_id":"1","tier":"episodic"}]'}
        choice = {"message": message, "finish_reason": "stop", "index": 0}
        return httpx.Response(200, json={"choices": [choice]})

    def offline_client(**kwargs):
        return client(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(reply)))

    monkeypatch.setattr(openai, "OpenAI", offline_client)
    return requests


@pytest.fixture(name="backend")
def make_backend():
    evolver = SimpleNamespace(message_store=SimpleNamespace(scan=lambda *a, **kw: []))
    retriever = SimpleNamespace(storage=SimpleNamespace())
    engine = SimpleNamespace(
        _kv=SimpleNamespace(scan=lambda *a, **kw: []),
        _retriever=retriever,
        _evolver=evolver,
    )
    return SimpleNamespace(engine=engine, retriever=retriever, evolver=evolver)


@pytest.fixture(name="bench")
def make_bench(tmp_path, monkeypatch, backend):
    defaults = [
        *cli_args(tmp_path, "abcd"),
        "--samples=0,1",
        "--judge-model=judge",
        "--judge-base-url=http://localhost",
        "--judge-api-key=private-key",
        "--answer-cutoff=1",
        "--answer-cutoffs=1,2",
    ]
    calls = []
    failures = set()

    def add(text, scope, **kwargs):
        calls.append(("add", scope.user))
        if scope.user in failures:
            raise TimeoutError("secret")
        return [SimpleNamespace(id=scope.user)]

    def recall(text):
        errors = []
        if "all-" + text[-1] in failures:
            raise StorageRetrievalError(
                [
                    ChannelError(channel, "store", "TimeoutError", "secret")
                    for channel in (RecallChannel.VECTOR, RecallChannel.KEYWORD)
                ]
            )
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
        list=lambda *a, **kw: SimpleNamespace(items=[], count=0),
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

        return OpenAIChat(respond, close=lambda: None)

    monkeypatch.setattr(run, "openai_chat", chat)

    def execute(name, *args, source=None, code=0):
        calls.clear()
        return run_cli(
            defaults,
            tmp_path / name,
            *args,
            source=tmp_path / source if source else None,
            code=code,
        )

    return execute, calls, failures


@pytest.fixture(name="audit_bench")
def make_audit_bench(bench, backend, monkeypatch):
    from evaluation.longmemeval import harness

    class AuditExtractor:
        @staticmethod
        def _build_units(candidates, sources):
            return candidates

        def add(self, *args, **kwargs):
            return self._build_units([SimpleNamespace(id="a")], [])

    execute, _, _ = bench
    extractor = AuditExtractor()
    monkeypatch.setattr(backend.evolver, "_extractor", extractor, raising=False)
    monkeypatch.setattr(harness.assemble_runtime().api, "add", extractor.add)
    return execute
