# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Local Swarm Portal settings and optional video assembly."""

import asyncio
import json
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from threading import Thread

import pytest

from jiuwen_memory.api import (
    LocalTokenStore,
    PermissionDeniedError,
    Role,
    Scope,
    Surface,
    ValidationError,
    issue_token,
    new_request_context,
    token_digest,
)
from jiuwen_memory_entry.local.client import ServiceClient
from jiuwen_memory_entry.local.discovery import live_discovery
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.install import (
    Installation,
    _write_record,
    select_install,
    step_token,
)
from jiuwen_memory_entry.local.portal_agents import operator_url
from jiuwen_memory_entry.local.service import LocalService
from jiuwen_memory_entry.local.swarm_model import load_service_settings
from jiuwen_memory_entry.local.swarm_video import prepare_video
from tests.integration.jiuwen_memory_entry.local.test_portal_connections import (
    Browser,
    _create_task_project,
    running_service,
)

pytestmark = pytest.mark.integration


@contextmanager
def serving(home):
    """Exercise the service lifecycle and inspect only its published server."""
    service = LocalService(home)
    failures = []

    def run():
        try:
            service.serve()
        except Exception as error:
            failures.append(error)

    thread = Thread(target=run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while thread.is_alive() and time.monotonic() < deadline:
            if live_discovery(home) is not None:
                break
            time.sleep(0.01)
        assert not failures, failures
        assert live_discovery(home) is not None
        yield service.server
    finally:
        service.request_stop()
        thread.join(10)
        assert not thread.is_alive()


@pytest.fixture
def swarm_home(tmp_path):
    home = MemoryHome(tmp_path / "memory")
    init_home(
        home, document_root=home.root / "documents", swarm_managed=True,
        model=ModelSettings(
            llm_base_url="https://example.invalid/v1", llm_model="offline",
            use_hashing_embedder=True,
        ),
    )
    # The first reload happens while connect is still installing the host.
    _write_record(home, Installation(
        install_id="jiuwenswarm-alpha", host="jiuwenswarm", connector_id="jiuwenswarm-alpha",
        actor=Scope(org="local", user="alpha-member"), project="alpha",
    ))
    return home


def test_local_swarm_models_survive_reload_and_use_installed_scope(swarm_home):
    install = select_install(swarm_home, "jiuwenswarm")
    token = step_token(swarm_home, install)
    with closing(LocalTokenStore(str(swarm_home.data_dir / "tokens.db"))) as store:
        security = new_request_context(store.resolve(token), surface=Surface.HTTP)
    with serving(swarm_home) as server:
        assert not server.api.supports_video_ingest()
        models = server.video_library.models
        with pytest.raises(PermissionDeniedError):
            models.read(security)
        _write_record(swarm_home, replace(install, state="connected"))
        initial = models.read(security)
        assert set(initial["models"]) == {"vision", "asr", "embedding"}
        dimension = initial["models"]["embedding"]["dimension"]
        base = {
            "base_url": "https://example.invalid/v1", "api_key": "test-video-secret-key",
            "no_auth": False,
        }
        models.save({"version": initial["version"], "models": {
            "vision": dict(base, model="vision"),
            "asr": dict(base, model="speech", provider="token_plan",
                        base_url="https://example.invalid/api/v1"),
            "embedding": dict(base, model="vectors", provider="openai",
                              local_path="", dimension=dimension),
        }}, security)
        assert models.read(security)["requires_restart"]
    with serving(swarm_home) as server:
        assert server.api.supports_video_ingest()
        config = server.config.settings["memory_api"]
        assert config["embedder"]["default"]["params"]["embedder_model"] == "vectors"
        assert config["asr"]["video"]["target"] == "token_plan"
        assert "document_fact" in config["pipeline"]["default"]["params"]["profiles"]
        binding, = config["globals"]["video_archive"]["bindings"]
        assert Scope(**binding["scope"]) == Scope(
            org="local", user="alpha-member", space="alpha", agent="main_agent",
        )
        assert not server.video_library.models.read(security)["requires_restart"]
    assert "test-video-secret-key" not in swarm_home.service_config.read_text(encoding="utf-8")


@pytest.mark.parametrize("stage", ["configuration", "store", "credentials", "pipeline", "models"])
def test_local_swarm_video_failure_keeps_text_service(swarm_home, monkeypatch, caplog, stage):
    from jiuwen_memory_entry.http_server.__main__ import HttpServer

    def fail(*args, **kwargs):
        raise ValueError("private model detail")

    if stage == "configuration":
        (swarm_home.data_dir / "video-models.db").write_bytes(b"invalid SQLite database")
    elif stage == "store":
        def unavailable(*args, **kwargs):
            raise RuntimeError("private model detail")

        monkeypatch.setattr(
            "jiuwen_memory_entry.local.swarm_video.open_instance_overlay", unavailable
        )
    elif stage == "credentials":
        monkeypatch.setattr("jiuwen_memory_entry.local.swarm_video.VideoModels.startup", fail)
    elif stage == "pipeline":
        original = prepare_video

        def broken_video(home, memory):
            video = original(home, memory)
            video.memory["normalizer"]["default"] = "unregistered_video_plugin"
            return video

        monkeypatch.setattr("jiuwen_memory_entry.local.swarm_video.prepare_video", broken_video)
    else:
        monkeypatch.setattr(HttpServer, "configure_video_models", fail)
    token = issue_token()
    owner = Scope(org="local", user="text-owner")
    with closing(LocalTokenStore(str(swarm_home.data_dir / "tokens.db"))) as store:
        store.register("text-admin", token_digest(token), owner, Role.ADMIN)
    with serving(swarm_home) as server:
        assert server.configuration is not None
        assert server.video_library is None
        assert not server.api.supports_video_ingest()
        client = ServiceClient(live_discovery(swarm_home), token)
        code, units = client.post("/v1/add", {
            "scope": {"org": "local", "user": "text-owner"}, "content": "text fallback works",
        })
        assert code == 200, units
        code, unit = client.post("/v1/get", {
            "scope": {"org": "local", "user": "text-owner"}, "unit_id": units[0]["id"],
        })
        assert code == 200, unit
        assert unit["segments"][0]["content"] == "text fallback works"
    assert "Local video unavailable" in caplog.text
    assert "private model detail" not in caplog.text


def test_explicit_video_configuration_is_preserved(swarm_home):
    memory = load_service_settings(swarm_home)["memory_api"]
    memory["globals"]["video_archive"] = False
    assert prepare_video(swarm_home, memory) is None


@pytest.mark.parametrize("agent", ["", "main_agent"])
def test_operator_video_upload_uses_target_installation(swarm_home, tmp_path, agent):
    home = swarm_home
    owner = Scope(org="local", user="owner")
    token = issue_token()
    with closing(LocalTokenStore(str(home.data_dir / "tokens.db"))) as store:
        store.register("admin", token_digest(token), owner, Role.ADMIN)
    with running_service(home, tmp_path / "service.log") as discovery:
        admin = ServiceClient(discovery, token)
        project = _create_task_project(home, discovery, admin, owner, "alpha")
        browser = Browser(f"http://127.0.0.1:{discovery.port}")
        browser.bootstrap(operator_url(
            home, target_install_id=project.install.install_id, agent=agent,
        ))
        path = "portal-videos/resources"
        body = {"name": "sample.mp4", "size": 123}
        assert browser.call(path, body)[0] == 400
        _save_video(browser)
        code, result = browser.call(path, body)
        assert code == 201, result
        with closing(LocalTokenStore(str(home.data_dir / "tokens.db"))) as store:
            store.revoke(project.install.install_id)
        assert browser.call(path, body)[0] == 403


def test_multiple_installs_skip_video_with_diagnostic(swarm_home, caplog):
    install = select_install(swarm_home, "jiuwenswarm")
    _write_record(swarm_home, replace(
        install, install_id="jiuwenswarm-bravo", actor=Scope(org="local", user="bravo"),
    ))
    with serving(swarm_home) as server:
        assert server.configuration is not None
        assert server.video_library is None
    assert "multiple Swarm installations" in caplog.text


def test_embedding_keeps_dependency_options(swarm_home):
    from jiuwen_memory_entry.portal.video_impl.document_embedding import _configure_embedding

    memory = load_service_settings(swarm_home)["memory_api"]
    memory["embedder"]["default"] = {"target": "openai", "params": {
        "tokenizer": "default", "embedder_max_batch": 8, "embedder_model": "old",
    }}
    _configure_embedding(memory, {
        "dimension": 1024, "provider": "openai", "model": "new",
        "base_url": "https://example.invalid/v1", "api_key": "",
    }, 1024)
    params = memory["embedder"]["default"]["params"]
    assert params["tokenizer"] == "default"
    assert params["embedder_max_batch"] == 8
    assert params["embedder_model"] == "new"


def _browser(home, install_id):
    browser = Browser(f"http://127.0.0.1:{live_discovery(home).port}")
    browser.bootstrap(operator_url(home, target_install_id=install_id))
    return browser


def _video_request(browser, path, data=None):
    from urllib.error import HTTPError
    from urllib.request import Request

    headers = {"Origin": browser.base, "X-Memory-Portal-Browser": "1"}
    if browser.session_token:
        headers["X-Memory-Portal-Session"] = browser.session_token
    if data is not None:
        headers["Content-Type"] = "application/octet-stream"
    request = Request(
        f"{browser.base}/v1/portal-videos/{path}", data=data, headers=headers,
        method="GET" if data is None else "PUT",
    )
    try:
        with browser.opener.open(request, timeout=10) as response:
            return response.status, json.load(response)
    except HTTPError as response:
        with response:
            return response.status, json.load(response)


def _save_video(browser, model="vision"):
    code, settings = _video_request(browser, "settings")
    assert code == 200, settings
    base = {"base_url": "https://example.invalid/v1", "api_key": "", "no_auth": True}
    code, saved = browser.call("portal-videos/settings", {
        "version": settings["version"],
        "models": {"vision": dict(base, model=model), "asr": dict(base, model="speech")},
    })
    assert code == 200, saved
    return saved


def _video_sample(tmp_path):
    import shutil
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg is required")
    path = tmp_path / "sample.mp4"
    subprocess.run([
        ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=160x90:d=2",
        "-f", "lavfi", "-i", "sine=duration=2", "-c:v", "libx264", "-c:a", "aac", str(path),
    ], check=True, timeout=15, capture_output=True)
    return path.read_bytes()


def _offline_models(monkeypatch, calls):
    from jiuwen_memory.common.llm.llm_impl.openai_llm import OpenAILLM
    from jiuwen_memory.common.normalizer.normalizer_impl.video_asr import (
        OpenAITranscriptionVideoAsr,
    )

    def transcribe(self, audio_path, **kwargs):
        calls.append(audio_path)
        return [{"start": "0", "end": "2", "text": "sunset"}]

    def chat(self, messages, **kwargs):
        if isinstance(messages[-1].content, list):
            calls.append("vision")
        return json.dumps({
            "visual_summary": "scarlet sunset", "detailed_caption": "scarlet sunset",
            "environment": "studio", "topic": "sunset", "tags": ["sunset"],
            "segmentation_confidence": "high",
            "chapters": [{"chapter_id": 1, "start_time": "00:00:00",
                          "title": "sunset", "summary": "sunset"}],
            "topic_label": "sunset", "full_narrative": "scarlet sunset",
            "semantic_inference": "", "event_identity": "sunset", "event_summary": "sunset",
            "entities": [], "open_questions": [], "delta": "init",
            "category": "other", "narrative_summary": "scarlet sunset",
        })

    monkeypatch.setattr(OpenAITranscriptionVideoAsr, "transcribe", transcribe)
    monkeypatch.setattr(OpenAILLM, "chat", chat)


def _submit_video(browser, data, expected="succeeded"):
    code, resource = browser.call("portal-videos/resources", {
        "name": "sample.mp4", "size": len(data),
    })
    assert code == 201, resource
    path = f"resources/{resource['id']}"
    code, receipt = _video_request(browser, f"{path}/content", data)
    assert code == 200, receipt
    return path, _parse_video(browser, path, expected)


def _parse_video(browser, path, expected):
    code, receipt = browser.call(f"portal-videos/{path}/ingest", {})
    assert code == 202, receipt
    assert not receipt.get("error"), "retry should not report the previous failure"
    deadline = time.monotonic() + 25
    while True:
        code, detail = _video_request(browser, path)
        assert code == 200, detail
        if detail["parse_state"] not in {"pending", "running"}:
            break
        assert time.monotonic() < deadline, detail
        time.sleep(0.05)
    assert detail["parse_state"] == expected, detail
    return detail


@contextmanager
def _video_project(home):
    owner = Scope(org="local", user="owner")
    token = issue_token()
    with closing(LocalTokenStore(str(home.data_dir / "tokens.db"))) as store:
        store.register("admin", token_digest(token), owner, Role.ADMIN)
    with serving(home) as server:
        discovery = live_discovery(home)
        admin = ServiceClient(discovery, token)
        project = _create_task_project(home, discovery, admin, owner, "alpha")
        browser = _browser(home, project.install.install_id)
        yield server, browser, project, owner, token


def test_video_failure_codes_and_retry(swarm_home, tmp_path, monkeypatch):
    from jiuwen_memory.common.errors import LLMServiceError
    from jiuwen_memory.common.llm.llm_impl.openai_llm import OpenAILLM
    from jiuwen_memory.common.normalizer.normalizer_impl.video_asr import (
        OpenAITranscriptionVideoAsr,
    )

    def reject_audio(*args, **kwargs):
        raise TimeoutError("private-audio-path?token=secret")

    def reject_video(self, messages, **kwargs):
        if isinstance(messages[-1].content, list):
            raise LLMServiceError(401)
        return chat(self, messages, **kwargs)

    data = _video_sample(tmp_path)
    _offline_models(monkeypatch, [])
    chat = OpenAILLM.chat
    with _video_project(swarm_home) as (_, browser, *_):
        _save_video(browser)
        with monkeypatch.context() as failure:
            failure.setattr(OpenAITranscriptionVideoAsr, "transcribe", reject_audio)
            path, detail = _submit_video(browser, data, "failed")
            assert detail["error"] == "video_asr_timeout", detail
            assert "private-audio-path" not in json.dumps(detail)
        with monkeypatch.context() as failure:
            failure.setattr(OpenAILLM, "chat", reject_video)
            detail = _parse_video(browser, path, "failed")
            assert detail["error"] == "video_vision_auth", detail
            code, listing = _video_request(browser, "resources")
            assert code == 200 and listing["items"][0]["error"] == detail["error"], listing
        assert _parse_video(browser, path, "succeeded")["error"] is None


def test_connected_local_provider_uses_hot_video_models(swarm_home, tmp_path, monkeypatch):
    from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import AgentMemoryMemoryProvider

    data = _video_sample(tmp_path)
    _offline_models(monkeypatch, [])

    async def submit_before_and_after_configuration(browser, project):
        provider = AgentMemoryMemoryProvider(
            connection="local", install_id=project.install.install_id,
            local_home=str(swarm_home.root),
        )
        tool = "agent_memory_video_submit"
        status = "agent_memory_video_status"

        def video_tools():
            return {tool, status} & {item["name"] for item in provider.get_tool_schemas()}

        try:
            await provider.initialize(agent_id="main_agent", session_id="")
            assert not video_tools()
            assert tool not in provider.system_prompt_block()
            assert status not in provider.system_prompt_block()
            directory, = (swarm_home.data_dir / "video-imports").iterdir()
            path = directory / "chat.mp4"
            path.write_bytes(data)
            args = {"uri": path.as_uri(), "project": "alpha"}
            denied = json.loads(await provider.handle_tool_call(tool, args))
            assert denied["success"] is False
            assert "Enable video and ASR" in denied["error"]
            assert not video_tools()
            saved = _save_video(browser)
            await provider.initialize(agent_id="main_agent", session_id="")
            assert video_tools() == {tool, status}
            job = json.loads(await provider.handle_tool_call(tool, args))
            assert job.get("job_id"), job
            assert video_tools() == {tool, status}
            code, disabled = browser.call("portal-videos/settings", {
                "version": saved["version"], "models": {"asr": {"enabled": False}},
            })
            assert code == 200, disabled
            await provider.initialize(agent_id="main_agent", session_id="")
            assert video_tools() == {status}
            denied = json.loads(await provider.handle_tool_call(tool, args))
            assert denied["success"] is False and "Enable video and ASR" in denied["error"]
            assert video_tools() == {status}
            assert tool not in provider.system_prompt_block()
            assert status in provider.system_prompt_block()
            query = {"job_id": job["job_id"]}
            previous = json.loads(await provider.handle_tool_call(status, query))
            assert previous.get("job_id") == job["job_id"], previous
            code, restored = browser.call("portal-videos/settings", {
                "version": disabled["version"], "models": {"asr": {"enabled": True}},
            })
            assert code == 200, restored
            another = directory / "restored.mp4"
            another.write_bytes(data)
            restored_job = json.loads(await provider.handle_tool_call(
                tool, {**args, "uri": another.as_uri()},
            ))
            assert restored_job.get("job_id"), restored_job
            assert restored_job["job_id"] != job["job_id"]
            assert video_tools() == {tool, status}
        finally:
            await provider.shutdown()

    with _video_project(swarm_home) as (_, browser, project, _, _):
        asyncio.run(submit_before_and_after_configuration(browser, project))


def test_swarm_local_portal_video_round_trip(swarm_home, tmp_path, monkeypatch):
    home = swarm_home
    data = _video_sample(tmp_path)
    calls = []
    _offline_models(monkeypatch, calls)
    with _video_project(home) as (server, browser, project, owner, token):
        initial = _video_request(browser, "settings")[1]
        assert initial["models"]["embedding"]["provider"] == "hashing"
        assert initial["video_hot_update"]
        assert not _save_video(browser)["requires_restart"]
        assert server.api.supports_video_ingest()
        path, detail = _submit_video(browser, data)
        assert detail["scope"]["space"] == "alpha"
        assert any("scarlet" in item["content"] for item in detail["memories"])
        assert "vision" in calls and any(item != "vision" for item in calls)
        assert all(not item.exists() for item in calls if item != "vision")
        discovery = live_discovery(home)
        client = ServiceClient(discovery, project.token)
        unit_id = detail["memories"][0]["id"]
        code, unit = client.post("/v1/get", {"scope": detail["scope"], "unit_id": unit_id})
        assert code == 200 and unit["id"] == unit_id, unit
        code, result = client.post("/v1/search", {
            "context": {"scope": detail["scope"]}, "query": "scarlet sunset", "top_k": 5,
        })
        assert code == 200, result
        ids = {memory["id"] for memory in detail["memories"]}
        assert any(item["unit_id"] in ids for item in result["items"]), result
        admin = ServiceClient(discovery, token)
        other = _create_task_project(home, discovery, admin, owner, "bravo")
        outsider = _browser(home, other.install.install_id)
        assert _video_request(outsider, path)[0] in {403, 404}
        assert _video_request(outsider, "settings")[0] == 403
        assert ServiceClient(discovery, other.token).post(
            "/v1/get", {"scope": detail["scope"], "unit_id": unit_id},
        )[0] in {403, 404}


def _connected(home):
    install = select_install(home, "jiuwenswarm")
    _write_record(home, replace(install, state="connected"))
    token = step_token(home, install)
    with closing(LocalTokenStore(str(home.data_dir / "tokens.db"))) as store:
        return new_request_context(store.resolve(token), surface=Surface.HTTP)


def _embedding(**changes):
    return {
        "provider": "openai", "model": "vectors", "base_url": "https://example.invalid/v1",
        "local_path": "", "dimension": 1024, "api_key": "key-a", "no_auth": False, **changes,
    }


def _save_embedding(models, security, **changes):
    return models.save({
        "version": models.read(security)["version"], "models": {"embedding": _embedding(**changes)},
    }, security)


def test_swarm_lexical_index_uses_saved_embedding_for_semantic_search(swarm_home, monkeypatch):
    import yaml

    from jiuwen_memory.common.embedder.embedder_impl.openai_embedder import OpenAIEmbedder

    embedded = []

    def embed(self, texts):
        embedded.extend(texts)
        return [[1.0] * 1024 for _ in texts]

    monkeypatch.setattr(OpenAIEmbedder, "embed", embed)
    scope = {"org": "local", "user": "owner"}
    token = issue_token()
    with closing(LocalTokenStore(str(swarm_home.data_dir / "tokens.db"))) as store:
        store.register("admin", token_digest(token), Scope(**scope), Role.ADMIN)

    settings = yaml.safe_load(swarm_home.service_config.read_text(encoding="utf-8"))
    memory = settings["memory_api"]
    memory["globals"]["vector_enabled"] = False
    memory["shadow_index"]["default"]["params"].pop("embedder")
    original = yaml.safe_dump(settings)
    swarm_home.service_config.write_text(original, encoding="utf-8")
    security = _connected(swarm_home)
    with serving(swarm_home) as server:
        runtime = server.config.settings["memory_api"]
        assert "embedder" not in runtime["shadow_index"]["default"]["params"]
        models = server.video_library.models
        assert models.read(security)["models"]["embedding"]["provider"] == "hashing"
        client = ServiceClient(live_discovery(swarm_home), token)
        code, units = client.post("/v1/add", {"scope": scope, "content": "historical cedar"})
        assert code == 200 and units, units
        assert _save_embedding(models, security)["embedding_requires_restart"]
    with serving(swarm_home) as server:
        runtime = server.config.settings["memory_api"]
        assert runtime["shadow_index"]["default"]["params"]["embedder"] == "default"
        assert runtime["embedder"]["default"]["params"]["embedder_model"] == "vectors"
        assert runtime["globals"]["vector_enabled"] is False
        client = ServiceClient(live_discovery(swarm_home), token)
        code, units = client.post("/v1/add", {"scope": scope, "content": "scarlet maple"})
        assert code == 200 and units, units
        embedded.clear()
        code, result = client.post("/v1/search", {
            "context": {"scope": scope}, "query": "autumn foliage", "top_k": 5,
        })
        assert code == 200 and "autumn foliage" in embedded, result
        assert result["items"], "semantic matches must not require literal keyword overlap"
        code, history = client.post("/v1/search", {
            "context": {"scope": scope}, "query": "historical cedar", "top_k": 5,
        })
        assert code == 200 and "historical cedar" in json.dumps(history["items"]), history
    assert swarm_home.service_config.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("first", ["vision", "asr"])
def test_swarm_live_model_pair_controls_upload(swarm_home, first, monkeypatch):
    security = _connected(swarm_home)
    with serving(swarm_home) as server:
        # This case only checks the gate. The MP4 round trip exercises the real tools.
        monkeypatch.setattr("jiuwen_memory.control.video_archive_impl.library.shutil.which",
                            lambda name: name)
        models = server.video_library.models
        browser = _browser(swarm_home, "jiuwenswarm-alpha")

        def save(name, **fields):
            result = models.save({
                "version": models.read(security)["version"], "models": {name: fields},
            }, security)
            assert not result["video_requires_restart"]
            return _video_request(browser, "capabilities")[1]

        def configure(name, model):
            return save(name, model=model, base_url="https://example.invalid/v1",
                        api_key="", no_auth=True, enabled=True)

        initial = _video_request(browser, "capabilities")[1]
        assert not initial["upload_enabled"] and not initial["parse_enabled"]
        assert {"vision_disabled", "asr_disabled"} <= set(initial["missing"])
        second = "asr" if first == "vision" else "vision"
        caps = configure(first, "one")
        assert not caps["upload_enabled"] and not caps["parse_enabled"]
        assert f"{second}_disabled" in caps["missing"]
        assert f"{first}_disabled" not in caps["missing"]
        assert configure(second, "two")["parse_enabled"]
        assert configure(first, "replacement")["parse_enabled"]
        assert not save(first, enabled=False)["upload_enabled"]
        assert browser.call("portal-videos/resources", {"name": "sample.mp4", "size": 1})[0] == 400
        assert save(first, enabled=True)["parse_enabled"]


def test_shared_index_rejects_model_changes_but_accepts_rotation(swarm_home, monkeypatch):
    from jiuwen_memory.common.embedder.embedder_impl.openai_embedder import OpenAIEmbedder

    monkeypatch.setattr(OpenAIEmbedder, "embed", lambda self, texts: [[1.0] * 1024 for _ in texts])
    security = _connected(swarm_home)
    scope = {"org": "local", "user": "owner"}
    token = issue_token()
    with closing(LocalTokenStore(str(swarm_home.data_dir / "tokens.db"))) as store:
        store.register("admin", token_digest(token), Scope(**scope), Role.ADMIN)
    with serving(swarm_home) as server:
        _save_embedding(server.video_library.models, security)
    with serving(swarm_home) as server:
        client = ServiceClient(live_discovery(swarm_home), token)
        code, units = client.post("/v1/add", {"scope": scope, "content": "scarlet maple"})
        assert code == 200 and units, units
        models = server.video_library.models
        before = models.read(security)
        for changes in ({"model": "other"}, {"base_url": "https://other.invalid/v1"},
                        {"dimension": 256}):
            with pytest.raises(ValidationError, match="index|dimension"):
                _save_embedding(models, security, **changes)
        assert models.read(security) == before
        _save_embedding(models, security, api_key="key-b")
    with serving(swarm_home) as server:
        settings = server.config.settings["memory_api"]["embedder"]["default"]["params"]
        assert settings["embedder_model"] == "vectors"
        assert settings["embedder_api_key"] == "key-b"
        client = ServiceClient(live_discovery(swarm_home), token)
        code, result = client.post("/v1/search", {
            "context": {"scope": scope}, "query": "scarlet maple", "top_k": 5,
        })
        assert code == 200 and result["items"], result


@pytest.mark.parametrize("stage", ["asr", "vision", "normalizer", "settings"])
def test_repair_video_without_changing_embedding(swarm_home, monkeypatch, stage, caplog):
    from jiuwen_memory.common.normalizer.normalizer_impl import video_normalizer
    from jiuwen_memory_entry.http_server.__main__ import HttpServer

    security = _connected(swarm_home)
    install_id = "jiuwenswarm-alpha"
    with serving(swarm_home) as server:
        _save_embedding(server.video_library.models, security)
        _save_video(_browser(swarm_home, install_id))

    def fail(*args, **kwargs):
        raise RuntimeError("model-private-data")

    with monkeypatch.context() as patch:
        if stage == "asr":
            patch.setattr(video_normalizer.VideoAsrProducer, "dep", fail)
        elif stage == "vision":
            original = video_normalizer.LlmProducer.dep

            def resolve(config, name=None, *args, **kwargs):
                if name == "vlm_port":
                    fail()
                return original(config, name, *args, **kwargs)

            patch.setattr(video_normalizer.LlmProducer, "dep", staticmethod(resolve))
        elif stage == "normalizer":
            patch.setattr(video_normalizer, "VideoNormalizer", fail)
        else:
            configure = HttpServer.configure_video_models

            def reject_live(self, *args, **kwargs):
                if self.video_library is not None:
                    fail()
                return configure(self, *args, **kwargs)

            patch.setattr(HttpServer, "configure_video_models", reject_live)
        with serving(swarm_home) as server:
            assert not server.api.supports_video_ingest()
            browser = _browser(swarm_home, install_id)
            assert _video_request(browser, "capabilities")[1]["available"] is False
            config = server.config.settings["memory_api"]["embedder"]["default"]["params"]
            assert config["embedder_model"] == "vectors"
            assert config["embedder_base_url"] == "https://example.invalid/v1"
            assert config["embedder_api_key"] == "key-a"
            assert _video_request(browser, "settings")[1]["recovery"]
            assert _save_video(browser, "repaired")["requires_restart"]
    with serving(swarm_home) as server:
        assert server.api.supports_video_ingest()
        result = server.video_library.models.read(security)
        assert not result["recovery"]
        assert result["models"]["vision"]["model"] == "repaired"
    assert "model-private-data" not in caplog.text


def test_settings_recheck_install_and_token(swarm_home):
    security = _connected(swarm_home)
    install = select_install(swarm_home, "jiuwenswarm")
    with serving(swarm_home) as server:
        models = server.video_library.models
        assert models.read(security)
        other = replace(install, install_id="jiuwenswarm-other", connector_id="other")
        _write_record(swarm_home, other)
        token = step_token(swarm_home, other)
        with closing(LocalTokenStore(str(swarm_home.data_dir / "tokens.db"))) as store:
            outsider = new_request_context(store.resolve(token), surface=Surface.HTTP)
            with pytest.raises(PermissionDeniedError):
                models.read(outsider)
            with pytest.raises(PermissionDeniedError):
                _save_embedding(models, outsider)
            changes = (replace(install, project="other"), replace(install, state="disconnected"))
            for changed in changes:
                _write_record(swarm_home, changed)
                with pytest.raises(PermissionDeniedError):
                    models.read(security)
            _write_record(swarm_home, install)
            store.revoke(install.install_id)
            with pytest.raises(PermissionDeniedError):
                _save_embedding(models, security)


def test_core_failure_is_not_retried_as_video(swarm_home, monkeypatch, caplog):
    attempts = []

    def fail(*args, **kwargs):
        attempts.append(1)
        raise RuntimeError("base storage unavailable")

    monkeypatch.setattr(LocalService, "_assemble_runtime", fail)
    with pytest.raises(RuntimeError, match="base storage"):
        LocalService(swarm_home).serve()
    assert attempts == [1]
    assert "Local video unavailable" not in caplog.text


def test_index_is_rechecked_after_saving_before_restart(swarm_home):
    security = _connected(swarm_home)
    scope = {"org": "local", "user": "owner"}
    token = issue_token()
    with closing(LocalTokenStore(str(swarm_home.data_dir / "tokens.db"))) as store:
        store.register("admin", token_digest(token), Scope(**scope), Role.ADMIN)
    with serving(swarm_home) as server:
        _save_embedding(server.video_library.models, security)
        client = ServiceClient(live_discovery(swarm_home), token)
        code, units = client.post("/v1/add", {"scope": scope, "content": "silver birch"})
        assert code == 200 and units
    with serving(swarm_home) as server:
        result = server.video_library.models.read(security)
        assert result["embedding_rejected"]
        assert result["models"]["embedding"]["provider"] == "hashing"
        client = ServiceClient(live_discovery(swarm_home), token)
        code, result = client.post("/v1/search", {
            "context": {"scope": scope}, "query": "silver birch", "top_k": 5,
        })
        assert code == 200 and result["items"], result


def test_damaged_video_config_preserves_active_embedding_and_damaged_bytes(swarm_home):
    security = _connected(swarm_home)
    with serving(swarm_home) as server:
        _save_embedding(server.video_library.models, security)
    with serving(swarm_home) as server:
        assert server.config.settings["memory_api"]["embedder"]["default"]["target"] == "openai"
    damaged = swarm_home.data_dir / "video-models.db"
    damaged.write_bytes(b"damaged database")
    with serving(swarm_home) as server:
        assert server.video_library is None
        config = server.config.settings["memory_api"]["embedder"]["default"]["params"]
        assert config["embedder_model"] == "vectors"
        assert config["embedder_api_key"] == "key-a"
    assert damaged.read_bytes() == b"damaged database"


def test_connected_swarm_media_defaults_follow_host_until_portal_override(swarm_home):
    install = select_install(swarm_home, "jiuwenswarm")
    token = step_token(swarm_home, install)
    with closing(LocalTokenStore(str(swarm_home.data_dir / "tokens.db"))) as store:
        security = new_request_context(store.resolve(token), surface=Surface.HTTP)
    with serving(swarm_home) as server:
        client = ServiceClient(live_discovery(swarm_home), token)
        slot = {"model": "one", "base_url": "https://example.invalid/v1",
                "api_key": "test-media-key", "no_auth": False, "enabled": True}
        host = {"vision": dict(slot, provider="openai"),
                "asr": dict(slot, provider="openai_transcription")}
        path = "/local/swarm/model-defaults"
        assert client.post(path, {"media": host})[0] == 403
        _write_record(swarm_home, replace(install, state="connected"))
        client.update_media_defaults({"asr": {"enabled": False}})
        models = server.video_library.models
        assert not models.read(security)["models"]["asr"]["enabled"]
        client.update_media_defaults(host)
        first = models.read(security)
        assert first["models"]["vision"]["model"] == "one"
        assert first["models"]["asr"]["key_configured"]
        assert "test-media-key" not in json.dumps(first)
        client.update_media_defaults({"vision": dict(
            host["vision"], model=" one ",
            base_url=" https://example.invalid/v1 ", api_key=" test-media-key ",
        )})
        without_key = {k: v for k, v in host["asr"].items() if k != "api_key"}
        client.update_media_defaults({"asr": without_key})
        assert models.read(security)["version"] == first["version"]
        for enabled in (False, True):
            client.update_media_defaults({"asr": {"enabled": enabled}})
            first = models.read(security)
            assert first["models"]["asr"]["enabled"] is enabled
            client.update_media_defaults({"asr": {"enabled": enabled}})
            assert models.read(security)["version"] == first["version"]
        toggle = {"version": first["version"], "models": {"vision": {"enabled": False}}}
        models.save(toggle, security)
        first = models.read(security)
        assert not first["models"]["vision"]["enabled"]
        assert not first["video_requires_restart"]
        assert not first["requires_restart"]
        models.save({"version": first["version"], "models": {
            "vision": dict(host["vision"], model="manual"),
        }}, security)
        client.update_media_defaults({name: dict(item, model="two") for name, item in host.items()})
        updated = models.read(security)["models"]
        assert updated["vision"]["model"] == "manual"
        assert updated["asr"]["model"] == "two"
        client.update_media_defaults({"asr": {"enabled": False}})
        assert not models.read(security)["models"]["asr"]["enabled"]
