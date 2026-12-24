# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import logging
import os
import runpy
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from functools import partial
from http.server import ThreadingHTTPServer
from importlib import import_module
from json import dumps, loads
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import patch

import certifi
import httpx
import openai
import pytest
import yaml

from jiuwen_memory.api import Scope, resolve_deployment_context
from jiuwen_memory.common.embedder.base import EmbedderProducer
from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.llm.base import LlmProducer
from jiuwen_memory.common.reranker.reranker_impl.overlap_reranker import OverlapReranker
from jiuwen_memory.common.security.protection.protection_impl import token_bucket_limiter
from jiuwen_memory.common.trace.runtime import background_trace
from jiuwen_memory.config.host_schema import build_host_config_schema
from jiuwen_memory.config.host_snapshot import EmbedderChange, HostSnapshots
from jiuwen_memory.construction.extractor import ExtractorProducer
from jiuwen_memory.control.jobs import Job, JobFactory, JobFactoryProducer, JobType
from jiuwen_memory.control.types import JobInfo, JobStatus
from jiuwen_memory.storage.shadow import ShadowIndexProducer

pytestmark = pytest.mark.integration
hashing_host = partial(
    HostSnapshots, base_embedder=dict(provider="hashing", model="hashing", dimension=64),
)
EE = Path(__file__).resolve().parents[3] / "docker/jiuwenswarm-ee"
DATA_AUTH = {
    "Authorization": "Bearer data", "x-org-id": "test", "x-space-id": "main",
    "x-principal-id": "sample", "x-principal-type": "user",
}
SCOPE = dict(org="test", space="main", user="sample", agent="bot")
EMBEDDER = dict(target="openai", base_url="https://example.org", api_key="private-key",
                model="test", dimension=64, enabled=True)


@pytest.fixture(scope="module", name="ee")
def ee_entry():
    return runpy.run_path(str(EE / "serve.py"))


@pytest.fixture(name="base")
def ee_config(tmp_path):
    path = tmp_path / "base.yml"
    example = EE / "config.example.yml"
    path.write_text(example.read_text(encoding="utf-8").replace(
        "/app/agent-memory/data", str(tmp_path)
    ))
    return path


@pytest.fixture(name="build")
def ee_builder(ee, base):
    return partial(ee["build_server"], str(base), "data")


@pytest.fixture(name="host")
def ephemeral_host(ee, build, tmp_path):
    return hashing_host(tmp_path, "pod", "uid", build, pvc=False, schema=ee["EE_CONFIG_SCHEMA"])


def deployed_host(ee, base, build, *, pvc=True):
    identity, probe = ee["vector_baseline"](str(base))
    return HostSnapshots(
        base.parent / ".host", "pod", "uid", build, pvc=pvc, schema=ee["EE_CONFIG_SCHEMA"],
        base_embedder=identity, index_probe=probe,
    )


@contextmanager
def edit_deployment(base):
    layer = yaml.safe_load(base.read_text())
    yield layer["memory_api"]
    base.write_text(yaml.safe_dump(layer))


@contextmanager
def listener(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = Thread(target=server.serve_forever, args=(0.05,))
        worker.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            with httpx.Client(base_url=url, trust_env=False) as client:
                yield client
        finally:
            server.shutdown()
            worker.join(2)
            assert not worker.is_alive()


def test_standalone_sigterm_closes_kernel(base, tmp_path):
    program = """
import runpy, signal, sys
from pathlib import Path
from jiuwen_memory_entry.http_server.__main__ import HttpServer

serve, close = HttpServer.serve, HttpServer.close

def stop_on_serve(self, host, port):
    signal.raise_signal(signal.SIGTERM)
    serve(self, "127.0.0.1", 0)

def mark_closed(self, *, wait):
    close(self, wait=wait)
    if wait:
        Path(sys.argv[3]).touch()

HttpServer.serve = stop_on_serve
HttpServer.close = mark_closed
runpy.run_path(sys.argv[1])["main"](sys.argv[2])
"""
    env = dict(os.environ, JIUWEN_MEMORY_API_KEY="data", JIUWEN_MEMORY_EE_INTERNAL="true",
               AGENT_MEMORY_CONTROL_TOKEN="", AGENT_RUNTIME_URL="")
    marker = tmp_path / "closed"
    subprocess.run([sys.executable, "-c", program, EE / "serve.py", base, marker],
                   env=env, timeout=20, check=True)
    assert marker.is_file()


def test_control_and_data_separation(ee, build, tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_MEMORY_API_KEY", "data")
    monkeypatch.setenv("AGENT_MEMORY_CONTROL_TOKEN", "data")
    monkeypatch.setenv("JIUWEN_MEMORY_EE_INTERNAL", "true")
    with pytest.raises(ValueError, match="Independent"):
        ee["main"]("unused")
    host = hashing_host(tmp_path / ".host", "a", "uid", build, schema=ee["EE_CONFIG_SCHEMA"])
    with listener(ee["control_handler"](host, "control")) as control:
        path = "/internal/v1/config/"
        assert control.get(f"{path}schema").status_code == 403
        assert control.get(f"{path}schema", headers=DATA_AUTH).status_code == 403
        assert control.get(f"{path}status", headers=DATA_AUTH).status_code == 403
        assert control.post(f"{path}apply", headers=DATA_AUTH, json={}).status_code == 403
        control.headers["Authorization"] = "Bearer control"
        schema = control.get(f"{path}schema").raise_for_status().json()
        template = yaml.safe_load((EE / "config.example.yml").read_text(encoding="utf-8"))
        assert schema == build_host_config_schema(template["memory_api"])
        status = control.get(f"{path}status").raise_for_status().json()
        assert status["apply_state"] == "waiting" and status["schema_hash"] == schema["schema_hash"]
        assert control.post(f"{path}schema", json={}).status_code == 404
        snap = dict(release_revision=1, snapshot_hash="a", desired_config={}, pod_uid=host.uid)
        for invalid in ([], dict(snap, require_pod_uid=False)):
            assert control.post(f"{path}apply", json=invalid).status_code == 400
        for uid in ({}, {"pod_uid": None}, {"pod_uid": ""}, {"pod_uid": "old"}, {"pod_uid": 1}):
            body = dict(release_revision=1, snapshot_hash="a", desired_config={}, **uid)
            rejected = control.post(f"{path}apply", json=body)
            assert rejected.status_code == 409 and rejected.json() == {"detail": "STALE_REVISION"}
            assert not host.accepted and not host.path.exists() and host.server is None
        result = control.post(f"{path}apply", json=snap)
        assert result.json()["apply_state"] == "synced"
        with closing(host.server) as server:
            model = dict(target="openai", base_url="https://example.org", api_key="private-key",
                         model="test", enabled=True)
            with host.request():
                handle = host.source.models["default"][0]
                old = handle.current
                updated = dict(snap, release_revision=2, snapshot_hash="b", desired_config={
                    "max_concurrent": 32, "llm": model, "min_score": 0.5,
                    "log_level": "WARNING"})
                assert control.post(f"{path}apply", json=updated).status_code == 200
                with handle.lease() as in_flight:
                    assert in_flight is old.model and old.retired
                assert host.source.fetch("host.min_score") is None

                def run_job():
                    with background_trace(server.api, Scope(org="test"), "job", "ingest"):
                        report = control.get(f"{path}status").json()
                        assert report["schema_hash"] == schema["schema_hash"]
                        assert report["active_background_tasks"] == 1
                        assert report["in_flight_requests"] == 1
                        assert host.source.fetch("host.min_score") == "0.5"

                with ThreadPoolExecutor(1) as pool:
                    pool.submit(run_job).result(timeout=5)
                assert host.source.fetch("host.min_score") is None
                assert logging.getLogger("agent_memory").level == logging.WARNING
            assert not old.active and handle.current is not old
            assert host.source.fetch("host.min_score") == "0.5"
            assert control.post(f"{path}apply", json=snap).status_code == 409
            invalid = dict(updated, release_revision=3, snapshot_hash="invalid",
                           desired_config={"embedder": dict(model, dimension=64)})
            rejected = control.post(f"{path}apply", json=invalid)
            assert rejected.status_code == 422 and "private-key" not in rejected.text
            before = host.path.read_bytes(), host.source.version, handle.current
            for key in ("capacity", "refill_per_sec"):
                bad = {key: 10**400, "llm": dict(model, model="replacement")}
                invalid = dict(updated, release_revision=3, snapshot_hash=key, desired_config=bad)
                assert control.post(f"{path}apply", json=invalid).status_code == 400
                assert (host.path.read_bytes(), host.source.version, handle.current) == before
                assert host.applied == host.accepted == 2
            model["enabled"] = False
            updated["desired_config"].update(max_concurrent=1, capacity=1, refill_per_sec=0.001)
            updated.update(release_revision=3, snapshot_hash="c")
            assert control.post(f"{path}apply", json=updated).status_code == 200
            with listener(server.handler_cls()) as data:
                data.headers.update(DATA_AUTH)
                assert data.get("/healthz").status_code == 200
                with host.request():
                    limited = data.post("/v1/add", json={})
                assert limited.status_code == 429 and limited.headers["Retry-After"] == "1"
                request_id = limited.headers["X-Request-ID"]
                assert request_id and limited.json() == {
                    "error": "RateLimitedError", "message": "too many requests",
                    "retryable": True, "request_id": request_id,
                }
                resp = data.post("/v1/add", json={"scope": SCOPE, "content": "valid"})
                assert resp.status_code == 403 and resp.json()["error"] == "MODEL_DISABLED"
                assert data.post("/v1/add", json={}).status_code == 429
                assert data.get(f"{path}status").status_code == 404
                assert data.get(f"{path}schema").status_code == 404
                host.stop_admission()
                stopped = data.post("/v1/add", json={})
                assert stopped.status_code == 503
                stop_id = stopped.headers["X-Request-ID"]
                assert stop_id and stop_id != request_id
                assert stopped.json() == {
                    "error": "BackendError", "message": "service temporarily unavailable",
                    "retryable": True, "request_id": stop_id,
                }
            assert "private-key" not in control.get(f"{path}status").text
            assert control.get(f"{path}schema").json() == schema


@pytest.mark.parametrize("key", ["POD_NAME", "POD_UID"])
def test_managed_startup_requires_pod_identity(ee, monkeypatch, key):
    for name, value in {
        "JIUWEN_MEMORY_API_KEY": "data", "JIUWEN_MEMORY_EE_INTERNAL": "true",
        "AGENT_MEMORY_CONTROL_TOKEN": "control", "AGENT_RUNTIME_URL": "http://runtime",
        "POD_NAME": "pod", "POD_UID": "uid",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(key, "  ")
    with pytest.raises(ValueError, match=key):
        ee["main"]("unused")


def test_control_can_repair_damaged_snapshot(ee, build, tmp_path):
    directory = tmp_path / ".host"
    directory.mkdir()
    (directory / "snapshot").write_bytes(b"corrupted")
    host = hashing_host(directory, "pod", "uid", build)
    with listener(ee["control_handler"](host, "control")) as control:
        control.headers["Authorization"] = "Bearer control"
        path = "/internal/v1/config/"
        assert control.get(f"{path}status").raise_for_status().json()["apply_state"] == "waiting"
        release = dict(release_revision=1, snapshot_hash="repair", desired_config={})
        status = control.post(f"{path}apply", json=dict(release, pod_uid=host.uid))
        with closing(host.server):
            assert status.raise_for_status().json()["apply_state"] == "synced"
            assert host.good == release


def test_recreated_pod_restores_pvc_and_rejects_delayed_push(ee, build, tmp_path):
    old = hashing_host(tmp_path, "pod", "old", build)
    old.apply_host_snapshot(1, "initial", {})
    old.server.close()
    host = hashing_host(tmp_path, "pod", "new", build)
    host.restore_last_good()
    with closing(host.server), listener(ee["control_handler"](host, "control")) as control:
        assert host.applied == 1
        control.headers["Authorization"] = "Bearer control"
        path = "/internal/v1/config/apply"
        release = dict(release_revision=2, snapshot_hash="update", desired_config={})
        saved = host.path.read_bytes()
        assert control.post(path, json=dict(release, pod_uid=old.uid)).status_code == 409
        assert host.accepted == 1 and host.path.read_bytes() == saved
        control.post(path, json=dict(release, pod_uid=host.uid)).raise_for_status()
        assert host.accepted == host.applied == 2


@pytest.mark.parametrize("case", ["inline", "stopping", "async"])
def test_evolve_pins_at_the_execution_boundary(host, base, case):
    observed, ran = [], Event()

    class Observe(Job):
        async def run(self):
            observed.append((host.source.fetch("host.llm_enabled"), host.source.tasks))
            ran.set()
            return JobInfo(status=JobStatus.SUCCEEDED)

    def prepare(scope, **kwargs):
        # The HTTP request has passed policy checks, but has not submitted the job yet.
        host.apply_host_snapshot(2, "disable", {"llm": {"enabled": False}})
        if case == "stopping":
            host.stop_admission()
        return Observe(scope=scope)

    with edit_deployment(base) as memory:
        memory["globals"]["memory_consolidation"] = {"enabled": case == "async"}
        memory["job_factory"]["default"] = "observe"
    resolve_deployment_context({})
    with JobFactoryProducer.registration_scope():
        factory = JobFactory()
        factory.register(JobType.EVOLVE, prepare)
        JobFactoryProducer.register("observe")(lambda config: factory)
        host.apply_host_snapshot(1, "initial", {})
        with closing(host.server), listener(host.server.handler_cls()) as data:
            data.post("/v1/evolve", headers=DATA_AUTH, json={
                "scope": SCOPE, "mode": "extract",
            }).raise_for_status()
            assert ran.wait(2)
            assert observed == ([("false", 1)] if case == "async" else [("true", 0)])
    assert host.source.tasks == 0


def test_write_validation_precedes_model_policy(host):
    host.apply_host_snapshot(1, "disabled", {"llm": {"enabled": False}, "auto_extract": False})
    with closing(host.server), listener(host.server.handler_cls()) as data:
        data.headers.update(DATA_AUTH)
        metadata = {"sources": [{"id": "msg", "role": "user", "text": "note"}]}
        for verb, payload in (
            ("batch_add", {"items": [42], "system_metadata": {"infer": True}}),
            ("add", {"content": "text", "system_metadata": metadata}),
            ("add", {"content": "", "assets": ["image"], "system_metadata": metadata}),
            ("evolve", {"mode": "unknown"}),
        ):
            response = data.post(f"/v1/{verb}", json={"scope": SCOPE, **payload})
            assert response.status_code == 400 and response.json()["error"] == "ValidationError"
        for verb, payload in (
            ("add", {"content": "valid", "system_metadata": {"infer": False}}),
            ("batch_add", {"items": [{"content": "valid"}]}),
            ("evolve", {"mode": "extract"}),
        ):
            response = data.post(f"/v1/{verb}", json={"scope": SCOPE, **payload})
            assert response.status_code == 403 and response.json()["error"] == "MODEL_DISABLED"
        for verb in ("add_async", "batch_add_async"):
            response = data.post(f"/v1/{verb}", json={})
            assert response.status_code == 401 and response.json()["error"] == "AuthenticationError"


def test_auto_extraction_uses_effective_write_metadata(host, base):
    with edit_deployment(base) as memory:
        memory["tokenizer"]["default"] = "whitespace"
        memory["shadow_index"]["default"]["params"]["tokenizer"] = "default"
    host.apply_host_snapshot(1, "boot", {})
    with closing(host.server), listener(host.server.handler_cls()) as data:
        host.apply_host_snapshot(2, "disable", {"auto_extract": False})
        data.headers.update(DATA_AUTH)
        scope = dict(SCOPE, session="one")
        extract = {"system_metadata": {"infer": True}}
        item = {"content": "hello"}
        for verb, payload in (
            ("add", {**item, **extract}),
            ("batch_add", {"items": [{**item, **extract}]}),
            ("batch_add", {"items": [item], **extract}),
            ("batch_add", {"items": [{**item, **extract}], "system_metadata": {"infer": False}}),
        ):
            response = data.post(f"/v1/{verb}", json={"scope": scope, **payload})
            assert response.status_code == 403
            assert response.json()["error"] == "AUTO_EXTRACTION_DISABLED"
        invalid = {"scope": scope, "items": [item], "defaults": extract}
        assert data.post("/v1/batch_add", json=invalid).status_code == 400
        override = dict(item, system_metadata={"infer": False})
        batch = {"scope": scope, "items": [override], **extract}
        assert data.post("/v1/batch_add", json=batch).status_code == 200
        assert data.post("/v1/add", json={"scope": scope, **override}).status_code == 200


def test_collective_extraction_defaults_on_but_daily_write_is_explicit(host, managed_model_target):
    host.apply_host_snapshot(1, "disable", {"auto_extract": False})
    with closing(host.server), listener(host.server.handler_cls()) as data:
        data.headers.update(DATA_AUTH)
        dimension = dict(org="test", space="main", kind="project", id="sample:work")
        data.post("/v1/init_collective_dimension", json={
            "dimension": dimension, "members": [{"scope": SCOPE}],
        }).raise_for_status()
        data.headers["X-Jiuwen-Memory-Collective"] = dumps({"project": dimension["id"]})
        metadata = {"sources": [{"id": "msg", "role": "user", "text": "Review completed."}]}
        payload = {"scope": SCOPE, "content": "", "system_metadata": metadata}
        denied = data.post("/v1/add", json=payload)
        assert denied.status_code == 403 and denied.json()["error"] == "AUTO_EXTRACTION_DISABLED"
        metadata.update(infer=False, record_kind="daily")
        daily = data.post("/v1/add", json=payload)
        assert daily.status_code == 200 and daily.json()
        host.apply_host_snapshot(2, "enable", {})
        metadata.pop("record_kind")
        metadata["infer"] = True
        unbound = data.post("/v1/add", json=payload)
        assert unbound.status_code == 400
        assert unbound.json()["message"] == "collective extraction requires an LLM binding"


@pytest.fixture(name="managed_model_target", params=["builtin", "custom"])
def model_target(request, base):
    if request.param == "builtin":
        yield "openai"
        return
    resolve_deployment_context({})
    with ExtractorProducer.registration_scope(), LlmProducer.registration_scope():
        @ExtractorProducer.register("rules", config_inspectors={"host_switchable": lambda _: True})
        def rules(config):
            return ExtractorProducer.build("keyword", config.params, config.ctx)

        @LlmProducer.register("placeholder", config_inspectors={
            "requires_host_llm_binding": lambda _: True,
        })
        def placeholder(config):
            return LlmProducer.build("echo", config.params, config.ctx, name=config.name)

        @LlmProducer.register("remote", config_inspectors={"host_managed_model": lambda _: True})
        def remote(config):
            return LlmProducer.build("openai", config.params, config.ctx, name=config.name)

        with edit_deployment(base) as memory:
            memory["extractor"]["default"]["target"] = "rules"
            memory["llm"]["default"] = "placeholder"
        yield "remote"


def test_managed_extraction_tracks_model_binding(host, monkeypatch, managed_model_target):
    from jiuwen_memory.common.llm.llm_impl.openai_llm import OpenAILLM

    calls = []

    def extract(self, messages, **options):
        calls.append(messages)
        return "[]"

    monkeypatch.setattr(OpenAILLM, "chat", extract)
    host.apply_host_snapshot(1, "limits", {"max_concurrent": 8})
    with closing(host.server), listener(host.server.handler_cls()) as data:
        data.headers.update(DATA_AUTH)

        def write(content):
            return data.post("/v1/add", json={
                "scope": dict(SCOPE, session="one"), "content": content,
                "system_metadata": {"infer": True},
            }).raise_for_status().json()

        assert write("I prefer green tea.")
        model = dict(target=managed_model_target, base_url="https://example.org",
                     api_key="private-key", model="test", enabled=True)
        host.apply_host_snapshot(2, "bind", {"llm": model})
        assert write("I work from home.") == [] and calls
        host.apply_host_snapshot(3, "unbind", {})
        assert write("My bicycle is red.")


def test_invalid_cold_llm_does_not_reserve_revision(build, tmp_path):
    host = hashing_host(tmp_path / ".host", "pod", "uid", build)
    model = dict(target="unknown", model="test", enabled=True,
                 base_url="https://example.invalid", api_key="template-key")
    with pytest.raises(ValidationError, match="unsupported LLM target"):
        host.apply_host_snapshot(1, "invalid", {"llm": model})
    assert host.status()["apply_state"] == "waiting" and host.accepted == host.applied == 0
    assert not host.path.exists() and host.server is None
    state = host.apply_host_snapshot(1, "corrected", {"llm": dict(model, target="openai")})
    with closing(host.server):
        assert state["apply_state"] == "synced" and host.applied == 1


@pytest.mark.parametrize("headers", ["instance", "process", "skip_tls"])
def test_host_template_keeps_headers_on_deployment_gateway(
    build, base, monkeypatch, headers, recwarn,
):
    import anthropic

    http = import_module(anthropic.DefaultAsyncHttpxClient.__bases__[0].__module__.split(".")[0])
    requests = []

    async def record(self, request):
        requests.append(request)
        return http.Response(200, json={
            "id": "msg_test", "model": "test", "role": "assistant", "type": "message",
            "content": [{"type": "text", "text": "OK"}], "stop_reason": "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
        })

    monkeypatch.setattr(http.AsyncHTTPTransport, "handle_async_request", record)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    url = "https://gateway.invalid/team-a"
    params = dict(llm_base_url=f"{url}/", llm_model="deployed", llm_api_key="deployment-key",
                  llm_auth_mode="x_api_key")
    if headers == "instance":
        params["llm_headers_env"] = "TEST_GATEWAY_HEADERS"
        monkeypatch.setenv("TEST_GATEWAY_HEADERS", dumps({"X-Tenant": "tenant-a"}))
    elif headers == "process":
        monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Tenant: tenant-a")
    else:
        params["skip_tls_verify"] = True
    with edit_deployment(base) as memory:
        memory["llm"]["default"] = {"target": "anthropic", "params": params}
    host = hashing_host(base.parent / ".host", "pod", "uid", build)
    host.apply_host_snapshot(1, "initial", {})
    model = dict(target="anthropic", model="replacement", enabled=True,
                 base_url=url, api_key="new-key")
    with closing(host.server):
        handle = host.source.models["default"][0]
        before = host.path.read_bytes(), host.source.version, handle.current
        changes = [
            {"base_url": "https://other.invalid/team-a"}, {"base_url": f"{url}/other"},
            {"base_url": "https://gateway.invalid:8443/team-a"},
        ]
        if headers == "instance":
            changes.append({"target": "openai", "base_url": "https://other.invalid"})
        for change in changes:
            with pytest.raises(ValidationError, match="gateway"):
                host.apply_host_snapshot(2, "invalid", {"llm": model | change})
            assert (host.path.read_bytes(), host.source.version, handle.current) == before
            assert host.applied == host.accepted == 1 and not requests
        host.apply_host_snapshot(2, "rotate", {"llm": model})
        assert handle.generate("check") == "OK"
        host.apply_host_snapshot(3, "reset", {})
        assert handle.generate("check") == "OK"
        assert [r.headers["x-api-key"] for r in requests] == ["new-key", "deployment-key"]
        assert [loads(r.content)["model"] for r in requests] == ["replacement", "deployed"]
        if headers == "skip_tls":
            assert "skip_tls_verify=true" in str(recwarn.pop(RuntimeWarning).message)
        expected_tenant = None if headers == "skip_tls" else "tenant-a"
        for request in requests:
            assert str(request.url) == f"{url}/v1/messages"
            assert request.headers.get("x-tenant") == expected_tenant


@pytest.mark.parametrize("deployed", ["anthropic", "agent_core"])
def test_anthropic_deployment_can_switch_and_restore_llm_templates(build, base, tmp_path, deployed):
    with edit_deployment(base) as memory:
        memory["llm"]["default"] = {
            "target": deployed,
            "params": dict(llm_base_url="https://deployment.invalid", llm_model="deployed",
                           llm_api_key="deployment-key"),
        }
    host = hashing_host(tmp_path / ".host", "pod", "uid", build)
    host.apply_host_snapshot(1, "initial", {})
    drivers = {"openai": "OpenAILLM", "dashscope": "DashScopeLLM", "anthropic": "AnthropicLLM"}
    with closing(host.server):
        handle = host.source.models["default"][0]
        saved = host.path.read_bytes()
        invalid = dict(target="anthropic", model="bad", enabled=True,
                       base_url="http://template.invalid", api_key="template-key")
        with pytest.raises(ValidationError, match="HTTPS"):
            host.apply_host_snapshot(2, "invalid", {"llm": invalid})
        assert host.accepted == host.applied == 1
        assert host.path.read_bytes() == saved
        for revision, (target, driver) in enumerate(drivers.items(), 2):
            model = dict(target=target, model=target, enabled=True,
                         base_url="https://template.invalid/v1", api_key="template-key")
            state = host.apply_host_snapshot(revision, target, {"llm": model})
            assert state["apply_state"] == "synced"
            with handle.lease() as current:
                assert type(current).__name__ == driver
                assert host.source.fetch("llm.model") == target
        host.apply_host_snapshot(5, "reset", {})
        assert host.source.fetch("llm.model") == "deployed"
        with handle.lease() as current:
            assert type(current).__name__ == "AnthropicLLM"


def test_offline_restart_recovers_hot_fields_of_pending_release(build, tmp_path):
    host = hashing_host(tmp_path / ".host", "pod", "uid", build)
    host.apply_host_snapshot(1, "first", {"max_concurrent": 32, "min_score": 0.4})
    desired = {"max_concurrent": 1, "auto_extract": False, "rerank_enabled": False}
    with closing(host.server):
        host.apply_host_snapshot(2, "pending", desired)
    cold = hashing_host(tmp_path / ".host", "pod", "new", build)
    cold.restore_last_good()
    with closing(cold.server):
        for revision in (None, 2, 3):
            if revision:
                cold.apply_host_snapshot(revision, "pending", desired)
            assert cold.status()["apply_state"] == "restart_required"
            assert cold.applied == 1 and cold.good["release_revision"] == 1
            assert cold.source.context.globals["rerank_enabled"] is True
            assert cold.guard.max_concurrent == 1
            assert cold.source.fetch("host.auto_extract") == "false"
            assert cold.source.fetch("host.min_score") is None


def test_sqlite_restart_rejects_changed_default_dimension(ee, build, base):
    pytest.importorskip("sqlite_vec", reason="EE vector index requires the local extra")

    host = deployed_host(ee, base, build)
    host.apply_host_snapshot(1, "initial", {})
    with closing(host.server), listener(host.server.handler_cls()) as data:
        data.post("/v1/add", headers=DATA_AUTH, json={
            "scope": SCOPE, "content": "I prefer green tea.",
        }).raise_for_status()
        assert host.index_probe() is True
    base.write_text(base.read_text().replace("embedder_dim: 64", "embedder_dim: 128"))
    cold = deployed_host(ee, base, build)
    with listener(ee["control_handler"](cold, "control")) as control:
        rejected = control.post("/internal/v1/config/apply", headers={
            "Authorization": "Bearer control",
        }, json=dict(host.desired, pod_uid=cold.uid))
        assert rejected.status_code == 422
        assert rejected.json()["detail"] == "EMBEDDER_MODEL_CHANGE_REQUIRES_REINDEX"
    with pytest.raises(EmbedderChange):
        cold.restore_last_good()
    assert cold.server is None and cold.status()["applied_release_revision"] == 0


@pytest.mark.parametrize(("name", "namespace"), [
    ("default", "embedder"), ("search", "embedder.search"), ("search", "custom.gateway"),
])
def test_http_json_restart_pins_actual_request_model(ee, base, build, name, namespace):
    pytest.importorskip("sqlite_vec", reason="EE vector index requires the local extra")
    layer = yaml.safe_load(base.read_text())
    memory = layer["memory_api"]
    params = dict(
        embedder_base_url="https://gateway.invalid/encode", embedder_api_key="private-key",
        embedder_model="fallback",
        request_template={"input": {"$var": "text"}, "model": {"$var": "model"}},
    )
    if namespace == "custom.gateway":
        params["config_namespace"] = namespace
        params["embedder_dim"] = "64"  # Numeric string after environment expansion.
    memory["embedder"][name] = {"target": "http_json", "params": params}
    for consumer in ("shadow_index", "query_parser", "dedup"):
        memory[consumer]["default"]["params"]["embedder"] = name

    def create(model):
        memory["config_source"]["default"] = {
            "target": "yaml_defaults", "params": {"values": {namespace + ".model": model}},
        }
        base.write_text(yaml.safe_dump(layer))
        return deployed_host(ee, base, build)

    host = create("text-v1")
    state = host.apply_host_snapshot(1, "initial", {})
    transport = "jiuwen_memory.common.embedder.embedder_impl.http_json_embedder.HTTPSConnection"
    with (
        closing(host.server),
        patch(transport) as connection,
        listener(host.server.handler_cls()) as data,
    ):
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = dumps([0.1] * 64).encode()
        data.post("/v1/add", headers=DATA_AUTH, json={
            "scope": SCOPE, "content": "I prefer green tea.",
        }).raise_for_status()
        assert loads(connection.return_value.request.call_args.args[2])["model"] == "text-v1"
        assert host.index_probe() is True
    cold = create("text-v2")
    with pytest.raises(EmbedderChange):
        cold.apply_host_snapshot(**cold.desired)
    with pytest.raises(EmbedderChange):
        cold.restore_last_good()
    assert cold.server is None and cold.applied == 0
    assert state["embedder"] == dict(provider="http_json", model="text-v1", dimension=64)
    assert cold.status()["embedder"] == state["embedder"]


def test_http_json_without_model_identity_cannot_start_managed(ee, base, build):
    with edit_deployment(base) as memory:
        memory["embedder"]["default"] = {
            "target": "http_json", "params": {
                "embedder_base_url": "https://gateway.invalid/encode",
                "embedder_api_key": "private-key",
                "request_template": {"input": {"$var": "text"}},
            },
        }
    host = deployed_host(ee, base, build)
    with pytest.raises(EmbedderChange):
        host.apply_host_snapshot(1, "initial", {})
    assert host.server is None and host.accepted == 0 and not host.path.exists()


@pytest.mark.parametrize(("field", "invalid"), [
    ("memory_types", "fact"), ("memory_types", [" "]), ("min_score", 1.1),
    ("min_score", True), ("recall_max", 0),
])
def test_invalid_deployment_retrieval_params_fail_assembly(host, base, field, invalid):
    with edit_deployment(base) as memory:
        memory["retriever"]["default"]["params"][field] = invalid
    with pytest.raises(ValidationError, match=field):
        host.apply_host_snapshot(1, "initial", {})
    assert host.server is None and not host.applied


def test_extraction_and_memory_types_reset_to_deployment(build, base, tmp_path):
    with edit_deployment(base) as memory:
        memory["engine"]["default"] = {"target": "agent", "params": {"ingestor": "default"}}
        memory["globals"]["auto_extract"] = False
        memory["retriever"]["default"]["params"]["memory_types"] = ["experience"]
    host = hashing_host(tmp_path / ".host", "pod", "uid", build)
    host.apply_host_snapshot(1, "initial", {})
    with closing(host.server), listener(host.server.handler_cls()) as data:
        data.headers.update(DATA_AUTH)
        data.post("/v1/add", json={
            "scope": dict(SCOPE, session="one"), "content": "I prefer green tea.",
        }).raise_for_status()

        def check_restrictions():
            write = data.post("/v1/add", json={
                "scope": dict(SCOPE, session="one"), "content": "I work from home.",
                "system_metadata": {"infer": True},
            })
            search = data.post("/v1/search", json={
                "context": {"scope": dict(SCOPE, session="two")}, "query": "green tea",
            }).raise_for_status()
            return write.status_code, bool(search.json()["items"])

        first = check_restrictions()
        host.apply_host_snapshot(2, "override", {"auto_extract": True, "memory_types": []})
        assert check_restrictions() == (200, True)
        assert host.apply_host_snapshot(3, "reset", {})["apply_state"] == "synced"
        assert first == check_restrictions() == (403, False)
        assert host.desired["desired_config"] == {}
        host.apply_host_snapshot(4, "pending", {"rerank_enabled": False})

    cold = hashing_host(tmp_path / ".host", "pod", "offline", build)
    cold.restore_last_good()
    with closing(cold.server):
        assert cold.status()["apply_state"] == "restart_required"
        assert cold.source.fetch("host.auto_extract") == "false"
        assert loads(cold.source.fetch("host.memory_types")) == ["experience"]


def test_human_auth_shares_one_request_slot_and_uses_active_limiter(host, base, tmp_path):
    from tests.integration.security.test_memory_privacy import config

    privacy = config(tmp_path, human=True)
    components = ("privacy", "privacy_store", "cryptography", "key_provider", "human_authenticator")
    with edit_deployment(base) as memory:
        for key in components:
            memory[key] = privacy[key]
        memory["security"]["default"]["params"]["rate_limiter"] = {"target": "unlimited"}
    host.apply_host_snapshot(1, "initial", {"max_concurrent": 1})
    with closing(host.server), listener(host.server.handler_cls()) as data:
        host.apply_host_snapshot(2, "limit", {
            "max_concurrent": 1, "capacity": 1, "refill_per_sec": 0.01,
        })
        headers = {"Host": "localhost", "Origin": "http://localhost"}
        # Missing primary credentials reach authentication once, then exhaust the new bucket.
        path = "/security/privacy/begin"
        assert data.post(path, headers=headers, json={}).status_code == 403
        assert data.post(path, headers=headers, json={}).status_code == 429


def test_unlimited_deployment_can_enable_and_remove_rate_limits(host, base, monkeypatch):
    with edit_deployment(base) as memory:
        memory["security"]["default"]["params"]["rate_limiter"] = {
            "target": "unlimited",
        }
    monkeypatch.setattr(token_bucket_limiter, "time", SimpleNamespace(monotonic=lambda: 0))
    host.apply_host_snapshot(1, "initial", {})
    with closing(host.server):
        original = host.server.security_runtime.rate_limiter
        fields = host.schema["properties"]

        def active():
            return host.server.request_protection()["limiter"]

        assert active() is original
        assert all(active().allow("peer") for _ in range(50))
        host.apply_host_snapshot(2, "capacity", {"capacity": 1})
        assert active().refill_per_sec == fields["refill_per_sec"]["default"]
        assert active().allow("peer") and not active().allow("peer")
        host.apply_host_snapshot(3, "rate", {"refill_per_sec": 0.1})
        assert active().capacity == fields["capacity"]["default"]
        assert active().refill_per_sec == 0.1
        host.apply_host_snapshot(4, "reset", {})
        assert active() is original and active().allow("peer")


def test_named_admission_limits_on_takeover_and_reset(host, base, monkeypatch):
    with edit_deployment(base) as memory:
        security = memory["security"]["default"]["params"]
        security.update(workload_guard="budget", rate_limiter="peers")
        memory["workload_guard"] = {
            "budget": {"target": "semaphore", "params": {"max_concurrent": 2}},
        }
        memory["rate_limiter"] = {"peers": {
            "target": "token_bucket",
            "params": {"capacity": 6, "refill_per_sec": 1, "max_tracked": 1},
        }}
    now = 0
    monkeypatch.setattr(token_bucket_limiter, "time", SimpleNamespace(monotonic=lambda: now))
    host.apply_host_snapshot(1, "initial", {})
    with closing(host.server):
        limiter = host.server.request_protection()["limiter"]

        assert host.guard is host.server.security_runtime.workload_guard
        assert limiter is host.server.security_runtime.rate_limiter

        def check_deployment_limits(peer):
            nonlocal now
            assert limiter.max_tracked == 1
            with host.request() as first, host.request() as second, host.request() as third:
                assert first and second and not third
            assert all(limiter.allow(peer) for _ in range(6))
            assert not limiter.allow(peer)
            now += 1
            assert limiter.allow(peer) and not limiter.allow(peer)

        check_deployment_limits("initial")
        host.apply_host_snapshot(2, "hot", {
            "max_concurrent": 8, "capacity": 60, "refill_per_sec": 5,
        })
        assert host.guard.max_concurrent == 8 and limiter.max_tracked == 1
        assert limiter.bucket_defaults() == {"capacity": 6, "refill_per_sec": 1}
        assert all(limiter.allow("hot") for _ in range(60))
        assert not limiter.allow("hot")
        assert host.apply_host_snapshot(3, "reset", {})["apply_state"] == "synced"
        assert not limiter.allow("hot")
        check_deployment_limits("reset")
        assert limiter.allow("hot")  # The one-entry bucket table evicted the previous peer.


@pytest.mark.parametrize("scenario", ["omitted", "disabled", "reset"])
def test_rerank_respects_local_default_and_explicit_switch(
    build, base, tmp_path, monkeypatch, scenario,
):
    with edit_deployment(base) as memory:
        memory["engine"]["default"] = "agent"
        memory["globals"]["rerank_enabled"] = False
        memory["retriever"]["default"]["params"]["rerank_enabled"] = True
    calls = []
    original = OverlapReranker.rerank

    def record(self, query, units):
        calls.append(query)
        return original(self, query, units)

    monkeypatch.setattr(OverlapReranker, "rerank", record)
    root = tmp_path / ".host"
    host = hashing_host(root, "pod", "uid", build)
    config = {} if scenario == "omitted" else {"rerank_enabled": False}
    host.apply_host_snapshot(1, "initial", config)
    if scenario == "reset":
        with closing(host.server):
            state = host.apply_host_snapshot(2, "reset", {})
            assert state["restart_required_fields"] == ["rerank_enabled"]
            assert host.desired["desired_config"] == {}
        host = hashing_host(root, "pod", "new", build)
        assert host.desired["desired_config"] == {}
        host.apply_host_snapshot(**host.desired)
    with closing(host.server), listener(host.server.handler_cls()) as data:
        data.headers.update(DATA_AUTH)
        data.post("/v1/add", json={
            "scope": dict(SCOPE, session="one"), "content": "I prefer green tea.",
        }).raise_for_status()
        calls.clear()
        result = data.post("/v1/search", json={
            "context": {"scope": dict(SCOPE, session="two")}, "query": "green tea", "top_k": 5,
        }).raise_for_status()
        assert result.json()["items"]
        assert bool(calls) is (scenario != "disabled")
        if scenario != "disabled":
            state = host.apply_host_snapshot(3, "on", {"rerank_enabled": True})
            assert state["apply_state"] == "synced"


def test_environment_switches_on_takeover_and_reset(host, base, monkeypatch):
    monkeypatch.delenv("AUTO_EXTRACT", raising=False)
    monkeypatch.setenv("RERANK_ENABLED", "false")
    with edit_deployment(base) as memory:
        memory["globals"].update(
            auto_extract="${AUTO_EXTRACT:-false}", rerank_enabled="${RERANK_ENABLED:-true}",
        )
    host.apply_host_snapshot(1, "initial", {})
    with closing(host.server), listener(host.server.handler_cls()) as data:
        payload = {"scope": SCOPE, "content": "hello", "system_metadata": {"infer": True}}
        assert host.source.context.globals["rerank_enabled"] is False
        off = {"auto_extract": False, "rerank_enabled": False}
        for revision, config in enumerate(({}, off, {}), 1):
            if revision > 1:
                state = host.apply_host_snapshot(revision, str(revision), config)
                assert state["apply_state"] == "synced"
            response = data.post("/v1/add", headers=DATA_AUTH, json=payload)
            assert response.status_code == 403
            assert response.json()["error"] == "AUTO_EXTRACTION_DISABLED"


def test_rerank_uses_deployment_default_on_omission(build, base, tmp_path):
    base.write_text(base.read_text().replace("rerank_enabled: true", "rerank_enabled: false"))
    root = tmp_path / ".host"
    host = hashing_host(root, "pod", "uid", build)
    host.apply_host_snapshot(1, "initial", {})
    with closing(host.server):
        assert host.source.context.globals["rerank_enabled"] is False
        state = host.apply_host_snapshot(2, "off", {"rerank_enabled": False})
        assert state["apply_state"] == "synced"
        assert host.apply_host_snapshot(3, "reset", {})["apply_state"] == "synced"
        pending = {"rerank_enabled": True, "max_concurrent": 1}
        assert host.apply_host_snapshot(4, "on", pending)["restart_required_fields"] == [
            "rerank_enabled"
        ]
    offline = hashing_host(root, "pod", "offline", build)
    offline.restore_last_good()
    with closing(offline.server):
        assert offline.source.context.globals["rerank_enabled"] is False
        assert offline.guard.max_concurrent == 1
        assert offline.status()["apply_state"] == "restart_required"
    restarted = hashing_host(root, "pod", "new", build)
    restarted.apply_host_snapshot(**restarted.desired)
    with closing(restarted.server):
        assert restarted.source.context.globals["rerank_enabled"] is True
        reset = restarted.apply_host_snapshot(5, "reset", {})
        assert reset["restart_required_fields"] == ["rerank_enabled"]


def test_embedder_restart_and_cold_reconcile(ee, build, tmp_path, monkeypatch):
    root = tmp_path / ".host"
    host = hashing_host(root, "a", "uid", build)
    desired = {"embedder": EMBEDDER}
    host.apply_host_snapshot(100, "a", desired)
    with closing(host.server):
        assert "embedder_template_id" not in host.source.context.globals
        desired = {"embedder": dict(EMBEDDER, base_url="https://new.example.org")}
        state = host.apply_host_snapshot(101, "b", desired)
        assert state["apply_state"] == "restart_required"
        assert state["applied_release_revision"] == 100
        assert state["restart_required_fields"] == ["embedder.base_url"]
        assert state["embedder"] == dict(provider="openai", model="test", dimension=64)

    restarted = hashing_host(root, "a", "new", build)
    restarted.apply_host_snapshot(101, "b", desired)
    with closing(restarted.server):
        assert restarted.status()["applied_release_revision"] == 101
        spec = restarted.source.context.lookup("embedder", "default")
        assert spec.params["embedder_base_url"] == "https://new.example.org"

    class Disconnected:
        elapsed = 0

        def monotonic(self):
            return self.elapsed

        def is_set(self):
            return self.elapsed > 15

        def wait(self, seconds):
            self.elapsed += seconds

    def offline(*args, **kwargs):
        raise httpx.ConnectError("offline")

    monkeypatch.setenv("AGENT_RUNTIME_URL", "http://runtime")
    monkeypatch.setattr(httpx.Client, "post", offline)
    for pvc in (False, True):
        cold = hashing_host(root, "a", "again", build, pvc=pvc)
        stopped = Disconnected()
        monkeypatch.setitem(ee["reconcile"].__globals__, "time", stopped)
        ee["reconcile"](cold, "control", stopped)
        if pvc:
            with closing(cold.server):
                assert cold.status()["applied_release_revision"] == 101
        else:
            assert cold.server is None and cold.status()["apply_state"] == "waiting"


@pytest.mark.parametrize("key", ["shadow_index.db_path", "markdown_store.root"])
def test_adopt_existing_sqlite_index_with_source_override(ee, base, build, tmp_path, key):
    pytest.importorskip("sqlite_vec", reason="EE vector index requires the local extra")
    root = tmp_path / "custom"
    db = root / "memory/.shadow/shadow.db" if key == "markdown_store.root" else root / "other.db"
    override = root if key == "markdown_store.root" else db
    with edit_deployment(base) as memory:
        memory["config_source"]["default"] = {
            "target": "yaml_defaults", "params": {"values": {key: str(override)}},
        }
    with closing(build()) as standalone:
        standalone.start()
        with listener(standalone.handler_cls()) as data:
            data.post("/v1/add", headers=DATA_AUTH, json={
                "scope": SCOPE, "content": "I prefer green tea.",
            }).raise_for_status()
    assert db.is_file()
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_vec'").fetchone()
    host = deployed_host(ee, base, build, pvc=False)
    assert host.status()["has_existing_vector_index"] is True
    with pytest.raises(EmbedderChange):
        host.apply_host_snapshot(1, "switch", {"embedder": dict(EMBEDDER, model="other")})


@pytest.mark.parametrize("consumer", ["shadow_index", "query_parser", "dedup"])
def test_template_rejects_nondefault_embedder_references(host, base, consumer):
    with edit_deployment(base) as memory:
        memory["embedder"]["search"] = "hashing"
        memory[consumer]["default"]["params"]["embedder"] = "search"
    with pytest.raises(ValidationError, match=r"embedder\.default"):
        host.apply_host_snapshot(1, "bind", {"embedder": EMBEDDER})
    assert host.server is None and host.applied == 0


@pytest.mark.parametrize("inline", [False, True])
def test_unbound_baseline_follows_index_embedder(ee, base, inline):
    with edit_deployment(base) as memory:
        spec = {"target": "hashing", "params": {"embedder_dim": 128}}
        if not inline:
            memory["embedder"]["search"] = spec
        for consumer in ("shadow_index", "query_parser", "dedup"):
            memory[consumer]["default"]["params"]["embedder"] = spec if inline else "search"
    identity, _ = ee["vector_baseline"](str(base))
    assert identity == dict(provider="hashing", model="hashing", dimension=128)


def test_template_accepts_inherited_parser_and_unused_named_embedder(host, base):
    with edit_deployment(base) as memory:
        memory["engine"]["default"] = "agent"
        del memory["query_parser"]
        memory["embedder"]["unused"] = "hashing"
    state = host.apply_host_snapshot(1, "bind", {"embedder": EMBEDDER})
    with closing(host.server):
        assert state["apply_state"] == "synced"


@pytest.mark.parametrize("params", [{}, None])
def test_agent_explicit_empty_params_skip_named_dependencies(ee, base, params):
    memory = yaml.safe_load(base.read_text())["memory_api"]
    memory["engine"]["default"] = {"target": "agent", "params": params}
    memory["retriever"]["default"]["params"]["memory_types"] = ["experience"]
    assert "memory_types" not in ee["_prepare_deployment"](memory, {})
    with pytest.raises(ValidationError, match="query_parser"):
        ee["_prepare_deployment"](memory, {"embedder": {}})


@pytest.mark.parametrize("owner", [None, "engine", "evolver"])
def test_shared_storage_template_follows_index_builder(ee, base, build, monkeypatch, owner):
    security = yaml.safe_load(base.read_text())["memory_api"]["security"]
    memory = {
        "security": security, "globals": {"write_document": False, "graph_enabled": False},
        "engine": {"default": "agent"},
    }
    if owner:
        target, params = "agent", {"index_builder": "chosen"}
        if owner == "evolver":
            target, params["dedup"] = "orchestrating", "default"
        memory[owner] = {"default": {"target": target, "params": params}}
        memory["constructor"] = {
            "chosen": {"target": "hybrid", "params": {"embedder": "search", "chunker": "default"}},
        }
        memory["embedder"] = {"search": {"target": "hashing", "params": {"embedder_dim": 128}}}
    base.write_text(yaml.safe_dump({"memory_api": memory}))
    monkeypatch.setenv("AGENT_MEMORY_VECTOR_INDEX", "false")
    host = deployed_host(ee, base, build, pvc=False)
    dimension = 128 if owner == "engine" else 64
    assert host.base_embedder == dict(provider="hashing", model="hashing", dimension=dimension)
    assert host.index_probe() is False
    if owner:
        with pytest.raises(ValidationError, match="constructor must reference"):
            host.apply_host_snapshot(1, "bind", {"embedder": EMBEDDER})
        return
    state = host.apply_host_snapshot(1, "bind", {"embedder": EMBEDDER})
    with closing(host.server):
        assert state["apply_state"] == "synced"
        assert host.source.context.lookup("embedder", "default").target == "openai"


def test_bound_embedder_still_requires_https(host, base):
    with edit_deployment(base) as memory:
        memory["embedder"]["default"] = {
            "target": "hashing", "params": {"embedder_ssl_verify": True},
        }
    with pytest.raises(ValidationError, match="https"):
        host.apply_host_snapshot(1, "bind", {"embedder": dict(EMBEDDER, base_url="http://example.org")})
    assert host.server is None


@pytest.mark.parametrize("bound", [False, True])
def test_effective_embedder_connection(ee, base, build, monkeypatch, bound):
    deployment = dict(model="deployment-model", base_url="https://deployment.example.org",
                      api_key="deployment-key")
    template = dict(model="template-model", base_url="https://template.example.org",
                    api_key="template-key")
    with edit_deployment(base) as memory:
        params = dict(
            embedder_model="base", embedder_ssl_verify=True, embedder_ssl_ca_cert=certifi.where(),
            embedder_timeout=17, embedder_max_retries=2, embedder_dim=128 if bound else 64,
        )
        memory["embedder"]["default"] = {"target": "openai", "params": params}
        memory["config_source"]["default"] = {
            "target": "yaml_defaults",
            "params": {"values": {"embedder." + k: v for k, v in deployment.items()}},
        }
    calls = []

    def client(**options):
        assert options["timeout"].read == 17 and options["max_retries"] == 2
        assert "http_client" in options

        def create(**request):
            calls.append(dict(model=request["model"], base_url=options["base_url"],
                              api_key=options["api_key"]))
            return SimpleNamespace(data=[
                SimpleNamespace(index=i, embedding=[0.1] * 64)
                for i in range(len(request["input"]))
            ])

        return SimpleNamespace(embeddings=SimpleNamespace(create=create),
                               close=options["http_client"].close)

    monkeypatch.setattr(openai, "OpenAI", client)
    host = deployed_host(ee, base, build, pvc=False)
    endpoint = dict(template, target="openai", dimension=64, enabled=True)
    state = host.apply_host_snapshot(1, "first", {"embedder": endpoint} if bound else {})
    expected = template if bound else deployment
    with closing(host.server), listener(host.server.handler_cls()) as data:
        active = host.source.context.lookup("embedder", "default").params
        assert active["embedder_ssl_ca_cert"] == certifi.where()
        if bound:
            rotated = dict(endpoint, api_key="pending-key")
            pending = host.apply_host_snapshot(2, "rotate", {"embedder": rotated})
            assert pending["restart_required_fields"] == ["embedder.api_key"]
        data.post("/v1/add", headers=DATA_AUTH, json={
            "scope": SCOPE, "content": "I prefer green tea.",
        }).raise_for_status()
        assert calls and all(call == expected for call in calls)
        assert state["embedder"] == dict(provider="openai", model=expected["model"], dimension=64)


@pytest.mark.parametrize("dimension", [True, -1, 1.5])
def test_invalid_deployment_dimension_cannot_be_saved(ee, base, build, dimension):
    with edit_deployment(base) as memory:
        memory["globals"]["embedder_dim"] = dimension
    host = deployed_host(ee, base, build)
    assert host.base_embedder is None
    with pytest.raises(EmbedderChange):
        host.apply_host_snapshot(1, "initial", {})
    assert not host.path.exists()


def test_vector_baseline_uses_registered_inspectors(ee, base):
    resolve_deployment_context({})
    layer = yaml.safe_load(base.read_text())
    memory = layer["memory_api"]
    memory["embedder"]["default"] = "bge_m3"
    base.write_text(yaml.safe_dump(layer))
    identity, _ = ee["vector_baseline"](str(base))
    assert identity == dict(provider="bge_m3", model="BAAI/bge-m3", dimension=1024)
    with EmbedderProducer.registration_scope(), ShadowIndexProducer.registration_scope():
        def unused(config):
            pytest.fail("inspection must not build plugins")

        EmbedderProducer.register("demo", config_inspectors={
            "vector_identity": lambda config: (config.name, 42),
        })(unused)
        ShadowIndexProducer.register("demo", config_inspectors={
            "vector_index_probe": lambda config: lambda: config.name == "default",
        })(unused)
        memory["embedder"]["default"] = "demo"
        memory["shadow_index"]["default"]["target"] = "demo"
        base.write_text(yaml.safe_dump(layer))
        identity, probe = ee["vector_baseline"](str(base))
        assert identity == dict(provider="demo", model="default", dimension=42)
        assert probe() is True
        EmbedderProducer.register("demo")(unused)
        assert ee["vector_baseline"](str(base))[0] is None


def test_vector_baseline_before_first_assembly(ee, base, tmp_path, monkeypatch):
    identity, probe = ee["vector_baseline"](str(base))
    assert identity == dict(provider="hashing", model="hashing", dimension=64)
    db = tmp_path / "memory/.shadow/shadow.db"
    assert probe() is False and not db.exists()
    db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE memory_vec (id INTEGER)")
        assert probe() is True
    db.write_bytes(b"invalid database")
    assert probe() is None
    # A path below a regular file cannot be inspected. It is not an empty data volume.
    base.write_text(base.read_text().replace(f"root: {tmp_path}", f"root: {db}"))
    assert ee["vector_baseline"](str(base))[1]() is None
    base.write_text("memory_api: {}")
    monkeypatch.delenv("AGENT_MEMORY_VECTOR_INDEX", raising=False)
    implicit, external = ee["vector_baseline"](str(base))
    assert implicit == identity and external() is None
    monkeypatch.setenv("AGENT_MEMORY_VECTOR_INDEX", "true")
    assert ee["vector_baseline"](str(base))[1]() is True


def test_offline_recovery_backs_off_without_delaying_reconcile(ee, build, tmp_path, monkeypatch):
    root = tmp_path / ".host"
    original = hashing_host(root, "pod", "uid", build)
    original.apply_host_snapshot(1, "good", {})
    original.server.close()
    attempts, polls = [], []

    def retry(owner, config):
        attempts.append(len(polls))
        if len(attempts) < 3:
            raise OSError("storage unavailable")
        return build(owner, config)

    def offline(*args, **kwargs):
        polls.append(1)
        raise httpx.ConnectError("offline")

    host = hashing_host(root, "pod", "new", retry)
    stopped = SimpleNamespace(is_set=lambda: bool(host.server) or len(polls) >= 50,
                              wait=lambda seconds: None, monotonic=lambda: len(polls))
    monkeypatch.setenv("AGENT_RUNTIME_URL", "http://runtime")
    monkeypatch.setattr(httpx.Client, "post", offline)
    monkeypatch.setitem(ee["reconcile"].__globals__, "time", stopped)
    ee["reconcile"](host, "control", stopped)
    with closing(host.server):
        assert attempts == [15, 17, 21] and host.applied == 1


def test_reconcile_requires_current_uid(ee, build, tmp_path, monkeypatch):
    host = hashing_host(tmp_path / ".host", "pod", "uid", build)
    release = dict(release_revision=1, snapshot_hash="initial", desired_config={})
    replies = [release, dict(release, pod_uid=None), dict(release, pod_uid=""),
               dict(release, pod_uid="old"), dict(release, require_pod_uid=False),
               dict(release, pod_uid=host.uid)]

    states = []

    def deliver(client, url, **kwargs):
        states.append((host.accepted, host.path.exists(), host.server is None))
        return httpx.Response(200, json=replies.pop(0), request=httpx.Request("POST", url))

    monkeypatch.setenv("AGENT_RUNTIME_URL", "http://runtime/")
    monkeypatch.setattr(httpx.Client, "post", deliver)
    stopped = SimpleNamespace(is_set=lambda: not replies, wait=lambda _: None)
    ee["reconcile"](host, "control", stopped)
    with closing(host.server):
        assert states == [(0, False, True)] * 6
        assert host.applied == host.accepted == 1


def test_reconcile_reports_state_and_recovers_after_outage(host, ee, monkeypatch):
    reports, intervals = [], []

    class Countdown:
        @staticmethod
        def is_set():
            return len(intervals) == 4

        @staticmethod
        def wait(seconds):
            intervals.append(seconds)

    def deliver(client, url, *, headers, json):
        reports.append((url, headers, json))
        tick = len(reports)
        if tick == 2:
            raise httpx.ConnectError("offline")
        body = {} if tick == 4 else dict(
            release_revision=tick, pod_uid="uid", snapshot_hash=str(tick),
            desired_config={"max_concurrent": 4 * tick},
        )
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setenv("AGENT_RUNTIME_URL", "http://runtime/")
    monkeypatch.setattr(httpx.Client, "post", deliver)
    try:
        ee["reconcile"](host, "control", Countdown())
        assert intervals == [30] * 4
        assert [item[2]["applied_release_revision"] for item in reports] == [0, 1, 1, 3]
        assert host.guard.max_concurrent == 12
        for url, headers, report in reports:
            assert url == "http://runtime/api/v1/config-plane/reconcile"
            assert headers == {"Authorization": "Bearer control"}
            assert report["pod_name"] == "pod" and report["pod_uid"] == "uid"
    finally:
        if host.server:
            host.server.close()
