# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""EE configuration, request discrimination and unchanged dispatch for legacy callers."""

import logging
import runpy
from http.client import HTTPMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from jiuwen_memory.api import ValidationError
from jiuwen_memory_entry.core.config_loader import load_layer
from jiuwen_memory_entry.core.profiles import load_config
from jiuwen_memory_entry.http_server.__main__ import HttpServer
from jiuwen_memory_entry.http_server.recall_policy import WorkPrefetchPolicy

pytestmark = pytest.mark.unit
_HEADER = "X-Jiuwen-Memory-Recall-Policy"
_V1 = "jiuwenswarm.work.prefetch.default.v1"


@pytest.fixture(scope="module", name="ee_server")
def fixture_ee_server():
    script = Path(__file__).resolve().parents[3] / "docker/jiuwenswarm-ee/serve.py"
    return runpy.run_path(str(script))["EnterpriseHttpServer"]


def _http_settings(limit):
    return {"jiuwenswarm": {"work": {"prefetch_top_k": limit}}}


def test_yaml_environment_and_omitted_policy(tmp_path, monkeypatch):
    for http in ({}, {"portal_task_space": "bot"}, {"jiuwenswarm": {"work": {}}}):
        policy = WorkPrefetchPolicy.from_http_settings(http)
        assert policy == WorkPrefetchPolicy(5, "builtin_default")
    path = tmp_path / "config.yml"
    path.write_text(
        "http:\n  jiuwenswarm:\n    work:\n      prefetch_top_k: ${WORK_LIMIT}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("WORK_LIMIT", "30")
    settings = load_config([load_layer(str(path))]).settings
    assert WorkPrefetchPolicy.from_http_settings(settings["http"]) == WorkPrefetchPolicy(30, "yaml")


@pytest.mark.parametrize("limit", [1, 5, 10, 20, 30, 50, "1", "50"])
def test_valid_limits(limit):
    policy = WorkPrefetchPolicy.from_http_settings(_http_settings(limit))
    assert policy == WorkPrefetchPolicy(int(limit), "yaml")


@pytest.mark.parametrize("limit", [
    None, 0, -1, 51, True, False, 5.0, 5.5, "auto", "05", "0", "51", " 5", "+5", "２", [], {},
])
def test_invalid_policy_rejected_before_runtime_assembly(ee_server, limit):
    config = load_config([{"http": _http_settings(limit)}])
    with patch.object(HttpServer, "build") as build:
        with pytest.raises(ValidationError, match=r"http\.jiuwenswarm\.work\.prefetch_top_k"):
            ee_server.build(config)
        build.assert_not_called()


def test_build_personal_validates_and_attaches_work_prefetch(ee_server):
    kwargs = {"store": object(), "llm_instances": ("default",), "authorize": lambda *_: False}
    invalid = load_config([{"http": _http_settings(51)}])
    valid = load_config([{"http": _http_settings("20")}])
    with patch.object(HttpServer, "build_personal", return_value=SimpleNamespace()) as build:
        with pytest.raises(ValidationError, match=r"http\.jiuwenswarm\.work\.prefetch_top_k"):
            ee_server.build_personal(invalid, **kwargs)
        build.assert_not_called()
        server = ee_server.build_personal(valid, **kwargs)
        build.assert_called_once_with(valid, **kwargs)
        assert server is build.return_value
        assert server.work_prefetch == WorkPrefetchPolicy(20, "yaml")


@pytest.mark.parametrize("swarm", [None, [], {"wrk": {}}, {"work": 1}, {"work": {"top_k": 2}}])
def test_invalid_policy_sections(swarm):
    with pytest.raises(ValidationError, match=r"http\.jiuwenswarm"):
        WorkPrefetchPolicy.from_http_settings({"jiuwenswarm": swarm})


@pytest.mark.parametrize(("verb", "markers", "body", "matches"), [
    ("search", [_V1], {"top_k": 5}, True),
    ("search", [], {"top_k": 5}, False),
    ("search", [], {}, False),
    ("search", [_V1 + "0"], {"top_k": 5}, False),
    ("search", [_V1, _V1], {"top_k": 5}, False),
    ("search", [_V1, "other"], {"top_k": 5}, False),
    ("search", [f"{_V1}, {_V1}"], {"top_k": 5}, False),
    ("search", [_V1], {}, False),
    ("search", [_V1], {"top_k": 12}, False),
    ("search", [_V1], {"top_k": 5.0}, False),
    ("search", [_V1], {"top_k": "5"}, False),
    ("search", [_V1], {"top_k": None}, False),
    ("add", [_V1], {"top_k": 5}, False),
])
def test_only_default_search_changes_limit(ee_server, verb, markers, body, matches, caplog):
    server = object.__new__(ee_server)
    server.work_prefetch = WorkPrefetchPolicy.from_http_settings(_http_settings(20))
    security = SimpleNamespace(request_id="req-1")
    headers = HTTPMessage()
    for marker in markers:
        headers[_HEADER.lower()] = marker
    payload = {
        "query": "private query",
        "context": {"scope": {"org": "org", "user": "alice"}},
        "filters": {"tier": {"in": ["semantic"]}},
        "disclosure": "l2",
        **body,
    }
    result = {"items": [{"content": "private memory"}], "errors": []}
    with (
        patch.object(HttpServer, "invoke_memory_request", return_value=result) as invoke,
        caplog.at_level(logging.INFO, logger="agent_memory.http.recall_policy"),
    ):
        assert server.invoke_memory_request(verb, payload, security, headers=headers) is result
    expected = {**payload, "top_k": 20} if matches else payload
    invoke.assert_called_once_with(verb, expected, security, headers=headers)
    assert payload.get("top_k") == body.get("top_k")
    if matches:
        assert "effective_top_k=20 source=yaml" in caplog.text
        assert "returned_count=1" in caplog.text
        assert "private query" not in caplog.text and "private memory" not in caplog.text
