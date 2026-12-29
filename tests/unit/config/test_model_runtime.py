"""Actual LLM wrappers, frozen configuration and encrypted persistence; only HTTP SDK is fake."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from threading import Condition, Event, Lock
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import assemble_managed_runtime
from jiuwen_memory.common.errors import ConflictError, ValidationError
from jiuwen_memory.common.llm.base import LlmProducer
from jiuwen_memory.common.type_def import ChatMessage
from jiuwen_memory.config.overlay_store import SQLiteOverlayStore

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("target", ["openai", "dashscope"])
def test_late_nonshared_models_use_entire_applied_snapshot(
    tmp_path, clients, managed_models, target,
):
    runtime = assemble_managed_runtime(
        {"llm": {"default": {
            "target": target, "new_instance": True,
            "params": {
                "llm_model": "old", "llm_api_key": "old-synthetic-key", "llm_max_tokens": 23,
                "llm_context_window": 8192,
            },
        }}},
        store=SQLiteOverlayStore(tmp_path / "config.db"),
        llm_instances=["default"], authorize=lambda sec, op: True,
    )
    try:
        resolve = LlmProducer.bind_named("default", managed_models[0].source.context)
        assert runtime.configuration.save(0, {
            "llm.default.params.llm_model": "new",
            "llm.default.params.llm_api_key": "new-synthetic-key",
            "llm.default.params.llm_max_tokens": 71,
            "llm.default.params.llm_temperature": 0.7,
            "llm.default.params.llm_timeout": 11,
            "llm.default.params.llm_max_retries": 2,
        }, security=object())["applied"]
        first, second = resolve(), resolve()
        assert first is not second, "new_instance must still produce distinct handles"
        for handle in (first, second):
            assert handle.context_window == 8192
            assert handle.output_token_limit == 71
            assert handle.max_output_tokens is None
            with handle.lease() as model:
                model.max_output_tokens = 4096
            assert handle.max_output_tokens == 4096
            assert handle.chat([ChatMessage(role="user", content="hello")]) == "new"
            client = clients[0][-1]
            assert client.settings["api_key"] == "new-synthetic-key"
            assert client.settings["timeout"].read == 11
            assert client.settings["max_retries"] == 2
            assert client.last_request["max_tokens"] == 71
            assert client.last_request["temperature"] == 0.7
        assert runtime.configuration.save(
            1, {"llm.default.target": "echo"}, security=object()
        )["applied"]
        assert resolve().chat([ChatMessage(role="user", content="echo text")]) == "echo text"
    finally:
        runtime.close()


def test_connection_test_uses_draft_without_persisting_or_switching_runtime(
    tmp_path, clients, managed_models,
):
    path = tmp_path / "config.db"
    runtime = runtime_at(path)
    try:
        handle = managed_models[-1]
        assert handle.chat([ChatMessage(role="user", content="hello")]) == "old"
        old_client = clients[0][-1]
        assert runtime.configuration.read(security=object())["version"] == 0
        result = runtime.configuration.test_model(
            "default",
            {
                "llm.default.params.llm_model": "draft-model",
                "llm.default.params.llm_base_url": "https://draft.invalid/v1",
                "llm.default.params.llm_api_key": "draft-synthetic-key",
            },
            security=object(),
        )
        assert result == {"ok": True}
        draft_client = clients[0][-1]
        assert draft_client is not old_client
        assert draft_client.closed
        assert draft_client.settings["api_key"] == "draft-synthetic-key"
        assert draft_client.settings["base_url"] == "https://draft.invalid/v1"
        assert draft_client.last_request["model"] == "draft-model"
        assert draft_client.last_request["max_tokens"] == 1
        snapshot = SQLiteOverlayStore(path).read()
        assert snapshot.version == 0 and snapshot.values == {}
        assert b"draft-synthetic-key" not in path.read_bytes()
        assert not old_client.closed
        assert handle.chat([ChatMessage(role="user", content="hello")]) == "old"
        assert old_client.last_request["model"] == "old"
    finally:
        runtime.close()


def test_connection_test_uses_saved_key_for_unchanged_endpoint_and_restore(
    tmp_path, clients, managed_models,
):
    runtime = runtime_at(tmp_path / "config.db")
    try:
        saved_endpoint = {
            "llm.default.params.llm_model": "saved-model",
            "llm.default.params.llm_base_url": "https://saved.invalid/v1",
            "llm.default.params.llm_api_key": "saved-synthetic-key",
        }
        assert runtime.configuration.save(0, saved_endpoint, security=object()) == {
            "version": 1, "applied": True,
        }
        result = runtime.configuration.test_model(
            "default",
            {"llm.default.params.llm_model": "draft-model"},
            security=object(),
        )
        assert result == {"ok": True}
        tested = clients[0][-1]
        assert tested.settings["api_key"] == "saved-synthetic-key"
        assert tested.settings["base_url"] == "https://saved.invalid/v1"
        assert tested.last_request["model"] == "draft-model"
        assert tested.closed
        assert runtime.configuration.read(security=object())["version"] == 1
        result = runtime.configuration.test_model(
            "default", {}, restore=list(saved_endpoint), security=object(),
        )
        assert result == {"ok": True}
        restored = clients[0][-1]
        assert restored.settings["api_key"] == "old-synthetic-key"
        assert restored.settings["base_url"] == "https://old.invalid/v1"
        assert restored.last_request["model"] == "old"
        assert restored.closed
        assert runtime.configuration.read(security=object())["version"] == 1
    finally:
        runtime.close()


def test_connection_test_failure_is_sanitized_and_closes_temporary_client(
    tmp_path, clients, managed_models, monkeypatch,
):
    import openai

    runtime = runtime_at(tmp_path / "config.db")
    try:
        handle = managed_models[-1]
        assert handle.chat([ChatMessage(role="user", content="hello")]) == "old"
        failing = []

        class FailingClient:
            def __init__(self, **kwargs):
                self.settings = kwargs
                self.closed = False
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
                failing.append(self)

            @staticmethod
            def create(**kwargs):
                raise RuntimeError("synthetic provider down")

            def close(self):
                self.closed = True

        monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: FailingClient(**kwargs))
        result = runtime.configuration.test_model(
            "default", {"llm.default.params.llm_model": "bad"}, security=object(),
        )
        assert result == {"ok": False}
        assert failing and failing[-1].closed
        assert SQLiteOverlayStore(tmp_path / "config.db").read().version == 0
        assert not any(client.closed for client in clients[0])
        assert handle.chat([ChatMessage(role="user", content="hello")]) == "old"
    finally:
        runtime.close()


def test_connection_test_releases_service_lock_before_health_check(
    tmp_path, clients, managed_models,
):
    runtime = runtime_at(tmp_path / "config.db")
    try:
        handle = managed_models[-1]
        assert handle.chat([ChatMessage(role="user", content="hello")]) == "old"
        _, entered, release = clients
        with ThreadPoolExecutor(2) as executor:
            testing = executor.submit(
                runtime.configuration.test_model,
                "default",
                {"llm.default.params.llm_model": "blocked"},
                security=object(),
            )
            assert entered.wait(5), "temporary health client must start the probe"
            reading = executor.submit(runtime.configuration.read, security=object())
            try:
                view = reading.result(timeout=2)
            finally:
                release.set()
            assert testing.result(timeout=5) == {"ok": True}
        assert view["version"] == 0
        assert SQLiteOverlayStore(tmp_path / "config.db").read().version == 0
        assert handle.chat([ChatMessage(role="user", content="hello")]) == "old"
    finally:
        release.set()
        runtime.close()


def test_connection_test_requires_complete_draft_endpoint(
    tmp_path, clients, managed_models,
):
    runtime = runtime_at(tmp_path / "config.db")
    try:
        before = len(clients[0])
        with pytest.raises(ValidationError, match="服务网址、API Key 和模型名"):
            runtime.configuration.test_model(
                "default",
                {"llm.default.params.llm_base_url": "https://other.invalid/v1"},
                security=object(),
            )
        assert len(clients[0]) == before
        assert SQLiteOverlayStore(tmp_path / "config.db").read().version == 0
    finally:
        runtime.close()


def test_connection_test_overrides_draft_timeout_and_retries(tmp_path, clients):
    runtime = runtime_at(tmp_path / "config.db")
    try:
        result = runtime.configuration.test_model(
            "default",
            {
                "llm.default.params.llm_timeout": 120,
                "llm.default.params.llm_max_retries": 5,
            },
            security=object(),
        )
        assert result == {"ok": True}
        probe = clients[0][-1]
        assert probe.settings["timeout"].read == 15
        assert probe.settings["max_retries"] == 0
        assert probe.closed
        assert SQLiteOverlayStore(tmp_path / "config.db").read().version == 0
    finally:
        runtime.close()


def test_connection_test_bounds_concurrent_probes_and_releases_slots(
    tmp_path, clients, monkeypatch,
):
    from jiuwen_memory.common.errors import RateLimitedError
    from jiuwen_memory.config import model_runtime

    runtime = runtime_at(tmp_path / "config.db")
    active = []
    changed = Condition(Lock())
    release = Event()
    closed = []

    class Probe:
        def health(self):
            with changed:
                active.append(self)
                changed.notify_all()
            assert release.wait(5)

        def close(self):
            closed.append(self)
            with changed:
                active.remove(self)
                changed.notify_all()

    def build(context, name):
        return Probe()

    def broken(context, name):
        raise RuntimeError("synthetic builder failure")

    limit = 4
    monkeypatch.setattr(model_runtime, "build_isolated_model", build)
    try:
        with ThreadPoolExecutor(limit) as executor:
            futures = [
                executor.submit(runtime.configuration.test_model, "default", {}, security=object())
                for _ in range(limit)
            ]
            with changed:
                assert changed.wait_for(lambda: len(active) == limit, timeout=5)
            with pytest.raises(RateLimitedError):
                runtime.configuration.test_model("default", {}, security=object())
            release.set()
            assert [future.result(timeout=5) for future in futures] == [{"ok": True}] * limit
        assert len(closed) == limit
        monkeypatch.setattr(model_runtime, "build_isolated_model", broken)
        for _ in range(limit + 1):
            with pytest.raises(RuntimeError, match="synthetic builder failure"):
                runtime.configuration.test_model("default", {}, security=object())
        monkeypatch.setattr(model_runtime, "build_isolated_model", build)
        assert runtime.configuration.test_model("default", {}, security=object()) == {"ok": True}
    finally:
        release.set()
        runtime.close()


def runtime_at(path):
    return assemble_managed_runtime(
        {
            "llm": {
                "default": {
                    "target": "openai",
                    "params": {
                        "llm_model": "old",
                        "llm_base_url": "https://old.invalid/v1",
                        "llm_api_key": "old-synthetic-key",
                        "llm_max_tokens": 23,
                    },
                }
            }
        },
        store=SQLiteOverlayStore(path),
        llm_instances=["default"],
        authorize=lambda sec, op: True,
    )


@pytest.fixture(name="clients")
def fake_clients(monkeypatch):
    import openai

    created = []
    entered, release = Event(), Event()

    class Client:
        def __init__(self, **kwargs):
            self.settings = kwargs
            self.closed = False
            self.last_request = {}
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            created.append(self)

        def create(self, **kwargs):
            assert not self.closed
            if kwargs["model"] == "blocked":
                entered.set()
                assert release.wait(5)
                assert not self.closed
            self.last_request = kwargs
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=kwargs["model"]))]
            )

        def close(self):
            self.closed = True

    monkeypatch.setattr(openai, "OpenAI", Client)
    return created, entered, release


def test_apply_complete_group_credential_persistence_and_restore(tmp_path, clients, managed_models):
    path = tmp_path / "config.db"
    runtime = runtime_at(path)
    try:
        llm = managed_models[-1]
        assert llm.chat([ChatMessage(role="user", content="hello")]) == "old"
        result = runtime.configuration.save(
            0,
            {
                "llm.default.params.llm_model": "new",
                "llm.default.params.llm_base_url": "https://new.invalid/v1",
                "llm.default.params.llm_api_key": "new-synthetic-key",
                "llm.default.params.llm_max_tokens": 71,
                "llm.default.params.llm_timeout": 11,
            },
            security=object(),
        )
        assert result["applied"]
        assert managed_models[-1] is llm
        assert llm.chat([ChatMessage(role="user", content="hello")]) == "new"
        client = clients[0][-1]
        assert client.settings["api_key"] == "new-synthetic-key"
        assert client.settings["base_url"] == "https://new.invalid/v1"
        assert client.last_request["max_tokens"] == 71
        assert clients[0][0].closed
        assert "new-synthetic-key" not in repr(runtime.configuration.read(security=object()))
        assert b"new-synthetic-key" not in path.read_bytes()
        old_values = SQLiteOverlayStore(path).read().values
        with pytest.raises(ConflictError):
            runtime.configuration.save(
                0, {"llm.default.params.llm_api_key": "uncommitted"}, security=object()
            )
        assert SQLiteOverlayStore(path).read().values == old_values
    finally:
        runtime.close()
    assert clients[0][-1].closed
    reopened = runtime_at(path)
    try:
        llm = managed_models[-1]
        assert llm.chat([ChatMessage(role="user", content="again")]) == "new"
        assert clients[0][-1].settings["api_key"] == "new-synthetic-key"
        assert reopened.configuration.save(
            1, {}, restore=["llm.default.params.llm_model"], security=object()
        )["applied"]
        assert llm.chat([ChatMessage(role="user", content="again")]) == "old"
    finally:
        reopened.close()


def test_inflight_request_retains_old_client_until_finished(tmp_path, clients, managed_models):
    runtime = runtime_at(tmp_path / "config.db")
    try:
        llm = managed_models[-1]
        runtime.configuration.save(
            0, {"llm.default.params.llm_model": "blocked"}, security=object()
        )
        with ThreadPoolExecutor(1) as executor:
            future = executor.submit(llm.chat, [ChatMessage(role="user", content="hello")])
            assert clients[1].wait(5)
            old = clients[0][-1]
            runtime.configuration.save(
                1, {"llm.default.params.llm_model": "new"}, security=object()
            )
            assert not old.closed
            assert llm.chat([ChatMessage(role="user", content="hello")]) == "new"
            clients[2].set()
            assert future.result(5) == "blocked"
            assert old.closed
    finally:
        clients[2].set()
        runtime.close()


def test_shared_handle_switches_provider_and_restores_startup_model(
    tmp_path, clients, managed_models,
):
    runtime = runtime_at(tmp_path / "config.db")
    try:
        handle = managed_models[-1]
        assert runtime.configuration.save(0, {"llm.default.target": "echo"}, security=object())[
            "applied"
        ]
        assert handle.chat([ChatMessage(role="user", content="echo text")]) == "echo text"
        endpoint = {
            "llm.default.params.llm_base_url": "https://dashscope.invalid/v1",
            "llm.default.params.llm_api_key": "dashscope-key",
            "llm.default.params.llm_model": "qwen-plus",
        }
        assert runtime.configuration.save(
            1,
            {**endpoint, "llm.default.target": "dashscope",
             "llm.default.params.enable_thinking": True},
            security=object(),
        )["applied"]
        assert runtime.configuration.save(
            2, {}, restore=["llm.default.target", *endpoint], security=object()
        )["applied"]
        assert handle.chat([ChatMessage(role="user", content="hello")]) == "old"
    finally:
        runtime.close()


def test_host_default_updates_preserve_explicit_endpoint_and_restore(
    tmp_path, clients, managed_models,
):
    path = tmp_path / "config.db"
    runtime = runtime_at(path)

    def defaults(model):
        return {
            "llm.default.target": "openai",
            "llm.default.params.llm_model": model,
            "llm.default.params.llm_base_url": f"https://{model}.invalid/v1",
            "llm.default.params.llm_api_key": f"{model}-synthetic-key",
        }

    def publish(model):
        result = runtime.configuration.update_defaults(defaults(model), security=object())
        assert result["applied"]
        return result["version"]

    def reply():
        return managed_models[-1].chat([ChatMessage(role="user", content="hello")])

    try:
        version = publish("first")
        assert reply() == "first"
        assert not SQLiteOverlayStore(path).read().values
        version = publish("second")
        assert reply() == "second"
        with pytest.raises(ValidationError, match="API Key"):
            runtime.configuration.save(version, {
                "llm.default.params.llm_base_url": "https://different.invalid/v1",
            }, security=object())
        result = runtime.configuration.save(version, {
            "llm.default.params.llm_model": "explicit",
        }, security=object())
        assert result["applied"]
        version = publish("third")
        assert reply() == "explicit"
        assert clients[0][-1].settings["base_url"] == "https://second.invalid/v1"
        assert clients[0][-1].settings["api_key"] == "second-synthetic-key"
        assert b"second-synthetic-key" not in path.read_bytes()
    finally:
        runtime.close()
    runtime = runtime_at(path)
    try:
        version = publish("fourth")
        assert reply() == "explicit", "Saved explicit configuration survives restart"
        assert clients[0][-1].settings["base_url"] == "https://second.invalid/v1"
        assert clients[0][-1].settings["api_key"] == "second-synthetic-key"
        assert runtime.configuration.save(
            version, {}, restore=list(defaults("fourth")), security=object(),
        )["applied"]
        assert reply() == "fourth"
    finally:
        runtime.close()


def test_retired_model_close_does_not_block_new_requests():
    from jiuwen_memory.common.bootstrap import register_plugins
    from jiuwen_memory.config.context import AssemblyContext
    from jiuwen_memory.config.model_runtime import ManagedLLM, ModelRuntimeSource

    register_plugins()
    context = AssemblyContext.from_dict({"llm": {"default": "echo"}})
    source = ModelRuntimeSource(None, context, 1, host_managed=True)
    closing, release = Event(), Event()

    def slow_close():
        closing.set()
        assert release.wait(5)

    source.models["default"] = [ManagedLLM(source, SimpleNamespace(close=slow_close))]

    def replace_model():
        with source.pin(background=True):
            assert source.apply(context, 2)

    def new_request():
        with source.pin():
            return source.version

    with ThreadPoolExecutor(max_workers=2) as pool:
        job = pool.submit(replace_model)
        try:
            assert closing.wait(2)
            assert pool.submit(new_request).result(timeout=2) == 2
            assert source.tasks == 1
        finally:
            release.set()
            job.result(timeout=2)
            source.close()
    assert source.tasks == 0


def test_cancelled_cleanup_releases_background_count():
    from jiuwen_memory.config.model_runtime import ManagedLLM, ModelRuntimeSource

    def cancel():
        raise asyncio.CancelledError

    source = ModelRuntimeSource(None, None, 0, host_managed=True)
    source.models["default"] = [ManagedLLM(source, SimpleNamespace(close=cancel))]
    with pytest.raises(asyncio.CancelledError), source.pin(background=True):
        source.close()
    assert source.tasks == 0


def test_pinned_request_includes_late_handles_and_isolates_background(clients):
    from jiuwen_memory.common.bootstrap import register_plugins
    from jiuwen_memory.config.context import AssemblyContext
    from jiuwen_memory.config.model_runtime import ModelRuntimeSource

    def context(model):
        params = dict(llm_model=model, llm_api_key="test-key", llm_base_url="https://test.invalid")
        spec = {"target": "openai", "params": params}
        return AssemblyContext.from_dict({"llm": {"default": spec}})

    register_plugins()
    source = ModelRuntimeSource(None, context("old"), 1, host_managed=True)

    def independent_job():
        with source.pin(background=True):
            assert source.tasks == 1
            assert source.fetch("host.recall_max") == "11"
            assert handle.chat([]) == late.chat([]) == "new"

    try:
        with source.pin():
            inherited = copy_context()
            handle = source.build_model("default")
            assert handle.chat([]) == "old"
            first = clients[0][-1]
            assert source.apply(context("new"), 2, values={"host.recall_max": "11"})
            late = source.build_model("default")
            assert source.fetch("host.recall_max") is None
            assert source.fetch("llm.model") == "old"
            assert handle.chat([]) == late.chat([]) == "old"
            with ThreadPoolExecutor(1) as pool:
                pool.submit(independent_job).result(timeout=3)
            assert not source.tasks and not first.closed
            assert handle.chat([]) == "old"
        assert first.closed and late.chat([]) == "new"
        # A worker may outlive its parent and use both existing and lazy handles.
        delayed = source.build_model("default")
        for model in (delayed, handle):
            assert inherited.run(model.chat, []) == "old"
            assert clients[0][-1].closed
    finally:
        source.close()
    assert all(client.closed for client in clients[0])
