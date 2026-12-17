# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""断点的类型、替换与参数指纹契约。"""

import hashlib
import json
from contextlib import ExitStack
from dataclasses import replace
from types import SimpleNamespace

import pytest

from evaluation.longmemeval import checkpoint, run
from evaluation.longmemeval.runtime import Proxy
from evaluation.longmemeval.types import CaseOutcome, QueryCase
from jiuwen_memory.api import Scope
from jiuwen_memory.retrieval.types import RecallChannel, TrajectoryStep

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "content,expected",
    [
        ("<judge_thinking>no match?</judge_thinking>\n**Yes**", True),
        ("<judge_thinking>yes</judge_thinking>\nno", False),
        ("<judge_thinking>no</judge_thinking><judge_thinking>yes", None),
        ("<judge_thinking>yes</judge_thinking>", None),
        ("no final answer yet", None),
    ],
)
def test_only_complete_final_verdict_counts(content, expected):
    from evaluation.longmemeval.metrics.llm_judge import parse_longmemeval_correct

    assert parse_longmemeval_correct(content) is expected


@pytest.mark.parametrize("reason", ["length", "content_filter", None])
def test_incomplete_model_response_is_rejected(monkeypatch, reason):
    import openai

    from evaluation.longmemeval.metrics.llm_judge import openai_chat

    choice = SimpleNamespace(message=SimpleNamespace(content="yes"), finish_reason=reason)
    response = SimpleNamespace(choices=[choice], usage=None)
    client = SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: response))
    monkeypatch.setattr(
        openai, "OpenAI", lambda **kw: SimpleNamespace(chat=client, close=lambda: None)
    )
    monkeypatch.delenv("LME_CLIENT_API_AUDIT_PATH", raising=False)
    with pytest.raises(ValueError):
        openai_chat("http://localhost", "stub", "test")("", "judge")


def test_atomic_write_preserves_previous_on_replace_failure(tmp_path, monkeypatch):
    path = tmp_path / "item.json"
    checkpoint.atomic_write(path, {"state": "old"})

    def fail_replace(source, target):
        raise OSError("full")

    monkeypatch.setattr(checkpoint.os, "replace", fail_replace)
    with pytest.raises(OSError):
        checkpoint.atomic_write(path, {"state": "new"})
    assert json.loads(path.read_text()) == {"state": "old"}
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    "mutation", ["none", "v1", "wrong-id", "unaligned", "bad-type", "empty", "abstention-gold"]
)
def test_empty_recall_is_valid_but_missing_or_wrong_case_is_not(tmp_path, mutation):
    qid = "../题目"
    relevant = set() if mutation == "abstention-gold" else {"gold"}
    case = QueryCase(qid, "question", Scope(org="new", user="test"), relevant_keys=relevant)
    original = CaseOutcome(
        qid,
        case.text,
        [],
        {"gold"},
        [],
        [],
        [TrajectoryStep("recall", channel=next(iter(RecallChannel)))],
        relevant_key_unit_ids={} if mutation == "abstention-gold" else {"gold": ["gold"]},
        source_scope_org="old",
    )
    settings = dict(query_ids=[qid], retrieval="r", qa="q")
    source = tmp_path / "first"
    store = checkpoint.CheckpointStore(source, None, run_id="a", scope_org="old", **settings)
    with ExitStack() as stack:
        store.reserve(stack, None, "old")
        store.save_retrieval(original)
    path = next((source / "checkpoints/retrieval").glob("*.json"))
    data = json.loads(path.read_text())
    if mutation == "v1":
        data["schema_version"] = 1
    if mutation == "wrong-id":
        data["result"]["query_id"] = "other"
    if mutation == "unaligned":
        data["result"]["contents"] = ["unexpected"]
    if mutation == "bad-type":
        data["result"]["relevant_unit_ids"] = 1
    if mutation == "empty":
        data["result"] = {}
    path.write_text(json.dumps(data))
    next_run = checkpoint.CheckpointStore(
        tmp_path / "next", source, run_id="b", scope_org="new", **settings
    )
    recovered = next_run.load_retrieval(case)
    if mutation == "none":
        assert recovered == original
        assert isinstance(recovered.trajectory[0].channel, RecallChannel)
    else:
        assert recovered is None


def test_effective_model_and_data_change_fingerprints(tmp_path):
    data = tmp_path / "input.json"
    data.write_text("one")
    args = run.parse_run_args(["--data", str(data), "--output-dir", str(tmp_path / "out")])

    def key(model, secret):
        config = {"globals": {"llm_model": model, "llm_api_key": secret}}
        return run.checkpoint_fingerprints(
            args, config, ["q"], data_sha256=hashlib.sha256(data.read_bytes()).hexdigest()
        )[0]

    first = key("model", "old")
    assert key("model", "new") == first
    assert key("other", "old") != first
    data.write_text("two")
    assert key("model", "old") != first


def test_local_proxy_port_is_not_model_identity(tmp_path):
    data = tmp_path / "input.json"
    data.write_text("one")
    args = run.parse_run_args(["--data", str(data), "--output-dir", str(tmp_path / "out")])
    proxy = Proxy("extract", 18938, "https://example.org/chat", "model", 4096, True)

    def retrieval(route, suffix=""):
        return run.checkpoint_fingerprints(
            args,
            {"globals": {"llm_base_url": route.url + suffix, "llm_model": "client"}},
            ["q"],
            {route.port: route},
            data_sha256=hashlib.sha256(data.read_bytes()).hexdigest(),
        )[0]

    original = retrieval(proxy)
    assert retrieval(replace(proxy, port=18000)) == original
    changed = replace(proxy, upstream="https://other.example.org/chat")
    assert retrieval(changed) != original
    assert retrieval(proxy, " ") == original
    assert retrieval(changed, " ") != retrieval(proxy, " ")
    assert retrieval(replace(proxy, role="answer_judge")) != original
    assert retrieval(replace(proxy, model="other")) != original
    assert retrieval(replace(proxy, disable_thinking=False)) != original
    assert retrieval(replace(proxy, max_output_tokens=2048)) != original


@pytest.mark.parametrize("concurrency", [1, 3])
def test_suite_can_be_built_without_a_checkpoint_directory(concurrency):
    from evaluation.longmemeval.metrics import build_metric_suite

    suite = build_metric_suite(concurrency=concurrency)
    names = {result.name for metric in suite for result in metric([])}
    assert {"recall@10", "qa_accuracy"} <= names
    assert ("retrieved_tokens.avg" in names) == (concurrency == 1)


@pytest.mark.parametrize(
    "config,uses_default",
    [
        ({}, False),
        ({"embedder": {"default": "openai"}}, True),
        ({"llm": {"custom": {"target": "openai", "params": {"llm_base_url": " "}}}}, True),
        (
            {
                "embedder": {
                    "default": {
                        "target": "openai",
                        "params": {"embedder_base_url": "https://fixed.example/v1"},
                    }
                }
            },
            False,
        ),
    ],
)
def test_sdk_default_only_affects_implicit_endpoints(tmp_path, monkeypatch, config, uses_default):
    data = tmp_path / "input.json"
    data.write_text("[]")
    args = run.parse_run_args(["--data", str(data)])

    def retrieval(endpoint):
        monkeypatch.setenv("OPENAI_BASE_URL", endpoint)
        return run.checkpoint_fingerprints(args, config, ["q"], data_sha256="data")[0]

    assert (retrieval("https://a.example/v1") != retrieval("https://b.example/v1")) == uses_default


def test_secret_named_component_instance_changes_fingerprint(tmp_path):
    data = tmp_path / "input.json"
    data.write_text("[]")
    args = run.parse_run_args(["--data", str(data)])

    def retrieval(model, url, api_key):
        config = {
            "llm": {
                "research_secret": {
                    "target": "openai",
                    "params": {
                        "llm_model": model,
                        "llm_base_url": url,
                        "llm_api_key": api_key,
                    },
                }
            }
        }
        return run.checkpoint_fingerprints(args, config, ["q"], data_sha256="data")[0]

    base = retrieval("model-a", "https://a.example/v1", "key-1")
    assert retrieval("model-a", "https://a.example/v1", "key-2") == base
    assert retrieval("model-b", "https://a.example/v1", "key-1") != base
    assert retrieval("model-a", "https://b.example/v1", "key-1") != base


def test_resolve_proxy_ignores_malformed_port(tmp_path):
    data = tmp_path / "input.json"
    data.write_text("[]")
    args = run.parse_run_args(["--data", str(data)])
    proxy = Proxy("extract", 18938, "https://example.org/chat", "model")
    config = {"globals": {"llm_base_url": "http://127.0.0.1:99999/v1"}}
    fingerprint = run.checkpoint_fingerprints(
        args, config, ["q"], {proxy.port: proxy}, data_sha256="data"
    )[0]
    assert fingerprint


def test_unreserved_checkpoint_store_refuses_writes(tmp_path):
    outcome = CaseOutcome("q", "question", [], set(), [], [], [], source_scope_org="old")
    store = checkpoint.CheckpointStore(
        tmp_path / "history",
        None,
        run_id="a",
        scope_org="old",
        query_ids=["q"],
        retrieval="r",
        qa="q",
    )
    with pytest.raises(ValueError, match="未持锁"):
        store.save_retrieval(outcome)
    with pytest.raises(ValueError, match="未持锁"):
        store.save_qa(outcome, {"query_id": "q", "cutoffs": {"1": {"score": 1}}}, "judge-v1")
    with pytest.raises(ValueError, match="未持锁"):
        store.begin([])
    assert not (tmp_path / "history").exists()


def test_params_explicit_changes_retrieval_fingerprint(tmp_path):
    data = tmp_path / "input.json"
    data.write_text("[]")
    args = run.parse_run_args(["--data", str(data)])
    implicit = {"engine": {"default": "agent"}}
    explicit = {"engine": {"default": {"target": "agent", "params": {}}}}
    fp_implicit = run.checkpoint_fingerprints(args, implicit, ["q"], data_sha256="data")[0]
    fp_explicit = run.checkpoint_fingerprints(args, explicit, ["q"], data_sha256="data")[0]
    assert fp_implicit != fp_explicit
