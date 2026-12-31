"""Real Markdown/shadow storage, SDK plugin, local browser authentication and HTTP calls."""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import replace
from http.cookiejar import CookieJar
from pathlib import PurePosixPath
from threading import Barrier, Event, Thread
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urljoin, urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

import pytest

from jiuwen_memory.api import (
    AuthenticationError,
    BackendError,
    Context,
    Credentials,
    PermissionDeniedError,
    Scope,
    Surface,
    ValidationError,
    build_dev_authenticator,
    internal_context,
    new_request_context,
)
from jiuwen_memory.api.collective import (
    COLLECTIVE_CONTEXT_HEADER,
    COLLECTIVE_MANAGER_ID,
    Dimension,
    Member,
    bind_collective_context,
)
from jiuwen_memory.common.security.types import AuthContext, Role
from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import (
    AgentMemoryMemoryProvider,
    _agent_default_config,
)

pytestmark = pytest.mark.integration
requires_shared_portal = pytest.mark.skipif(
    os.name not in ("posix", "nt"), reason="requires a supported shared SDK Portal platform",
)


@pytest.fixture
def document_watchdogs(monkeypatch):
    from watchdog import observers
    from watchdog.observers.polling import PollingObserver

    from jiuwen_memory.common.factory.factory import Factory
    from jiuwen_memory.storage.watchdog_impl.local_watchdog import LocalWatchdog

    monkeypatch.setattr(observers, "Observer", PollingObserver)
    watchdogs = []

    def record(instance):
        if isinstance(instance, LocalWatchdog):
            watchdogs.append(instance)

    with Factory.observe_builds(record):
        yield watchdogs


def document_config(root, *, watch=False, registry=None):
    config = _agent_default_config()
    config["globals"].update(
        {"embedder_dim": 64, "watch_document": watch, "llm_api_key": "", "embedder_api_key": ""}
    )
    config["llm"] = {"default": "echo"}
    config["extractor"] = {"default": "keyword"}
    config["tokenizer"] = {"default": "whitespace"}
    config["embedder"] = {"default": {"target": "hashing", "params": {"tokenizer": "default"}}}
    config["fulltext_store"] = {"default": "memory"}
    config["markdown_store"] = {"default": {"target": "local", "params": {"root": str(root)}}}
    config["shadow_index"]["default"]["params"]["db_path"] = str(root / "shadow.db")
    if registry is not None:
        config["kv_store"]["registry"] = {
            "target": "sqlite", "params": {"db_path": str(registry), "fixed_path": True},
        }
        config["continuity"] = {"default": {"target": "local", "params": {
            "mode": "continuity", "single_writer": True, "registry_store": "registry",
        }}}
    return config


@pytest.mark.parametrize("mapped", [False, True])
@pytest.mark.parametrize("document_mode", [False, True])
def test_standalone_consolidation_registration(tmp_path, mapped, document_mode):
    from jiuwen_memory.api import EvolveMode
    from jiuwen_memory.control.engine_impl.dreaming_registry import DreamingRegistry
    from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
    from jiuwen_memory_entry.core.dev_security import with_local_dev_security
    from jiuwen_memory_entry.core.profiles import Config
    from jiuwen_memory_entry.http_server.__main__ import HttpServer

    memory = document_config(tmp_path)
    memory.pop("security", None)
    if not document_mode:
        memory["constructor"]["default"] = {"target": "hybrid"}
        memory["globals"].update(
            write_document=False, memory_consolidation={"enabled": True},
            dreaming_registry_store="registry",
        )
        memory["kv_store"]["registry"] = {
            "target": "sqlite", "params": {"db_path": str(tmp_path / "registry.db")},
        }
    config = Config(settings={"memory_api": memory})
    identities = {"key": {"actor": {"org": "local", "user": "alice"}}} if mapped else None
    config = HttpServer.resident_config(with_local_dev_security(config, identities=identities))
    owner = Scope(org="local", user="alice" if mapped else "developer")
    memory_config = config.settings["memory_api"]
    store_name = memory_config["globals"]["dreaming_registry_store"]
    db_path = memory_config["kv_store"][store_name]["params"]["db_path"]
    with closing(SQLiteKVStore(db_path)) as store:
        registry = DreamingRegistry(store)
        for restart in (False, True):
            server = HttpServer.build(config)
            try:
                server.restore_dreaming()
                mode = "memory_consolidate"
                at_start = registry.find(owner, mode)
                if not mapped or restart:
                    assert at_start is not None
                else:
                    assert at_start is None
                credentials = Credentials(api_key="key" if mapped else "")
                security = new_request_context(
                    server.authenticator.authenticate(credentials), surface=Surface.HTTP,
                )
                server.register_profile_owner(security)
                entry = registry.find(owner, mode)
                assert entry is not None
                assert entry.interval == 4 * 60 * 60
                if at_start is not None:
                    assert entry.generation == at_start.generation
                    assert entry.job_id == at_start.job_id
                server.register_profile_owner(security)
                assert registry.find(owner, mode).generation == entry.generation
                if restart:
                    server.api.evolve(
                        owner, EvolveMode.MEMORY_CONSOLIDATE, dreaming=True,
                        interval=entry.interval, security=security,
                    )
                    assert registry.find(owner, mode).generation == entry.generation + 1
            finally:
                server.close()


@pytest.mark.parametrize("enabled", [True, False])
def test_embedded_personal_http_registers_profile_on_first_authenticated_request(
    tmp_path, enabled, monkeypatch, built_component,
):
    from http.server import ThreadingHTTPServer

    from jiuwen_memory.api import build_configured_security_runtime, register_trusted_principal
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.common.type_def import MemoryUnit, Segment
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.control.engine_impl.dreaming_registry import DreamingRegistry
    from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
    from jiuwen_memory.storage.markdown_impl import profile_document
    from jiuwen_memory_entry.http_server.__main__ import HttpServer, load_config

    owner = Scope(org="local", user="alice")
    credentials = Credentials(api_key="test-gateway", headers={
        "x-org-id": owner.org, "x-principal-id": owner.user, "x-principal-type": "user",
    })
    security = build_configured_security_runtime({
        "security": {"default": {"target": "standard", "params": {"authenticator": {
            "target": "trusted", "params": {"gateway_key": credentials.api_key,
                                          "key_store": {"target": "memory"}},
        }}}},
    })
    register_trusted_principal(security.authenticator, owner)
    memory = document_config(tmp_path)
    db_path = str(tmp_path / "registry.db")
    memory["kv_store"]["registry"] = {
        "target": "sqlite", "params": {"db_path": db_path, "fixed_path": True},
    }
    memory["globals"]["dreaming_registry_store"] = "registry"
    memory["globals"]["memory_consolidation"] = {"enabled": enabled, "interval_seconds": 1}
    server = HttpServer.build_personal(
        load_config([{"memory_api": memory}]), llm_instances=["default"],
        authorize=lambda *_: False, security_runtime=security,
    )
    store = SQLiteKVStore(db_path)
    try:
        registry = DreamingRegistry(store)
        assert registry.find(owner, "memory_consolidate") is None
        source = replace(owner, agent="work", session="previous")
        built_component(MemoryEngine).document_store.add(source, [
            MemoryUnit(id="preexisting", scope=source,
                       segments=[Segment(content="works in Beijing")]),
        ])
        monkeypatch.setattr(EchoLLM, "chat", lambda *_a, **_kw: "Works in Beijing.")
        server.start()
        assert registry.find(owner, "memory_consolidate") is None
        with ThreadingHTTPServer(("127.0.0.1", 0), server.handler_cls()) as listener:
            base = f"http://127.0.0.1:{listener.server_port}"
            thread = Thread(target=listener.serve_forever, daemon=True)
            thread.start()
            try:
                request = Request(
                    urljoin(base, "/portal/api/launch"), data=b"{}", headers={
                        **credentials.headers, "Authorization": "Bearer invalid", "Origin": base,
                        "Content-Type": "application/json",
                    },
                )
                opener = build_opener(ProxyHandler({}))
                with pytest.raises(HTTPError) as denied:
                    opener.open(request, timeout=5)
                assert denied.value.code == 401
                assert registry.find(owner, "memory_consolidate") is None
                request.add_header("Authorization", "Bearer " + credentials.api_key)
                with opener.open(request, timeout=5) as response:
                    assert response.status == 200
            finally:
                listener.shutdown()
                thread.join()
        entry = registry.find(owner, "memory_consolidate")
        if not enabled:
            assert entry is None
            return
        assert entry.interval == 1
        path = tmp_path / profile_document.relative_path(owner)
        deadline = time.monotonic() + 10
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert profile_document.unpack(path.read_text(encoding="utf-8"))[0].strip() == (
            "Works in Beijing."
        )
    finally:
        try:
            server.close()
        finally:
            store.close()


def test_http_profile_prefetch_is_owner_bound(tmp_path, built_component):
    from http.server import ThreadingHTTPServer

    from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.construction.evolver_impl.long_term_memory_summary import (
        LongTermMemorySummary,
    )
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.storage.markdown_impl import profile_document
    from jiuwen_memory.storage.security import StorageAccessContext
    from jiuwen_memory_entry.core.dev_security import with_local_dev_security
    from jiuwen_memory_entry.http_server.__main__ import HttpServer, load_config

    profiles = {
        "alice": "给领导做汇报时，第一页直接给结论。",
        "bob": "先展示背景，再写结论。",
    }
    identities = {user: {"actor": {"org": "local", "user": user}} for user in profiles}
    for user, body in profiles.items():
        path = tmp_path / profile_document.relative_path(Scope(org="local", user=user))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(profile_document.pack(body, 1), encoding="utf-8")

    memory = document_config(tmp_path)
    memory.pop("security", None)
    memory["globals"]["memory_consolidation"] = {"enabled": False}
    config = with_local_dev_security(
        load_config([{"memory_api": memory}]), identities=identities,
    )
    server = HttpServer.build(config)
    try:
        owner = Scope(org="local", user="alice", agent="jiuwenswarm")
        store = built_component(MemoryEngine).document_store
        store.add(owner, [MemoryUnit(
            id="existing-preference", scope=owner, tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="Existing preference: use simple charts.")],
            system_metadata={"memory_class": "user_profile"},
        )])
        for project in ("", "project-one", "其他项目"):
            identifier = f"summary-{project}"
            unit = MemoryUnit(
                id=identifier, scope=owner, tier=MemoryTier.SEMANTIC,
                segments=[Segment(content=f"{project or '个人'} 长期发布约束")],
                system_metadata={"memory_class": "long_term_memory", "project": project},
            )
            store.add(owner, [unit])
        summary = LongTermMemorySummary(store, lambda: SimpleNamespace(
            chat=lambda messages, **_options: _summary_reply(json.loads(messages[-1].content)),
        ))
        personal = Scope(org=owner.org, user=owner.user)
        summary.summarize_documents(
            personal, [owner], None, lambda unit: unit.id.startswith("summary-"),
            lambda _: True, lambda: None, StorageAccessContext(actor=personal),
            authorize_publish=lambda: None,
        )
        with ThreadingHTTPServer(("127.0.0.1", 0), server.handler_cls()) as listener:
            thread = Thread(target=listener.serve_forever, daemon=True)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{listener.server_port}"
                _check_http_profile_prefetch(base_url, profiles, server)
            finally:
                listener.shutdown()
                thread.join()
    finally:
        server.close()


def _check_http_profile_prefetch(base_url, profiles, server):
    opener = build_opener(ProxyHandler({}))
    url = urljoin(base_url, "/v1/profile-summary-prefetch")
    for user, expected in profiles.items():
        request = Request(url, data=b"{}", headers={
            "Authorization": f"Bearer {user}", "Content-Type": "application/json",
        })
        with opener.open(request, timeout=5) as response:
            assert response.headers["Cache-Control"] == "no-store"
            assert json.load(response)["body"].strip() == expected
    request = Request(url, data=b'{"scope":{"user":"alice"}}', headers={
        "Authorization": "Bearer bob", "Content-Type": "application/json",
    })
    with pytest.raises(HTTPError) as denied:
        opener.open(request, timeout=5)
    assert denied.value.code == 400
    request = Request(url, data=b"{}", headers={"Content-Type": "application/json"})
    with pytest.raises(HTTPError) as denied:
        opener.open(request, timeout=5)
    assert denied.value.code == 401

    md_url = urljoin(base_url, "/v1/read_md_file")
    payload = json.dumps({
        "context": {"scope": {"org": "local", "user": "alice"}},
        "md_filename": "user_profile.md",
        "whole_document": True,
    }).encode()
    request = Request(md_url, data=payload, headers={
        "Authorization": "Bearer alice", "Content-Type": "application/json",
    })
    with opener.open(request, timeout=5) as response:
        assert response.headers["Cache-Control"] == "no-store"
        snapshot = json.load(response)
        assert snapshot["body"].strip() == profiles["alice"]
        assert snapshot["revision"]
    request = Request(md_url, data=payload, headers={
        "Authorization": "Bearer bob", "Content-Type": "application/json",
    })
    with pytest.raises(HTTPError) as denied:
        opener.open(request, timeout=5)
    assert denied.value.code == 403

    team_request = json.dumps({
        "context": {
            "scope": {"org": "local", "user": "alice", "agent": "jiuwenswarm"},
            "extensions": {"collective_target": "team"},
        },
        "md_filename": "memory_summary.md",
        "whole_document": True,
    }).encode()
    headers = {"Authorization": "Bearer alice", "Content-Type": "application/json"}
    with pytest.raises(HTTPError) as denied:
        opener.open(Request(md_url, data=team_request, headers=headers), timeout=5)
    assert denied.value.code == 403
    headers[COLLECTIVE_CONTEXT_HEADER] = '{"team":"support-team"}'
    with pytest.raises(HTTPError) as denied:
        opener.open(Request(md_url, data=team_request, headers=headers), timeout=5)
    assert denied.value.code == 403

    async def prefetch():
        provider = AgentMemoryMemoryProvider(
            base_url=base_url, api_key="alice", identity_user="alice", managed_http=True,
        )
        await provider.initialize(user_id="alice", scope_id="local", session_id="")
        try:
            text = await provider.prefetch("给领导汇报的 PPT 怎么排？")
            ordinary, separator, profile = text.partition("\n\n## Dreaming user profile\n")
            assert separator, text
            assert "Existing preference: use simple charts." in ordinary
            assert "## Personal long-term memory" in ordinary
            assert "个人 长期发布约束" in ordinary
            assert profile == profiles["alice"]
            project_text = await provider.prefetch("怎么发版？", project="project-one")
            assert "## Project long-term memory" in project_text
            assert "## Personal long-term memory" not in project_text
            assert "project-one 长期发布约束" in project_text
            assert "其他项目 长期发布约束" not in project_text
            named_project_text = await provider.prefetch("怎么发版？", project="其他项目")
            assert "## Project long-term memory" in named_project_text
            assert "其他项目 长期发布约束" in named_project_text
            read_md_file = server.api.read_md_file

            def read_with_profile_error(context, md_filename, **kwargs):
                if kwargs.get("whole_document") and md_filename == "user_profile.md":
                    raise BackendError("test")
                return read_md_file(context, md_filename, **kwargs)

            with patch.object(server.api, "read_md_file", side_effect=read_with_profile_error):
                assert await provider.prefetch("给领导汇报的 PPT 怎么排？") == ordinary
        finally:
            await provider.shutdown()

    asyncio.run(prefetch())


def test_trusted_http_prefetch_reads_bound_team_summary(tmp_path, built_component):
    from http.server import ThreadingHTTPServer

    from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.construction.evolver_impl.long_term_memory_summary import (
        LongTermMemorySummary,
    )
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.storage.markdown_impl._md_path import (
        collective_document_path,
        collective_landing_metadata,
    )
    from jiuwen_memory.storage.security import StorageAccessContext
    from jiuwen_memory_entry.http_server.__main__ import HttpServer, load_config

    team = "support-team"
    owner = Scope(org="local", user="alice", agent="expert")
    rule = "团队发布前需要第二位同事确认"
    lesson = "使用流水线日志定位发布阻塞"
    memory = document_config(tmp_path)
    memory["security"] = {"default": {
        "target": "standard",
        "params": {"authenticator": {"target": "trusted", "params": {"gateway_key": "test-key"}}},
    }}
    memory["globals"]["memory_consolidation"] = {"enabled": False}
    with closing(HttpServer.build(load_config([{"memory_api": memory}]))) as server:
        server.authenticator.register_principal(Scope(org=owner.org, user=owner.user), Role.USER)
        admin = Scope(org=owner.org, user=COLLECTIVE_MANAGER_ID)
        server.api.init_collective_dimension(
            Dimension(owner.org, "", "team", team), [Member(owner)],
            security=new_request_context(
                AuthContext(actor=admin, role=Role.ADMIN), surface=Surface.INTERNAL,
            ),
        )
        store = built_component(MemoryEngine).document_store
        for kind, key, text in (("team", team, rule), ("agent", owner.agent, lesson)):
            store.add(owner, [MemoryUnit(
                id=kind, scope=owner, tier=MemoryTier.SEMANTIC,
                segments=[Segment(content=text)],
                system_metadata=collective_landing_metadata(kind, key, shareable=True),
            )])
            summary = LongTermMemorySummary(store, lambda: SimpleNamespace(
                chat=lambda messages, **_options: _summary_reply(json.loads(messages[-1].content)),
            ))
            summary.summarize_documents(
                owner, [owner], collective_document_path(kind, key),
                lambda _: True, lambda _: True, lambda: None, StorageAccessContext(actor=owner),
                authorize_publish=lambda: None,
            )

        async def prefetch(base_url):
            provider = AgentMemoryMemoryProvider(
                base_url=base_url, api_key="test-key", identity_user=owner.user, managed_http=True,
                scene="team", collective_coordinates={"team": team},
            )
            await provider.initialize(user_id=owner.user, scope_id=owner.org, agent_id=owner.agent)
            try:
                text = await provider.prefetch("有什么规定？")
                assert f"## Team long-term memory\n# 长期记忆摘要\n\n{rule}" in text
                assert "## Agent long-term memory" not in text
                other = await provider.prefetch("有什么规定？", team="other-team")
                assert "## Team long-term memory" not in other
            finally:
                await provider.shutdown()

        with ThreadingHTTPServer(("127.0.0.1", 0), server.handler_cls()) as listener:
            thread = Thread(target=listener.serve_forever, daemon=True)
            thread.start()
            try:
                asyncio.run(prefetch(f"http://127.0.0.1:{listener.server_port}"))
            finally:
                listener.shutdown()
                thread.join()


def personal_list(**filters):
    return {"extensions": {"personal": filters}}


def personal_search(query, *, source=None, top_k=10):
    return {
        "query": query, "top_k": top_k,
        "context": {"extensions": {"personal": {"source": source}}},
    }


@requires_shared_portal
def test_project_bound_portal_reads_multiple_authors_through_real_entrypoint(tmp_path):
    from jiuwen_memory.api import SpaceSpec

    auth = build_dev_authenticator(identities={
        "alice": {"actor": {"org": "local", "user": "alice"}, "role": "root"},
        "first": {"actor": {"org": "local", "agent": "first"}, "role": "root"},
        "second": {"actor": {"org": "local", "agent": "second"}, "role": "root"},
    })

    def security(credential):
        return new_request_context(
            auth.authenticate(Credentials(api_key=credential)), surface=Surface.SDK,
        )

    async def run():
        provider = AgentMemoryMemoryProvider(
            config_dict=document_config(tmp_path), security_provider=lambda: security("alice"),
        )
        try:
            await provider.initialize(
                user_id="alice", scope_id="local", space="project", agent_id="portal",
            )
            api = provider.runtime.api
            project = Scope(org="local", space="project")
            api.create_space(
                SpaceSpec(
                    org=project.org,
                    space=project.space,
                    owner=Scope(org=project.org, agent="first"),
                ),
                security=security("first"),
            )
            await asyncio.to_thread(
                api.add, "first shared project memory", project, security=security("first"),
                system_metadata={"project": "project"},
            )
            await asyncio.to_thread(
                api.add, "second shared project memory", project, security=security("second"),
                system_metadata={"project": "project"},
            )

            link = await provider.open_portal()
            assert link, provider.portal_status
            browser = await asyncio.to_thread(Browser, link)
            status, page = await asyncio.to_thread(browser.call, "list", personal_list())
            assert status == 200, page
            assert {memory_content(item) for item in page["items"]} == {
                "first shared project memory", "second shared project memory",
            }
        finally:
            await provider.shutdown()

    asyncio.run(run())


def record_target(unit):
    return {"scope": unit["scope"], "unit_id": unit["id"]}


def memory_content(unit):
    return "\n".join(segment["content"] for segment in unit["segments"])


@pytest.mark.parametrize("shared", [False, True])
def test_personal_sdk_portal_cannot_manage_a_separate_service(
    tmp_path, monkeypatch, shared,
):
    from jiuwen_memory_entry.core.dev_security import with_local_dev_security
    from jiuwen_memory_entry.core.profiles import load_config

    # The default local markdown store watches the working directory.
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "local-service"
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(home))
    memory = document_config(tmp_path) if shared else {}
    config = with_local_dev_security(load_config([{"memory_api": memory}]))
    auth = build_dev_authenticator()

    async def open_as(credential_id):
        def security():
            principal = replace(auth.authenticate(Credentials()), credential_id=credential_id)
            return new_request_context(principal, surface=Surface.SDK)

        provider = AgentMemoryMemoryProvider(
            config_dict=config.settings["memory_api"], security_provider=security,
        )
        try:
            await provider.initialize(scope_id="local", user_id="developer", agent_id="rail")
            browser = Browser(await provider.open_portal())
            assert browser.shared == shared
            status, data = browser.call("agent_connections", {"action": "status"})
            assert status == 200 and data["availability"] == "unsupported"
            assert "service_home" not in data and len(data["clients"]) == 6
            assert browser.call("agent_connections", {"action": "scan"})[0] == 403
        finally:
            await provider.shutdown()

    asyncio.run(open_as(""))
    asyncio.run(open_as("another-credential"))
    assert not home.exists()


class Browser:
    def __init__(self, url, *, opener=None):
        parts = urlsplit(url)
        self.origin = f"{parts.scheme}://{parts.netloc}"
        self.query = parts.query
        self.token = parse_qs(parts.fragment)["access"][0]
        self.opener = opener or build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
        self.headers = {}
        status, session = self.call("bootstrap", {"token": self.token})
        assert status == 200, session
        self.shared = session.get("shared", False)
        if "session_token" in session:
            self.headers["X-Memory-Portal-Session"] = session["session_token"]

    def call(self, action, body, *, origin=None):
        request = Request(
            self.origin + ("/portal/api/" if action == "bootstrap" else "/v1/") + action,
            json.dumps(body).encode(),
            headers={
                "Origin": origin or self.origin, "Content-Type": "application/json",
                "X-Memory-Portal-Browser": "1",
                **self.headers,
            },
        )
        try:
            with self.opener.open(request, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as response:
            return response.code, json.load(response)


@requires_shared_portal
@pytest.mark.parametrize("shared", [False, True])
def test_sdk_portal_search_returns_rate_limit_with_retry_after(tmp_path, shared):
    from jiuwen_memory.common.embedder.embedder_impl.hashing_embedder import HashingEmbedder
    from tests.unit.jiuwen_memory_entry.fixtures import upstream_api_error

    auth = build_dev_authenticator()
    if shared:
        options = {"config_dict": document_config(tmp_path)}
    else:
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps({"engine": {"default": "cloud"}}), encoding="utf-8")
        options = {"config_path": str(config_path)}

    async def run():
        provider = AgentMemoryMemoryProvider(
            **options, security_provider=lambda: internal_context(auth),
        )
        try:
            await provider.initialize()
            provider.runtime.api.add(
                "coffee memory", Scope(org="local", user="developer"),
                security=internal_context(auth),
            )
            link = await provider.open_portal()
            assert link, provider.portal_status
            browser = await asyncio.to_thread(Browser, link)
            assert browser.shared is shared
            payload = personal_search("coffee")
            status, result = await asyncio.to_thread(browser.call, "search", payload)
            assert status == 200 and result["items"], result
            request = Request(
                urljoin(browser.origin, "/v1/search"), json.dumps(payload).encode(),
                headers={
                    "Origin": browser.origin, "Content-Type": "application/json",
                    "X-Memory-Portal-Browser": "1", **browser.headers,
                },
            )
            with patch.object(
                HashingEmbedder, "embed_query", side_effect=upstream_api_error(),
            ) as embed:
                with pytest.raises(HTTPError) as caught:
                    await asyncio.to_thread(browser.opener.open, request, timeout=5)
                with caught.value as response:
                    assert response.code == 429
                    assert response.headers["Retry-After"] == "1"
                    assert json.load(response) == {
                        "error": "RateLimitError",
                        "message": "too many requests",
                        "retryable": True,
                    }
                assert embed.call_count == 1, "Portal 搜索应实际调用查询向量化且不在解析器中重试"
            with await asyncio.to_thread(browser.opener.open, request, timeout=5) as response:
                assert response.status == 200
                assert "Retry-After" not in response.headers
                assert json.load(response)["items"]
        finally:
            await provider.shutdown()

    asyncio.run(run())


@requires_shared_portal
@pytest.mark.parametrize("write_document", [False, True])
def test_sdk_portal_reads_experiences_from_the_provider_space(tmp_path, write_document):
    from jiuwen_memory.common.experience import ReproductionEvent, UtilityStore
    from jiuwen_memory.common.type_def import MD_TITLE_KEY, MemoryTier, MemoryUnit, Segment
    from tests.support.whitebox import private, private_method

    auth = build_dev_authenticator(
        identities={"test": {"actor": {"org": "local", "user": "alice"}, "role": "root"}},
    )

    def security():
        return new_request_context(
            auth.authenticate(Credentials(api_key="test")), surface=Surface.SDK,
        )

    async def run():
        scope = Scope(org="local", space="lessons")
        options = {"security_provider": security, "experience_space": scope.space}
        if write_document:
            config = document_config(tmp_path)
            config["shadow_index"]["default"]["params"]["tokenizer"] = "default"
            options["config_dict"] = config
        else:
            config_path = tmp_path / "config.json"
            config_path.write_text(json.dumps({"engine": {"default": "cloud"}}), encoding="utf-8")
            options["config_path"] = str(config_path)
        provider = AgentMemoryMemoryProvider(**options)
        try:
            await provider.initialize(user_id="alice", scope_id=scope.org)
            api = provider.runtime.api
            engine = private(api, "_engine")
            if write_document:
                store = private_method(engine, "_experience_domain")()
            else:
                store = private(engine, "_domain_store")
            unit = MemoryUnit(
                id="lesson", scope=scope, tier=MemoryTier.PROCEDURAL,
                segments=[Segment(content="Validate the report before exporting")],
                system_metadata={"memory_type": "experience", "category": "reports",
                                 MD_TITLE_KEY: "Validate report before export"},
            )
            await asyncio.to_thread(store.add, scope, [unit])
            utility = UtilityStore(engine.kv)
            for space, user, task in (
                ("work", "alice", "visible-task"),
                ("restricted", "alice", "restricted-task"),
                ("work", "bob", "other-user-task"),
            ):
                event = ReproductionEvent(
                    source_scope=[scope.org, space, user, "runner", f"{task}-session"],
                    trajectory_id=task,
                    author="a" * 64,
                )
                recorded = utility.write_reproduction_event(
                    scope, unit.id, event.author, task, 1, event,
                )
                assert recorded, f"expected a new reproduction event for {task}"
            authorize = private_method(api, "_authorize")
            source_targets = []

            def authorize_source(security, target, action, entry, *args, **kwargs):
                if entry == "experience_source":
                    source_targets.append(target)
                    if target.space == "restricted":
                        raise PermissionDeniedError("read")
                return authorize(security, target, action, entry, *args, **kwargs)

            link = await provider.open_portal()
            assert link, provider.portal_status
            browser = await asyncio.to_thread(Browser, link)
            assert browser.shared is write_document
            status, catalog = await asyncio.to_thread(
                browser.call, "agent_connections", {"action": "status"},
            )
            assert status == 200 and catalog["availability"] == "unsupported", catalog
            status, _ = await asyncio.to_thread(
                browser.call, "agent_connections", {"action": "scan"},
            )
            assert status == 403, "SDK Portal cannot scan local clients"
            status, page = await asyncio.to_thread(
                browser.call, "experience_list", {"query": "Validate report"},
            )
            assert status == 200 and page["available"]
            assert [item["id"] for item in page["items"]] == [unit.id]
            assert page["items"][0]["title"] == "Validate report before export"
            target = {"unit_id": unit.id}
            with patch.object(api, "_authorize", side_effect=authorize_source):
                status, detail = await asyncio.to_thread(browser.call, "experience_get", target)
            assert status == 200 and detail["content"] == unit.content
            assert detail["title"] == "Validate report before export"
            assert [(item["task"], item["session"]) for item in detail["sources"]] == [
                ("visible-task", "visible-task-session"),
            ]
            assert {(target.space, target.user) for target in source_targets} == {
                ("work", "alice"), ("restricted", "alice"),
            }
            status, feedback = await asyncio.to_thread(
                browser.call, "experience_rate", {**target, "choice": "helpful"},
            )
            assert status == 200 and feedback["mine"] == "helpful"
            status, detail = await asyncio.to_thread(browser.call, "experience_get", target)
            assert status == 200 and detail["feedback"] == feedback
        finally:
            await provider.shutdown()

    asyncio.run(run())


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows named pipes")
def test_windows_pipe_reserves_its_name_and_transfers_large_messages(tmp_path):
    from jiuwen_memory_entry.portal import _windows_ipc

    directory = _windows_ipc.private_directory(tmp_path / "portal")
    path = directory / "portal.sock"
    options = {"threaded": True, "interval": 0.05, "request_timeout": 2, "limit": 256 * 1024}
    server = _windows_ipc.server(path, **options)

    def echo(payload):
        return payload

    server.dispatch = echo
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(OSError):
            _windows_ipc.server(path, **options)
        payload = bytes(range(256)) * 300
        assert _windows_ipc.exchange(path, payload, 5, options["limit"]) == payload
    finally:
        server.shutdown()
        thread.join(5)
        assert not thread.is_alive()
        server.server_close()
    assert not _windows_ipc.listening(path, 0.05)


@requires_shared_portal
def test_continuity_portal_joins_running_runtime_and_keeps_its_principal(tmp_path):
    config = document_config(tmp_path, registry=tmp_path / "registry.db")
    auth = build_dev_authenticator(identities={
        "owner": {"actor": {"org": "local", "user": "developer"}},
        "other": {"actor": {"org": "local", "user": "other"}},
    })
    credential = "owner"

    def security():
        return new_request_context(
            auth.authenticate(Credentials(api_key=credential)), surface=Surface.SDK,
        )

    async def run():
        nonlocal credential
        options = dict(
            config_dict=config, security_provider=security,
            continuity_enabled=True, continuity_mode="continuity",
        )
        first = AgentMemoryMemoryProvider(**options, portal={"enabled": False})
        second = AgentMemoryMemoryProvider(**options)
        try:
            await first.initialize()
            await second.initialize()
            assert first.runtime is second.runtime
            assert not (tmp_path / "memory/.shadow/portal-config.db").exists()
            browser = await asyncio.to_thread(Browser, await second.open_portal())
            assert browser.shared
            status, settings = browser.call("read_config", {"instance_id": "default"})
            assert status == 200 and settings["available"] is False
            assert browser.call("list", personal_list())[0] == 200

            credential = "other"
            with pytest.raises(AuthenticationError, match="authentication principal changed"):
                await second.open_portal()
            assert browser.call("list", personal_list())[0] == 401
            credential = "owner"
            assert await second.open_portal()
        finally:
            await asyncio.gather(first.shutdown(), second.shutdown())

    asyncio.run(run())


@requires_shared_portal
def test_shutdown_waits_for_cancelled_document_runtime_assembly(tmp_path):
    from jiuwen_memory_adapter.jiuwenswarm import agent_memory_provider as adapter

    auth = build_dev_authenticator()
    config = document_config(tmp_path, registry=tmp_path / "registry.db")
    provider = AgentMemoryMemoryProvider(
        config_dict=config, security_provider=lambda: internal_context(auth),
        continuity_enabled=True, continuity_mode="continuity",
    )
    entered, proceed = Event(), Event()
    assemble = adapter.assemble_managed_runtime

    def slow_assembly(*args, **kwargs):
        entered.set()
        assert proceed.wait(10)
        return assemble(*args, **kwargs)

    async def run():
        try:
            with patch.object(adapter, "assemble_managed_runtime", slow_assembly):
                initialize = asyncio.create_task(provider.initialize())
                assert await asyncio.to_thread(entered.wait, 5)
                initialize.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await initialize
                shutdown = asyncio.create_task(provider.shutdown())
                try:
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(asyncio.shield(shutdown), timeout=0.05)
                finally:
                    proceed.set()
                    await shutdown
            await provider.initialize()
            assert await provider.open_portal()
        finally:
            proceed.set()
            await provider.shutdown()

    asyncio.run(run())


def test_unlabelled_source_and_page_add_are_visible_to_sdk(tmp_path):
    auth = build_dev_authenticator()

    def security():
        return internal_context(auth)

    async def run():
        provider = AgentMemoryMemoryProvider(
            config_dict=document_config(tmp_path), security_provider=security
        )
        await provider.initialize()
        try:
            scope = Scope(org="local", user="developer")
            await provider.runtime.api.add_async(
                "labelled memory",
                scope,
                security=security(),
                system_metadata={"source_app": "app-a"},
            )
            await provider.runtime.api.add_async("unlabelled memory", scope, security=security())
            browser = await asyncio.to_thread(Browser, provider.portal_url)
            status, page = await asyncio.to_thread(browser.call, "list", personal_list())
            assert status == 200 and "" in page["sources"], page
            item = next(
                entry for entry in page["items"] if memory_content(entry) == "unlabelled memory"
            )
            assert not item["system_metadata"].get("source_app"), item
            status, added = await asyncio.to_thread(
                browser.call, "add", {"content": "portal added memory", "scope": {}}
            )
            assert status == 200 and added[0]["system_metadata"]["source_app"] == "portal", added
            listing = await asyncio.to_thread(
                provider.runtime.api.list, scope, security=security()
            )
            assert any(unit.content == "portal added memory" for unit in listing.items)
        finally:
            await provider.shutdown()

    asyncio.run(run())


def test_two_browser_sessions_keep_versions_monotonic(tmp_path):
    auth = build_dev_authenticator()

    async def run():
        provider = AgentMemoryMemoryProvider(
            config_dict=document_config(tmp_path),
            security_provider=lambda: internal_context(auth),
        )
        await provider.initialize()
        try:
            first = await asyncio.to_thread(Browser, provider.portal_url)
            second = await asyncio.to_thread(Browser, provider.portal_url)
            target = {"instance_id": "default"} if first.shared else {}
            status, settings = await asyncio.to_thread(first.call, "read_config", target)
            assert status == 200 and settings["available"], settings
            version = settings["version"]
            status, saved = await asyncio.to_thread(
                second.call,
                "save_config",
                {
                    **target,
                    "version": version,
                    "changes": {"llm.default.params.llm_model": "second"},
                },
            )
            assert status == 200 and saved["applied"], saved
            status, conflict = await asyncio.to_thread(
                first.call,
                "save_config",
                {
                    **target,
                    "version": version,
                    "changes": {"llm.default.params.llm_model": "first"},
                },
            )
            assert status == 409, conflict
            status, latest = await asyncio.to_thread(first.call, "read_config", target)
            assert status == 200 and latest["version"] == version + 1, latest
            with ThreadPoolExecutor(max_workers=2) as executor:
                outcomes = list(
                    executor.map(
                        lambda browser: browser.call(
                            "save_config",
                            {
                                **target,
                                "version": version + 1,
                                "changes": {"llm.default.params.llm_temperature": 0.5},
                            },
                        ),
                        [first, second],
                    )
                )
            assert sorted(status for status, _ in outcomes) == [200, 409], outcomes
            status, after = await asyncio.to_thread(first.call, "read_config", target)
            assert status == 200 and after["version"] == version + 2, after
        finally:
            await provider.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("engine", ["agent", "cloud"])
def test_profile_storage_policy_is_enforced_on_owner_operations(
    tmp_path, monkeypatch, engine, built_component,
):
    from jiuwen_memory.api import assemble_runtime
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.storage.security import StorageAccessContext, StorageAction

    security = new_request_context(
        build_dev_authenticator().authenticate(Credentials()),
        surface=Surface.INTERNAL, attributes={"policy": "profile-test"},
    )
    owner = security.auth.actor
    access = StorageAccessContext(actor=owner, attributes={"policy": "profile-test"})
    config = document_config(tmp_path)
    config["engine"]["default"]["target"] = engine
    with closing(assemble_runtime(config=config)) as runtime, monkeypatch.context() as policy:
        api = runtime.api
        store = built_component(MemoryEngine).document_store
        denied = []

        def authorize(context, scope, action, resource):
            if resource in {"memory_unit", "document_shadow"}:
                assert context == access
                if (scope, action) in denied:
                    raise PermissionDeniedError("storage policy")

        policy.setattr(store.security, "authorize", authorize)
        context = Context(scope=owner)
        snapshot = api.read_md_file(
            context, "user_profile.md", whole_document=True, security=security,
        )
        assert snapshot == {"body": "", "revision": ""}
        denied.append((owner, StorageAction.UPDATE))
        with pytest.raises(PermissionDeniedError, match="storage policy"):
            api.edit_md_file(
                context, "user_profile.md", "", "new",
                revision=snapshot["revision"], security=security,
            )
        assert api.read_md_file(
            context, "user_profile.md", whole_document=True, security=security,
        ) == snapshot
        upper, _ = store.profile_input_window(owner, 0, access=access)
        bucket = replace(owner, session="session")
        denied.append((bucket, StorageAction.GET))
        with pytest.raises(PermissionDeniedError, match="storage policy"):
            store.profile_inputs(owner, [bucket], 0, upper, access=access)
        denied.append((owner, StorageAction.GET))
        with pytest.raises(PermissionDeniedError, match="storage policy"):
            api.read_md_file(context, "user_profile.md", whole_document=True, security=security)
        with pytest.raises(PermissionDeniedError, match="storage policy"):
            store.profile_input_window(owner, 0, access=access)


@pytest.mark.parametrize("strategy", ["default", "named", "inline"])
def test_cloud_engine_generates_profile_with_selected_strategy(tmp_path, monkeypatch, strategy):
    from jiuwen_memory.api import EvolveMode, assemble_runtime
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.construction.bootstrap import register_constructors
    from jiuwen_memory.construction.profile_merge import ProfileMerge, ProfileMergeProducer
    from jiuwen_memory.storage.markdown_impl import profile_document

    security = internal_context(build_dev_authenticator())
    owner = security.auth.actor
    config = document_config(tmp_path)
    config["engine"]["default"]["target"] = "cloud"
    evidence = "Management updates open with the conclusion."
    default_body = "## Reporting\nYou lead with the conclusion."
    monkeypatch.setattr(EchoLLM, "chat", lambda *_args, **_kwargs: default_body)
    selected_batches = []

    class TestProfileMerge(ProfileMerge):
        def merge(self, current_profile, new_memories):
            selected_batches.append((current_profile, list(new_memories)))
            return f"Evidence: {new_memories[0]}"

    register_constructors()
    with ProfileMergeProducer.registration_scope():
        if strategy != "default":
            ProfileMergeProducer.register("test_evidence")(lambda _config: TestProfileMerge())
            selection = {"target": "test_evidence"}
            if strategy == "named":
                config["profile_merge"] = {"evidence": selection}
            config["globals"]["memory_consolidation"] = {
                "profile_merge": "evidence" if strategy == "named" else selection,
            }
        runtime = assemble_runtime(config=config)

    with closing(runtime):
        api = runtime.api
        api.add(evidence, owner, security=security)
        job_id = api.evolve(owner, EvolveMode.MEMORY_CONSOLIDATE, security=security)
        assert job_id
        deadline = time.monotonic() + 5
        while True:
            job = api.job_status(job_id, scope=owner, security=security)
            if job.status.value not in {"pending", "running"} or time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        assert job.status.value == "succeeded", job.detail
        assert job.detail["profile_path"] == profile_document.relative_path(owner)
        snapshot = api.read_md_file(
            Context(scope=owner), "user_profile.md", whole_document=True, security=security,
        )
        expected = default_body if strategy == "default" else f"Evidence: {evidence}"
        assert snapshot["body"] == expected + "\n"
        if strategy != "default":
            assert selected_batches == [("", [evidence])]


def test_profile_scheduler_preserves_custom_store_and_retries_registration(tmp_path, monkeypatch):
    from jiuwen_memory.api import EvolveMode, _prepare_document_dreaming
    from jiuwen_memory_entry.core.dev_security import with_local_dev_security
    from jiuwen_memory_entry.core.profiles import Config
    from jiuwen_memory_entry.http_server.__main__ import HttpServer

    memory = document_config(tmp_path)
    memory.pop("security", None)
    custom = {"target": "memory"}
    memory.setdefault("kv_store", {})["memory_background"] = custom
    prepared, _, _ = _prepare_document_dreaming(memory, resident=True)
    name = prepared["globals"]["dreaming_registry_store"]
    assert name != "memory_background"
    assert prepared["kv_store"]["memory_background"] == custom
    assert _prepare_document_dreaming(prepared, resident=True)[0] == prepared
    server = HttpServer.build(with_local_dev_security(Config(settings={"memory_api": prepared})))
    try:
        security = internal_context(build_dev_authenticator())
        attempts = []

        def register(scope, mode, **kwargs):
            assert mode is EvolveMode.MEMORY_CONSOLIDATE
            assert kwargs == {
                "dreaming": True, "security": security, "interval": 14400, "reuse_existing": True,
            }
            attempts.append(scope)
            if len(attempts) == 1:
                raise RuntimeError("scheduler offline")

        monkeypatch.setattr(server.api, "evolve", register)
        server.start()
        for _ in range(2):
            server.register_profile_owner(security)
        assert attempts == [security.auth.actor, security.auth.actor]
    finally:
        server.close()


def test_profile_skips_document_store_without_summary_support(
    tmp_path, monkeypatch, built_component,
):
    from jiuwen_memory.api import EvolveMode, UnsupportedCapabilityError, assemble_runtime
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex

    monkeypatch.setattr(SqliteDocumentShadowIndex, "supports_profile_inputs", False)
    monkeypatch.setattr(
        EchoLLM, "chat", lambda *_args, **_kwargs: "喜欢吃苹果。",
    )
    security = internal_context(build_dev_authenticator())
    owner = security.auth.actor
    runtime = assemble_runtime(config=document_config(tmp_path))
    try:
        with pytest.raises(UnsupportedCapabilityError, match="incremental profile inputs"):
            runtime.api.read_md_file(
                Context(scope=owner), "user_profile.md", whole_document=True, security=security,
            )
        with pytest.raises(UnsupportedCapabilityError, match="incremental profile inputs"):
            runtime.api.edit_md_file(
                Context(scope=owner), "user_profile.md", "", "body",
                revision="revision", security=security,
            )
        built_component(MemoryEngine).document_store.add(owner, [
            MemoryUnit(
                id=identifier, scope=owner, tier=MemoryTier.SEMANTIC,
                segments=[Segment(content="喜欢吃苹果")],
                system_metadata={"memory_class": "long_term_memory"},
            ) for identifier in ("a", "b")
        ])
        job_id = runtime.api.evolve(owner, EvolveMode.MEMORY_CONSOLIDATE, security=security)
        deadline = time.monotonic() + 5
        while True:
            job = runtime.api.job_status(job_id, scope=owner, security=security)
            if job.status.value not in {"pending", "running"}:
                break
            assert time.monotonic() < deadline, job.detail
            time.sleep(0.01)
        assert job.status.value == "succeeded", job.detail
        assert job.detail["archived_ids"] == ["b"]
        assert "profile_path" not in job.detail
        assert job.detail["summary_paths"] == ["memory/memory_summary.md"]
        summary = (tmp_path / "memory" / "memory_summary.md").read_text(encoding="utf-8")
        assert summary.startswith("# 长期记忆摘要\n\n")
        assert "<!--" not in summary
        assert not (tmp_path / "memory" / ".memory_summary.meta.json").exists()
        assert not (tmp_path / "memory" / ".memory_summary.lock").exists()
        assert summary.count("喜欢吃苹果") == 1
    finally:
        runtime.close()


def test_long_term_summary_preserves_unreadable_sources_but_clears_deleted_ones(
    tmp_path, built_component,
):
    from jiuwen_memory.api import assemble_runtime
    from jiuwen_memory.construction.evolver_impl.long_term_memory_summary import (
        LongTermMemorySummary,
    )
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.storage.security import StorageAccessContext
    from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex

    security = internal_context(build_dev_authenticator())
    owner = security.auth.actor
    access = StorageAccessContext(actor=owner)
    with closing(assemble_runtime(config=document_config(tmp_path))) as runtime:
        unit = runtime.api.add("Use Markdown", owner, security=security)[0]
        store = built_component(MemoryEngine).document_store
        model = SimpleNamespace(chat=lambda messages, **_options: "保留 Markdown 格式。")
        summary = LongTermMemorySummary(store, lambda: model)

        def generate():
            return summary.summarize_documents(
                owner, [owner], None, lambda _: True, lambda _: True, lambda: None,
                access, authorize_publish=lambda: None,
            )

        generate()
        path = tmp_path / "memory/memory_summary.md"
        previous = path.read_bytes()
        assert "保留 Markdown 格式。" in previous.decode()
        with patch.object(SqliteDocumentShadowIndex, "list_units", return_value=[(unit.id, b"{}")]):
            assert store.list(owner, access=access).count == 0
            with pytest.raises(BackendError):
                generate()
        assert path.read_bytes() == previous

        store.delete(owner, [unit.id], access=access)
        with patch.object(SqliteDocumentShadowIndex, "summary_headers", return_value={}):
            assert generate() == []
            assert path.read_bytes() == previous
            assert not summary.read(owner, "memory/MEMORY.md", lambda _: True, access)["body"]
        generate()
        assert "暂无可保留的长期记忆。" in path.read_text(encoding="utf-8")

        path.write_text("用户手工整理的正文", encoding="utf-8")
        generate()
        assert path.read_text(encoding="utf-8") == "用户手工整理的正文"


def test_long_term_summary_rechecks_selected_memory_before_publish(
    tmp_path, monkeypatch, built_component,
):
    from jiuwen_memory.api import EvolveMode, assemble_runtime
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.control.engine import MemoryEngine

    security = internal_context(build_dev_authenticator())
    owner = security.auth.actor
    with closing(assemble_runtime(config=document_config(tmp_path))) as runtime:
        store = built_component(MemoryEngine).document_store
        store.add(owner, [MemoryUnit(
            id="a", scope=owner, tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="持续使用红苹果")],
            system_metadata={"memory_class": "long_term_memory"},
        )])

        def respond(_self, messages, **_kwargs):
            if "未来仍值得查阅" in messages[0].content:
                [unit] = store.get(owner, ["a"])
                unit.segments[0].content = "持续使用青苹果"
                store.update(owner, [unit])
                return "喜欢吃苹果。"
            return "记录长期偏好。"

        monkeypatch.setattr(EchoLLM, "chat", respond)
        job_id = runtime.api.evolve(owner, EvolveMode.MEMORY_CONSOLIDATE, security=security)
        deadline = time.monotonic() + 5
        while True:
            job = runtime.api.job_status(job_id, scope=owner, security=security)
            if job.status.value not in {"pending", "running"}:
                break
            assert time.monotonic() < deadline, job.detail
            time.sleep(0.01)
        assert job.status.value == "failed" and job.detail["error_type"] == "ConflictError"
        assert store.get(owner, ["a"])[0].content == "持续使用青苹果"
        assert not (tmp_path / "memory" / "memory_summary.md").exists()


def test_portal_profile_summary_reads_and_edits_existing_dreaming_document(
    tmp_path, built_component, monkeypatch,
):
    from jiuwen_memory.api import assemble_runtime
    from jiuwen_memory.api.memory_api_impl.dreaming import DreamingCoordinator
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.storage.markdown_impl import profile_document
    from jiuwen_memory_entry.portal.hosting import start_portal

    security = internal_context(build_dev_authenticator())
    owner = security.auth.actor

    def respond(_model, messages, **_options):
        payload = json.loads(messages[-1].content)
        if "new_memories" in payload:
            return payload["current_profile"]
        return _summary_reply(payload)

    monkeypatch.setattr(EchoLLM, "chat", respond)
    path = tmp_path / profile_document.relative_path(owner)
    path.parent.mkdir(parents=True)
    initial_text = "## 用户偏好\n- 先给结论。\n\n<!-- keywords: 结论优先 | 中文交流 -->\n"
    path.write_text(profile_document.pack(initial_text, 7), encoding="utf-8")
    runtime = assemble_runtime(config=document_config(tmp_path))
    try:
        portal = start_portal(runtime, security_provider=lambda: security)
        try:
            browser = Browser(portal.launch_url())
            with browser.opener.open(urljoin(browser.origin, "/portal/"), timeout=5) as page:
                html = page.read().decode()
            assert 'class="overview-emblem"' in html
            assert html.index('id="overview-sources"') < html.index('id="profile-summary"')
            assert html.index('id="profile-summary"') < html.index('id="memories"')
            assert 'id="update-profile-summary"' in html
            assert 'id="dreaming-controls"' in html
            assert browser.call("dreaming-activity", {}) == (
                200, {"available": True, "latest": None, "active": None, "completed": None},
            )
            assert browser.call("dreaming-activity", {"scope": {"user": "other"}})[0] == 400
            status, initial = browser.call("profile_summary", {})
            assert status == 200 and initial["body"] == "## 用户偏好\n- 先给结论。\n"
            assert initial["keywords"] == "结论优先 | 中文交流"
            assert browser.call("profile-summary", {"scope": {"user": "other"}})[0] == 400
            with pytest.raises(PermissionDeniedError):
                runtime.api.read_md_file(
                    Context(scope=replace(owner, user="other")), "user_profile.md",
                    whole_document=True, security=security,
                )
            with pytest.raises(PermissionDeniedError):
                runtime.api.edit_md_file(
                    Context(scope=replace(owner, user="other")), "user_profile.md", "", "other",
                    revision=initial["revision"], security=security,
                )
            with pytest.raises(ValidationError, match="line_range"):
                runtime.api.read_md_file(
                    Context(scope=owner), "user_profile.md", line_range=(1, 2),
                    whole_document=True, security=security,
                )
            assert browser.call("profile-summary-edit", {"body": "new", "revision": None})[0] == 400
            status, saved = browser.call("profile_summary_edit", {
                "body": "## 个人偏好与协作方式\n回答用中文。\n",
                "revision": initial["revision"],
            })
            assert status == 200
            assert profile_document.unpack(path.read_text(encoding="utf-8")) == (saved["body"], 7)
            assert browser.call("profile-summary-edit", {
                "body": "stale", "revision": initial["revision"],
            })[0] == 409
            assert browser.call("profile-summary", {}) == (200, saved)
            assert browser.call("evolve", {"dreaming": True})[0] == 400
            assert browser.call("evolve", {"scope": {"user": "other"}})[0] == 400
            status, submitted = browser.call("evolve", {})
            assert status == 200
            job_id = submitted["job_id"]
            assert job_id
            assert browser.call("job_status", {"job_id": job_id, "scope": {}})[0] == 400
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                status, job = browser.call("job_status", {"job_id": job_id})
                assert status == 200
                if job["status"] not in {"pending", "running"}:
                    break
                time.sleep(0.02)
            assert job["status"] == "succeeded" and job["changes"] == []
            assert job["participating_count"] == 0 and job["profile_updated"] is False
            assert browser.call("profile-summary", {}) == (200, saved)
            store = built_component(MemoryEngine).document_store
            store.add(owner, [
                MemoryUnit(
                    id=identifier, scope=owner, tier=MemoryTier.SEMANTIC,
                    segments=[Segment(content="长期使用有机苹果")],
                    system_metadata={
                        "memory_class": "long_term_memory", "md_title": f"苹果 {identifier}",
                    },
                )
                for identifier in ("a", "b")
            ])
            status, submitted = browser.call("evolve", {})
            assert status == 200
            status, activity = browser.call("dreaming_activity", {})
            assert status == 200 and activity["completed"]["automatic"] is False
            assert activity["completed"]["participating_count"] == 2
            (change,) = activity["completed"]["changes"]
            assert change["action"] == "duplicate"
            assert change["kept"]["unit_id"] == "a" and change["retired"]["unit_id"] == "b"
            assert [change[role]["title"] for role in ("kept", "retired")] == ["苹果 a", "苹果 b"]
            read_activity = DreamingCoordinator.consolidation_activity

            def activity_after_skipped_run(coordinator, scope):
                coordinator.note_consolidation_activity(scope, None, automatic=True)
                return read_activity(coordinator, scope)

            with patch.object(
                DreamingCoordinator, "consolidation_activity", activity_after_skipped_run,
            ):
                status, skipped = browser.call("dreaming-activity", {})
            assert status == 200 and skipped["latest"]["status"] == "skipped"
            assert skipped["completed"]["changes"] == [change]
            reference = {key: change["retired"][key] for key in ("scope", "unit_id")}
            status, retired = browser.call("get", reference)
            assert status == 200
            (event,) = retired["system_metadata"]["dreaming_history"]
            assert json.loads(event)["kept"]["unit_id"] == "a"
            assert browser.call("evolve", {})[0] == 200
            status, retired = browser.call("get", reference)
            assert status == 200 and retired["system_metadata"]["dreaming_history"] == [event]
            for unexpected_job in (
                SimpleNamespace(scope=replace(owner, user="other"), mode="memory_consolidate"),
                SimpleNamespace(scope=owner, mode="extract"),
            ):
                with patch.object(runtime.api, "job_status", return_value=unexpected_job):
                    assert browser.call("job_status", {"job_id": job_id})[0] == 404
        finally:
            portal.close()
    finally:
        runtime.close()


def test_correction_waits_for_watcher_and_preserves_history(
    tmp_path, monkeypatch, document_watchdogs,
):
    from jiuwen_memory.api import assemble_runtime
    from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex
    from jiuwen_memory_entry.portal.hosting import runtime_request

    runtime = assemble_runtime(config=document_config(tmp_path, watch=True))
    security = internal_context(build_dev_authenticator())
    scope = Scope(org="local", user="developer")
    snapshot_read, resume = Event(), Event()
    try:
        old = runtime.api.add("old content", scope, security=security)[0]
        path = tmp_path / old.system_metadata["md_filename"]
        watchdog, = document_watchdogs
        original_list = SqliteDocumentShadowIndex.list_units_by_md

        def pause_after_snapshot(index, *args, **kwargs):
            rows = original_list(index, *args, **kwargs)
            if kwargs.get("lifecycle") == "active" and not snapshot_read.is_set():
                snapshot_read.set()
                assert resume.wait(5)
            return rows

        monkeypatch.setattr(SqliteDocumentShadowIndex, "list_units_by_md", pause_after_snapshot)
        # Startup reconcile has its own unit test (test_startup_reconcile); this case
        # targets the event-driven path only, so skip the extra reconcile query.
        from jiuwen_memory.storage.watchdog_impl.local_watchdog import LocalWatchdog

        monkeypatch.setattr(LocalWatchdog, "reconcile_all", lambda self: 0)
        runtime.start()
        watchdog.schedule_sync(str(path))
        assert snapshot_read.wait(5), "watchdog did not start reconciliation"
        with ThreadPoolExecutor(1) as pool:
            correction = pool.submit(
                runtime_request,
                runtime, security.auth, "update",
                {"scope": vars(scope), "unit_id": old.id, "patch": {"content": "new content"}},
                scope,
            )
            try:
                with pytest.raises(TimeoutError):
                    correction.result(timeout=0.1)
            finally:
                resume.set()
            corrected = correction.result(timeout=5)

        # Reconcile again after correction: old content must stay historical.
        # Direct reconciliation makes the post-correction result deterministic.
        # pylint: disable=protected-access
        watchdog._run_sync(str(path.relative_to(tmp_path)), False, watchdog._generation)
        # pylint: enable=protected-access
        items = runtime.api.list(scope, security=security).items
        assert sorted((item.content, item.lifecycle.value) for item in items) == [
            (memory_content(corrected), "active"), ("old content", "superseded"),
        ]
    finally:
        resume.set()
        runtime.close()


def test_watcher_sync_does_not_block_writes_in_another_document_root(
    tmp_path, monkeypatch, document_watchdogs,
):
    from jiuwen_memory.api import assemble_runtime

    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    first = assemble_runtime(config=document_config(first_root, watch=True))
    second = assemble_runtime(config=document_config(second_root))
    security = internal_context(build_dev_authenticator())
    scope = Scope(org="local", user="developer")
    syncing, release = Event(), Event()
    try:
        original = first.api.add("first content", scope, security=security)[0]
        path = first_root / original.system_metadata["md_filename"]
        watchdog, = document_watchdogs
        # Hook the worker body to hold the actual resource locks during the test.
        sync_one = watchdog._sync_one  # pylint: disable=protected-access

        def hold_sync(md_filename, deleted):
            syncing.set()
            assert release.wait(10)
            return sync_one(md_filename, deleted)

        monkeypatch.setattr(watchdog, "_sync_one", hold_sync)
        first.start()
        watchdog.schedule_sync(str(path))
        with ThreadPoolExecutor(1) as pool:
            try:
                assert syncing.wait(5)
                written = pool.submit(second.api.add, "second content", scope, security=security)
                assert written.result(timeout=5)
            finally:
                release.set()
    finally:
        release.set()
        second.close()
        first.close()


def test_shared_portal_logs_safe_startup_error(tmp_path, caplog):
    from jiuwen_memory_entry.portal import shared

    location = shared.SharedPortalLocation((str(tmp_path), str(tmp_path / "index.db")))
    script = (
        "import sys\n"
        "sys.stderr.write('x' * 131072 + '\\n')\n"
        "sys.stderr.write(\"pywintypes.error: (5, 'CreateNamedPipe', 'private-path')\\n\")\n"
        "sys.exit(7)\n"
    )
    process = subprocess.Popen([sys.executable, "-c", script], stderr=subprocess.PIPE)
    with (
        patch.object(shared.subprocess, "Popen", return_value=process),
        pytest.raises(BackendError, match="shared Portal process could not start"),
    ):
        location.register("0" * 32, {"port": 0, "origins": []})
    assert "exit code 7); stderr: pywintypes.error [WinError 5]" in caplog.text
    assert "private-path" not in caplog.text
    assert "x" * 100 not in caplog.text


def test_shared_portal_logs_ready_timeout(tmp_path, monkeypatch, caplog):
    from jiuwen_memory_entry.portal import shared

    location = shared.SharedPortalLocation((str(tmp_path), str(tmp_path / "index.db")))
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stderr=subprocess.PIPE,
    )
    monkeypatch.setattr(shared, "_START_TIMEOUT", 0.15)
    with (
        patch.object(shared.subprocess, "Popen", return_value=process),
        pytest.raises(BackendError, match="shared Portal process could not start"),
    ):
        location.register("0" * 32, {"port": 0, "origins": []})
    assert "startup timed out after 0.15 s" in caplog.text
    assert process.returncode is not None


def test_personal_search_keeps_exact_session_and_source_before_top_k(tmp_path):
    from jiuwen_memory.api import assemble_runtime

    auth = build_dev_authenticator()
    security = internal_context(auth)
    runtime = assemble_runtime(config=document_config(tmp_path))
    scopes = [Scope(org="local", user="developer", agent="design", session=s) for s in ("a", "b")]
    try:
        expected = {}
        for scope in scopes:
            for source in ("source-one", "source-two"):
                unit = runtime.api.add(
                    f"ocean memory {scope.session} {source}", scope, security=security,
                    system_metadata={"source_app": source},
                )[0]
                expected[unit.id] = (scope, source)

        def search(top_k, source=None):
            context = Context(extensions={"personal": {"source": source}})
            return runtime.api.search("ocean", context, security=security, top_k=top_k).items

        hits = search(10)
        assert len(hits) == len(expected)
        assert len({hit.item.unit_id for hit in hits}) == len(expected)
        assert all(hit.scope == expected[hit.item.unit_id][0] for hit in hits)
        assert {hit.scope.session for hit in hits} == {"a", "b"}
        for source in ("source-one", "source-two"):
            hits = search(2, source)
            assert len(hits) == 2
            assert all(expected[hit.item.unit_id][1] == source for hit in hits)
            assert {hit.scope.session for hit in hits} == {"a", "b"}
    finally:
        runtime.close()


@pytest.mark.parametrize("corrupt_overlay", [False, True])
def test_disabled_sdk_portal_does_not_touch_optional_overlay(tmp_path, corrupt_overlay):
    auth = build_dev_authenticator()
    config = document_config(tmp_path)
    overlay = tmp_path / "memory" / ".shadow" / "portal-config.db"
    original = b"invalid optional overlay"
    if corrupt_overlay:
        overlay.parent.mkdir(parents=True)
        overlay.write_bytes(original)
        overlay.chmod(0o600)

    async def run():
        provider = AgentMemoryMemoryProvider(
            config_dict=config, security_provider=lambda: internal_context(auth),
            portal={"enabled": False},
        )
        try:
            provider.get_tool_schemas()
            runtime = provider.runtime
            assert runtime is not None
            assert runtime.configuration is None
            await provider.initialize()
            assert provider.runtime is runtime
            assert await provider.open_portal() is None
            assert await provider.runtime.api.add_async(
                "disabled portal still writes memory", Scope(org="local", user="developer"),
                security=internal_context(auth),
            )
            if corrupt_overlay:
                assert overlay.read_bytes() == original
            else:
                assert not overlay.exists()
        finally:
            await provider.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("vector", [False, True])
def test_personal_search_with_distractors_beyond_recall_window(tmp_path, vector):
    from jiuwen_memory.api import assemble_runtime

    config = document_config(tmp_path)
    if vector:
        pytest.importorskip("sqlite_vec")
    else:
        config["shadow_index"]["default"]["params"].pop("embedder", None)
    security = internal_context(build_dev_authenticator())
    runtime = assemble_runtime(config=config)
    own = Scope(org="local", user="developer", agent="design", session="a")
    other = Scope(org="local", user="developer", agent="design", session="b")
    try:
        target = runtime.api.add(
            "ocean " + "filler " * 40, own, security=security,
            system_metadata={"source_app": "own"},
        )[0]
        for _index in range(65):
            runtime.api.add("ocean", other, security=security,
                            system_metadata={"source_app": "other"})

        def search(top_k, source=None):
            context = Context(extensions={"personal": {"source": source}})
            return runtime.api.search("ocean", context, security=security, top_k=top_k).items

        assert {hit.scope.session for hit in search(2)} == {"a", "b"}
        # Also protect a source within one session, where scope-only filtering is insufficient.
        for _index in range(65):
            runtime.api.add("ocean", own, security=security,
                            system_metadata={"source_app": "other"})
        for source in ("own", ""):
            if source == "":
                extra = runtime.api.add("ocean faint", own, security=security)[0]
                expected_id = extra.id
            else:
                expected_id = target.id
            hits = search(1, source)
            assert len(hits) == 1 and hits[0].item.unit_id == expected_id
            assert hits[0].scope == own
    finally:
        runtime.close()


@pytest.mark.parametrize("source", ["inline", "file"])
@pytest.mark.parametrize("scene", ["agent", "code"])
def test_sdk_embedded_portal_writes_into_rail_scope(tmp_path, scene, source):
    auth = build_dev_authenticator()

    def security():
        return internal_context(auth)

    async def run():
        config = document_config(tmp_path)
        if scene == "code":
            config["globals"]["write_document"] = False
        options = {"config_dict": config}
        if source == "file":
            path = tmp_path / "memory.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            options = {"config_path": str(path)}
        target = {"instance_id": f"{scene}-{source}"} if os.name in ("posix", "nt") else {}
        provider = AgentMemoryMemoryProvider(
            **options, security_provider=security, scene=scene, project="demo",
            portal=target,
        )
        await provider.initialize(
            scope_id="local", user_id="developer", agent_id="rail", session_id="session",
        )
        try:
            url = await provider.open_portal()
            parts = urlsplit(url)
            origin = f"{parts.scheme}://{parts.netloc}"
            token = parse_qs(parts.fragment)["access"][0]

            def use_portal():
                opener = build_opener(ProxyHandler({}))
                with opener.open(f"{origin}/portal/", timeout=5) as page:
                    assert page.headers.get("Content-Security-Policy") is None
                    assert page.headers.get("X-Frame-Options") is None

                def post(action, body, session=None):
                    headers = {"Origin": origin, "Content-Type": "application/json"}
                    if session:
                        headers["X-Memory-Portal-Session"] = session
                    request = Request(
                        origin + ("/portal/api/" if action == "bootstrap" else "/v1/") + action,
                        json.dumps(body).encode(), headers=headers,
                    )
                    with opener.open(request, timeout=5) as result:
                        return json.load(result)

                session = post("bootstrap", {"token": token, "embedded": True})["session_token"]
                settings = post("read_config", target, session)
                assert settings["available"], settings
                page = post("list", personal_list(), session)
                assert page["add_context"] == {"agent": "rail", "agent_locked": True}
                with pytest.raises(HTTPError) as error:
                    post("add", {"content": "wrong agent", "scope": {"agent": "other"}}, session)
                assert error.value.code == 403
                with pytest.raises(HTTPError) as error:
                    post("add", {
                        "content": "wrong project", "scope": {},
                        "system_metadata": {"project": "../escape"},
                    }, session)
                assert error.value.code == 400
                return post("add", {
                    "content": "ocean project memory", "scope": {},
                    "system_metadata": {"project": "demo"},
                }, session)

            added = await asyncio.to_thread(use_portal)
            assert added[0]["system_metadata"]["project"] == "demo"
            assert added[0]["scope"]["agent"] == "rail"
            tool = ("agent_memory_coding_memory_search" if scene == "code"
                    else "agent_memory_search")
            result = await provider.handle_tool_call(
                tool, {"query": "ocean", "project": "demo"},
            )
            assert "ocean project memory" in result, result
        finally:
            await provider.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("engine", ["agent", "cloud"])
def test_memory_consolidation_discovers_same_id_updates_and_archives_duplicates(
    tmp_path, monkeypatch, engine, built_component,
):
    from jiuwen_memory.api import EvolveMode, assemble_runtime
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.common.type_def import LifecycleState, MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.control.types import MemoryPatch, UpdateMode

    security = internal_context(build_dev_authenticator())
    owner = security.auth.actor
    config = document_config(tmp_path)
    config["engine"]["default"]["target"] = engine

    def respond(_model, messages, **_kwargs):
        request = json.loads(messages[-1].content)
        if "new_memories" in request:
            return "## 水果\n" + "\n".join(request["new_memories"])
        if "未来仍值得查阅" in messages[0].content:
            return _summary_reply(request)
        return json.dumps({
            "decisions": [{**pair, "action": "keep"} for pair in request["pairs"]],
        })

    monkeypatch.setattr(EchoLLM, "chat", respond)
    with closing(assemble_runtime(config=config)) as runtime:
        api = runtime.api
        store = built_component(MemoryEngine).document_store
        initial = "我喜欢吃苹果"
        for identifier in ("apple-a", "apple-b", "apple-c", "apple-middle", "apple-archival"):
            metadata = {"memory_class": "user_profile"}
            if identifier == "apple-middle":
                metadata["middle"] = "true"
            bucket = replace(owner, session="another-chat") if identifier == "apple-b" else owner
            tier = MemoryTier.ARCHIVAL if identifier == "apple-archival" else MemoryTier.SEMANTIC
            store.add(bucket, [MemoryUnit(
                id=identifier, scope=bucket, tier=tier,
                segments=[Segment(content=initial)], system_metadata=metadata,
            )])

        def dream():
            job_id = api.evolve(owner, EvolveMode.MEMORY_CONSOLIDATE, security=security)
            deadline = time.monotonic() + 5
            while True:
                job = api.job_status(job_id, scope=owner, security=security)
                if job.status.value not in {"pending", "running"}:
                    break
                assert time.monotonic() < deadline, job.detail
                time.sleep(0.01)
            assert job.status.value == "succeeded", job.detail
            return job.detail

        assert set(dream()["archived_ids"]) == {"apple-b", "apple-c"}
        cross_chat = replace(owner, session="another-chat")
        assert store.get(cross_chat, ["apple-b"])[0].lifecycle is LifecycleState.ARCHIVED
        assert store.get(owner, ["apple-c"])[0].lifecycle is LifecycleState.ARCHIVED
        assert store.get(owner, ["apple-middle"])[0].lifecycle is LifecycleState.ACTIVE
        assert store.get(owner, ["apple-archival"])[0].lifecycle is LifecycleState.ACTIVE
        assert (tmp_path / "USER.md").read_text(encoding="utf-8").count(initial) == 3
        edited = "我喜欢吃脆一点的苹果"
        unit = api.update(
            "apple-a", owner, MemoryPatch(content=edited, mode=UpdateMode.OVERWRITE),
            security=security,
        )
        assert unit.id == "apple-a"
        assert "archived_ids" not in dream()
        snapshot = api.read_md_file(
            Context(scope=owner), "user_profile.md", whole_document=True, security=security,
        )
        assert edited in snapshot["body"]



@pytest.mark.parametrize("engine, kv", [
    ("agent", "sqlite"), ("cloud", "sqlite"), ("in_memory", "memory"),
    ("agent", "memory"),
])
def test_default_kv_dreaming_updates_memory_units_without_a_profile(
    tmp_path, monkeypatch, engine, kv, built_component,
):
    from jiuwen_memory.api import EvolveMode, assemble_runtime
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.common.type_def import LifecycleState, MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.control.types import MemoryPatch, UpdateMode
    from jiuwen_memory.storage.store_manager import StoreManager

    security = internal_context(build_dev_authenticator())
    owner = security.auth.actor
    config = document_config(tmp_path)
    config["engine"]["default"]["target"] = engine
    config["globals"]["write_document"] = False
    config["globals"]["vector_enabled"] = True
    config["constructor"]["default"] = {"target": "hybrid"}
    config["vector_store"] = {"default": "memory"}
    config["embedder"]["dreaming"] = {"target": "hashing", "params": {"embedder_dim": 32}}
    if kv != "sqlite":
        config["globals"]["memory_consolidation"] = {"embedder": "dreaming"}
    config["kv_store"]["default"] = (
        {"target": "sqlite",
         "params": {"db_path": str(tmp_path / "ordinary.db"), "fixed_path": True}}
        if kv == "sqlite" else {"target": "memory"}
    )

    def unexpected_llm(*_args, **_kwargs):
        pytest.fail("Exact duplicates do not need an LLM or a user profile")

    def dream(api, expected_status="succeeded"):
        job_id = api.evolve(owner, EvolveMode.MEMORY_CONSOLIDATE, security=security)
        deadline = time.monotonic() + 5
        while True:
            job = api.job_status(job_id, scope=owner, security=security)
            if job.status.value not in {"pending", "running"}:
                assert job.status.value == expected_status, job.detail
                assert "profile_path" not in job.detail
                return job.detail
            assert time.monotonic() < deadline, "Default-index consolidation did not finish"
            time.sleep(0.01)

    monkeypatch.setattr(EchoLLM, "chat", unexpected_llm)
    with ExitStack() as runtimes:
        first = runtimes.enter_context(closing(assemble_runtime(config=config)))
        store = built_component(MemoryEngine).document_store
        vectors = store.consolidation_vectors(owner, ["喜欢梨"])
        assert len(vectors[0]) == (64 if kv == "sqlite" else 32)
        for identifier, text in (("a", "喜欢梨"), ("b", "喜欢苹果"), ("c", "喜欢梨")):
            store.add(owner, [MemoryUnit(
                id=identifier, scope=owner, tier=MemoryTier.SEMANTIC,
                segments=[Segment(content=text)],
            )])
        assert dream(first.api)["archived_ids"] == ["c"]

        if kv == "sqlite":
            first.close()
            config["globals"]["memory_consolidation"] = {"embedder": "dreaming"}
            api = runtimes.enter_context(closing(assemble_runtime(config=config))).api
            assert not dream(api).get("archived_ids")
            store = built_component(MemoryEngine).document_store
            assert len(store.consolidation_vectors(owner, ["喜欢梨"])[0]) == 32
        else:
            api = first.api
        api.update("b", owner, MemoryPatch(content="喜欢梨", mode=UpdateMode.OVERWRITE),
                   security=security)
        assert dream(api)["archived_ids"] == ["b"]
        store = built_component(MemoryEngine).document_store
        assert store.get(owner, ["b"])[0].lifecycle is LifecycleState.ARCHIVED
        assert store.get(owner, ["a"])[0].provenance == ["c", "b"]
        store.add(owner, [MemoryUnit(
            id="d", scope=owner, tier=MemoryTier.SEMANTIC, segments=[Segment(content="喜欢梨")],
        )])
        refresh = built_component(MemoryEngine).refresh_consolidated_units

        def failed_refresh(_units):
            raise BackendError("index unavailable")

        with monkeypatch.context() as failed:
            failed.setattr(store, "_consolidation_refresh", failed_refresh)
            detail = dream(api, "failed")
            assert detail["error_type"] == "BackendError"
            assert detail["updated_ids"] == "a"
            assert detail["archived_ids"] == ["d"]
            assert detail["consolidation_changes"][0]["action"] == "duplicate"
            assert detail["partial_write"] == "true"
            assert detail["retry_requires_reconciliation"] == "true"
            assert store.get(owner, ["d"])[0].lifecycle is LifecycleState.ARCHIVED

        def repair_key(version):
            target = ["personal", owner.org, owner.space, owner.user]
            key = json.dumps([version, target], ensure_ascii=False)
            digest = hashlib.sha256(key.encode()).hexdigest()
            return f"/dreaming/consolidation/{digest}/repair"

        kv_store = built_component(StoreManager).kv()
        v3 = repair_key("clusters-v3")
        v2 = repair_key("clusters-v2")
        journal = kv_store.get(owner, v3)
        assert kv_store.compare_and_swap(owner, v3, journal, None)
        assert kv_store.compare_and_swap(owner, v2, None, journal)
        repaired = []

        def observe_refresh(units):
            repaired.extend(unit.id for unit in units)
            refresh(units)

        monkeypatch.setattr(store, "_consolidation_refresh", observe_refresh)
        assert not dream(api).get("archived_ids")
        assert repaired == ["a", "d"]
    assert not list(tmp_path.rglob("user_profile.md"))


@pytest.mark.parametrize("cap,expected", [(None, 16384), (4096, 4096)])
def test_swarm_dreaming_request_limits(tmp_path, monkeypatch, built_component, cap, expected):
    from jiuwen_memory.api import EvolveMode, assemble_runtime
    from jiuwen_memory.common.llm.llm_impl.openai_llm import OpenAILLM
    from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex

    config = document_config(tmp_path)
    config["globals"].update(llm_max_tokens=4096, llm_api_key="dummy")
    config["llm"] = {"default": "openai"}
    security = internal_context(build_dev_authenticator())
    owner = security.auth.actor
    requests = set()

    def respond(*, messages, max_tokens, **_kwargs):
        payload = json.loads(messages[-1]["content"])
        if "pairs" in payload:
            requests.add(("dedup", max_tokens))
            content = json.dumps({
                "decisions": [{**pair, "action": "keep"} for pair in payload["pairs"]],
            })
        elif "new_memories" in payload:
            requests.add(("profile", max_tokens))
            content = "## 偏好\n喜欢苹果"
        else:
            requests.add(("summary", max_tokens))
            content = _summary_reply(payload)
        choice = SimpleNamespace(message=SimpleNamespace(content=content), finish_reason="stop")
        return SimpleNamespace(choices=[choice])

    def embed(_index, _scope, texts, **_kwargs):
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(OpenAILLM, "max_output_tokens", cap)
    monkeypatch.setattr(SqliteDocumentShadowIndex, "consolidation_vectors", embed)
    with patch("openai.OpenAI") as client, closing(assemble_runtime(config=config)) as runtime:
        client.return_value.chat.completions.create.side_effect = respond
        store = built_component(MemoryEngine).document_store
        for key, text in (("a", "喜欢吃苹果"), ("b", "喜欢吃脆苹果")):
            store.add(owner, [MemoryUnit(
                id=key, scope=owner, tier=MemoryTier.SEMANTIC, segments=[Segment(content=text)],
                system_metadata={"memory_class": "long_term_memory"},
            )])
        job_id = runtime.api.evolve(owner, EvolveMode.MEMORY_CONSOLIDATE, security=security)
        job = _wait_for_memory_consolidation(runtime.api, job_id, owner, security)
        assert job.status.value == "succeeded", job.detail
    assert requests == {("dedup", expected), ("profile", expected), ("summary", expected)}


def test_dreaming_reuses_persisted_clusters_and_moves_an_edited_member(
    tmp_path, monkeypatch, built_component,
):
    from jiuwen_memory.api import EvolveMode, assemble_runtime
    from jiuwen_memory.common.errors import LLMServiceError
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.control.types import MemoryPatch, UpdateMode
    from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex

    security = internal_context(build_dev_authenticator())
    owner = security.auth.actor
    config = document_config(tmp_path)
    key = json.dumps(
        ["clusters-v3", ["personal", owner.org, owner.space, owner.user]], ensure_ascii=False,
    )

    attempts = 0
    operations = set()

    def respond(_model, messages, **options):
        nonlocal attempts
        assert options["max_tokens"] == 2048, "各阶段的请求和重试均须遵守模型配置"
        payload = json.loads(messages[-1].content)
        if "new_memories" in payload:
            operations.add("profile")
            return "## 偏好\n" + "\n".join(payload["new_memories"])
        operations.add("dedup")
        attempts += 1
        if attempts == 1:
            raise LLMServiceError(empty_response=True, empty_content=True)
        decisions = json.dumps({
            "decisions": [{**pair, "action": "keep"} for pair in payload["pairs"]],
        })
        return f"```json\n{decisions}\n```"

    def embed(_index, _scope, texts, **_kwargs):
        return [[0.0, 1.0] if "跑步" in text else [1.0, 0.0] for text in texts]

    def add(store, identifier, text):
        store.add(owner, [MemoryUnit(
            id=identifier, scope=owner, tier=MemoryTier.SEMANTIC,
            segments=[Segment(content=text)], system_metadata={"memory_class": "user_profile"},
        )])

    def dream(api):
        identifier = api.evolve(owner, EvolveMode.MEMORY_CONSOLIDATE, security=security)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = api.job_status(identifier, scope=owner, security=security)
            if job.status.value not in {"pending", "running"}:
                assert job.status.value == "succeeded", job.detail
                return
            time.sleep(0.01)
        pytest.fail("Dreaming did not finish")

    monkeypatch.setattr(EchoLLM, "output_token_limit", 2048, raising=False)
    monkeypatch.setattr(EchoLLM, "chat", respond)
    monkeypatch.setattr(SqliteDocumentShadowIndex, "consolidation_vectors", embed)
    with closing(assemble_runtime(config=config)) as first:
        store = built_component(MemoryEngine).document_store
        add(store, "apple", "我喜欢吃苹果")
        add(store, "run", "我周末喜欢跑步")
        dream(first.api)
        original = {
            member.unit_id: member.cluster_id
            for member in store.consolidation_members(owner, [owner], key)
        }
        assert set(original) == {"apple", "run"}
        assert original["apple"] != original["run"]

    with closing(assemble_runtime(config=config)) as second:
        api = second.api
        store = built_component(MemoryEngine).document_store
        add(store, "fruit", "我尤其喜欢脆苹果")
        dream(api)
        assert attempts == 2
        api.update(
            "apple", owner, MemoryPatch(content="我每天早上跑步", mode=UpdateMode.OVERWRITE),
            security=security,
        )
        dream(api)
        members = store.consolidation_members(owner, [owner], key)
        assert {member.unit_id: member.cluster_id for member in members} == {
            "fruit": original["apple"], "run": original["run"], "apple": original["run"],
        }
        assert store.get(owner, ["apple"])[0].content == "我每天早上跑步"
        assert operations == {"dedup", "profile"}


def test_consolidation_defers_if_two_markdown_blocks_have_the_same_body(
    tmp_path, built_component,
):
    from copy import deepcopy

    from jiuwen_memory.api import assemble_runtime
    from jiuwen_memory.common.type_def import (
        MD_FILENAME_KEY,
        MD_TITLE_KEY,
        LifecycleState,
        MemoryTier,
        MemoryUnit,
        Segment,
    )
    from jiuwen_memory.control.engine import MemoryEngine

    owner = internal_context(build_dev_authenticator()).auth.actor
    with closing(assemble_runtime(config=document_config(tmp_path))):
        store = built_component(MemoryEngine).document_store
        for identifier, title, body in [
            ("a", "周一", "我喜欢吃苹果"),
            ("b", "周二", "我喜欢吃苹果"),
            ("c", "今天", "我改喜欢梨"),
        ]:
            store.add(owner, [MemoryUnit(
                id=identifier, scope=owner, tier=MemoryTier.SEMANTIC,
                segments=[Segment(content=body)],
                system_metadata={"memory_class": "user_profile", MD_TITLE_KEY: title},
            )])
        old, replacement = store.get(owner, ["a", "c"])
        kept, retired = deepcopy(replacement), deepcopy(old)
        kept.supersedes = old.id
        retired.lifecycle = LifecycleState.SUPERSEDED
        path = tmp_path / old.system_metadata[MD_FILENAME_KEY]
        before = path.read_bytes()
        assert before.decode().count("我喜欢吃苹果") == 2

        assert store.commit_consolidation((old, replacement), (kept, retired)) is None

        assert path.read_bytes() == before
        stored_old, stored_replacement = store.get(owner, ["a", "c"])
        assert stored_old.lifecycle is LifecycleState.ACTIVE
        assert not stored_replacement.supersedes


@pytest.mark.parametrize("surface", [Surface.HTTP, Surface.SDK])
def test_personal_dreaming_replays_owned_private_collective_records(
    tmp_path, built_component, surface,
):
    from datetime import UTC, datetime

    from jiuwen_memory.api import EvolveMode, assemble_runtime
    from jiuwen_memory.common.type_def import LifecycleState, MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.storage.markdown_impl._md_path import collective_landing_metadata

    owner = Scope(org="local", user="developer")
    bucket = replace(owner, agent="main_agent")
    other = replace(bucket, user="another-user")
    security = new_request_context(AuthContext(actor=owner, role=Role.USER), surface=surface)
    target = ["personal", owner.org, owner.space, owner.user]
    key = json.dumps(["clusters-v3", target])
    old_cursor = json.dumps([json.dumps(["clusters-v2", target]), target[1:], "owner-replay"])

    with closing(assemble_runtime(config=document_config(tmp_path))) as runtime:
        store = built_component(MemoryEngine).document_store

        def add(scope, identifier, kind, body, *, event_day=None, author=None):
            metadata = collective_landing_metadata(kind, "example")
            metadata["author_principal"] = author or f"user:{scope.user}"
            unit = MemoryUnit(
                id=identifier, scope=scope, tier=MemoryTier.SEMANTIC,
                system_metadata=metadata, segments=[Segment(content=body)],
            )
            if event_day:
                unit.temporal.t_event = datetime(2026, 12, event_day, tzinfo=UTC)
            store.add(scope, [unit])

        add(bucket, "team-a", "team", "团队统一使用中文答复")
        add(bucket, "team-b", "team", "团队统一使用中文答复")
        add(bucket, "project-a", "project", "项目必须复核输入", event_day=8)
        add(bucket, "project-b", "project", "项目必须复核输入", event_day=9)
        add(bucket, "wrong-author", "team", "团队统一使用中文答复", author="user:another-user")
        add(other, "other-owner", "team", "团队统一使用中文答复")
        cursor, _ = store.profile_input_window(owner, 0)
        store.advance_consolidation(owner, [bucket], old_cursor, cursor)

        job_id = runtime.api.evolve(owner, EvolveMode.MEMORY_CONSOLIDATE, security=security)
        deadline = time.monotonic() + 5
        while True:
            job = runtime.api.job_status(job_id, scope=owner, security=security)
            if job.status.value not in {"pending", "running"}:
                break
            assert time.monotonic() < deadline, job.detail
            time.sleep(0.01)

        assert job.status.value == "succeeded", job.detail
        assert set(job.detail["archived_ids"]) == {"team-b", "project-b"}
        members = store.consolidation_members(owner, [bucket, other], key)
        assert {member.unit_id for member in members} == {"team-a", "project-a"}
        [wrong] = store.get(bucket, ["wrong-author"])
        [unrelated] = store.get(other, ["other-owner"])
        assert wrong.lifecycle is unrelated.lifecycle is LifecycleState.ACTIVE


def _collective_contexts(owner, *, surface=Surface.INTERNAL):
    actor = replace(owner, agent="")
    admin = replace(actor, user=COLLECTIVE_MANAGER_ID)
    return (
        new_request_context(AuthContext(actor=actor, role=Role.USER), surface=surface),
        new_request_context(AuthContext(actor=admin, role=Role.ADMIN), surface=Surface.INTERNAL),
    )


def test_collective_documents_follow_team_and_expert_across_projects(tmp_path, monkeypatch):
    from jiuwen_memory.api import assemble_runtime
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM

    rules = {"Release checklist for the team": "team", "Expert review method": "agent"}

    def extract(_self, messages, **_kwargs):
        [source] = json.loads(messages[-1].content)["source_segments"]
        destination = rules.get(source["text"])
        assert destination is not None, "Unexpected collective memory source"
        return json.dumps([{
            "content": source["text"], "kind": "experience", "source_id": source["id"],
            "evidence": source["text"], "destination": destination,
        }])

    monkeypatch.setattr(EchoLLM, "chat", extract)
    owner = Scope(org="local", user="alice", agent="expert")
    caller, admin = _collective_contexts(owner)
    with closing(assemble_runtime(config=document_config(tmp_path))) as runtime:
        api = runtime.api
        for kind, key in (("project", "p1"), ("project", "p2"), ("team", "t1"), ("team", "t2")):
            api.init_collective_dimension(
                Dimension(owner.org, "", kind, key), [Member(owner)], security=admin,
            )
        first = bind_collective_context(caller, {"project": "p1", "team": "t1"})
        for text, target in rules.items():
            team, directory = ("t1", "teams/t1") if target == "team" else ("t2", "agents/expert")
            second = bind_collective_context(caller, {"project": "p2", "team": team})
            source = {"id": target, "role": "assistant", "text": text}
            [item] = api.add("", owner, security=first, system_metadata={"sources": [source]})
            assert item.system_metadata["project"] == "p1"
            assert item.system_metadata["team"] == "t1"
            repeated = {**source, "id": f"{target}-again"}
            assert not api.add("", owner, security=second, system_metadata={"sources": [repeated]})
            context = Context(scope=owner, extensions={"collective_target": target})
            [found] = api.read_md_file(context, "MEMORY.md", security=second)
            assert found.id == item.id
            path = tmp_path / "memory/team_memory" / directory / "MEMORY.md"
            assert path.read_text(encoding="utf-8").count(text) == 1


def test_portal_dreaming_publishes_project_and_team_summaries(
    tmp_path, monkeypatch, built_component,
):
    from jiuwen_memory.api import assemble_runtime
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.common.type_def import MemoryUnit, Segment
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.storage.markdown_impl._md_path import collective_landing_metadata
    from jiuwen_memory_entry.portal.requests import invoke_browser_api

    owner = Scope(org="local", user="alice")
    caller, admin = _collective_contexts(owner, surface=Surface.HTTP)
    main, lead = (replace(owner, agent=name) for name in ("main_agent", "designer:leader"))
    documents = {
        ("project", "pa"): (main, "交付前核查清单"),
        ("project", "pb"): (lead, "优先考虑可维护性"),
        ("team", "ta"): (main, "例会使用中文"),
        ("team", "tb"): (lead, "交接时写明风险"),
    }

    def model(_self, messages, **options):
        payload = json.loads(messages[-1].content)
        if "memories" in payload:
            assert options["max_tokens"] == 8192, "项目和团队摘要使用端点声明的输出上限"
            return _summary_reply(payload)
        return '{"decisions": []}' if "pairs" in payload else "用户画像"

    monkeypatch.setattr(EchoLLM, "max_output_tokens", 8192)
    monkeypatch.setattr(EchoLLM, "chat", model)
    with closing(assemble_runtime(config=document_config(tmp_path))) as runtime:
        api = runtime.api
        store = built_component(MemoryEngine).document_store
        store.add(owner, [MemoryUnit(
            id="preference", scope=owner, segments=[Segment(content="偏好简短回复")],
            system_metadata={"memory_class": "user_profile"},
        )])
        for (kind, key), (author, text) in documents.items():
            api.init_collective_dimension(
                Dimension(owner.org, "", kind, key), [Member(main), Member(lead)], security=admin,
            )
            store.add(author, [MemoryUnit(
                id=key, scope=author, segments=[Segment(content=text)],
                system_metadata=collective_landing_metadata(kind, key),
            )])
        former = Dimension(owner.org, "", "team", "former")
        api.init_collective_dimension(former, [Member(main)], security=admin)
        store.add(main, [MemoryUnit(
            id="former", scope=main, segments=[Segment(content="已退出团队的约定")],
            system_metadata=collective_landing_metadata("team", "former"),
        )])
        api.remove_collective_members(former, [main], security=admin)
        result = invoke_browser_api(api, "evolve", {}, security=caller)
        job = _wait_for_memory_consolidation(api, result["job_id"], owner, caller)
        assert job.status.value == "succeeded", job.detail
        assert (tmp_path / job.detail["profile_path"]).is_file()
        assert not (tmp_path / "memory/memory_summary.md").exists()
        assert not (tmp_path / "memory/team_memory/teams/former/memory_summary.md").exists()
        for (kind, key), (reader, text) in documents.items():
            path = f"memory/team_memory/{kind}s/{key}/memory_summary.md"
            assert job.detail.get("summary_paths", []).count(path) == 1, job.detail
            assert (tmp_path / path).with_name("MEMORY.md").is_file()
            body = (tmp_path / path).read_text(encoding="utf-8")
            assert body.strip() == f"# 长期记忆摘要\n\n{text}"
            trusted = new_request_context(caller.auth, surface=Surface.INTERNAL)
            summary = api.read_md_file(
                Context(scope=reader, extensions={"collective_target": kind}),
                "memory_summary.md", whole_document=True,
                security=bind_collective_context(trusted, {kind: key}),
            )
            assert text in summary["body"]


def test_team_dreaming_keeps_editable_facts_and_departed_contributions(tmp_path, monkeypatch):
    from jiuwen_memory.api import EvolveMode, assemble_runtime
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM

    def model(_self, messages, **_kwargs):
        payload = json.loads(messages[-1].content)
        if "source_segments" in payload:
            [source] = payload["source_segments"]
            return json.dumps([{
                "content": source["text"], "kind": "experience", "source_id": source["id"],
                "evidence": source["text"], "destination": "team",
            }])
        if "pairs" in payload:
            return '{"decisions": []}'
        return _summary_reply(payload)

    monkeypatch.setattr(EchoLLM, "chat", model)
    actor = Scope(org="local", user="alice")
    caller, admin = _collective_contexts(actor)
    team = Dimension(actor.org, "", "team", "reviewers")
    current, former = (replace(actor, agent=name) for name in ("expert:qa", "expert:dev"))
    first = bind_collective_context(caller, {"project": "p1", "team": team.id})
    second = bind_collective_context(caller, {"project": "p2", "team": team.id})
    context = Context(scope=current, extensions={"collective_target": "team"})

    def add(owner, security, text):
        source = {"id": f"{owner.agent}-{text}", "role": "assistant", "text": text}
        [item] = api.add("", owner, security=security, system_metadata={"sources": [source]})
        assert item.content == text

    def dream():
        job_id = api.evolve(current, EvolveMode.MEMORY_CONSOLIDATE, security=first)
        return _wait_for_memory_consolidation(api, job_id, current, first).detail

    def summary(reader=context, security=first):
        return api.read_md_file(
            reader, "memory_summary.md", whole_document=True, security=security,
        )["body"]

    with closing(assemble_runtime(config=document_config(tmp_path))) as runtime:
        api = runtime.api
        api.init_collective_dimension(team, [Member(current), Member(former)], security=admin)
        for key, owner in (("p1", current), ("p2", former)):
            api.init_collective_dimension(
                Dimension(actor.org, "", "project", key), [Member(owner)], security=admin,
            )
        facts = ("team verify builds", "team log changes")
        for text in facts:
            add(current, first, text)
            add(former, second, text)
        history = "team document the rollback plan"
        add(former, second, history)
        with pytest.raises(ValidationError):
            api.edit_md_file(context, "MEMORY.md", facts[0], "ambiguous", security=first)
        assert len(dream()["archived_ids"]) == 2
        path = tmp_path / "memory/team_memory/teams/reviewers/MEMORY.md"
        assert all(path.read_text(encoding="utf8").count(text) == 1 for text in facts)
        items = api.read_md_file(context, "MEMORY.md", security=first)
        assert sorted(item.content for item in items) == sorted([*facts, history])
        assert all(item.lifecycle.value == "active" for item in items)
        removed = next(item.id for item in items if item.content == facts[1])
        deleted = api.delete_md_file(context, "MEMORY.md", item_id=removed, security=first)
        assert deleted == [removed]
        revised = "team verify release builds"
        api.edit_md_file(context, "MEMORY.md", facts[0], revised, security=first)
        dream()
        assert history in summary()
        assert api.remove_collective_members(team, [former], security=admin) == 1
        assert history in summary()
        with pytest.raises(PermissionDeniedError):
            summary(Context(scope=former, extensions=context.extensions), second)
        latest = "team check dependencies"
        add(current, first, latest)
        assert "memory/team_memory/teams/reviewers/memory_summary.md" in dream()["summary_paths"]
        result = summary()
        assert all(text in result for text in (history, revised, latest))
        assert all(text not in result for text in facts)


@pytest.mark.parametrize("document_mode", [True, False])
def test_memory_consolidation_uses_only_bound_collective_memory(
    tmp_path, document_mode, monkeypatch, built_component,
):
    from jiuwen_memory.api import EvolveMode, assemble_runtime
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.common.type_def import LifecycleState, MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.storage.markdown_impl._md_path import (
        collective_document_path,
        collective_landing_metadata,
    )

    owner = Scope(org="local", user="alice", agent="main_agent")
    caller, admin = _collective_contexts(owner)
    binding = {"project": "fruit-shop", "team": "stock-takers"}
    authorized = bind_collective_context(caller, binding)
    reviews = []

    def model(_self, messages, **_kwargs):
        if "未来仍值得查阅" in messages[0].content:
            candidates = json.loads(messages[-1].content)
            reviews.append(candidates)
            candidates["memories"] = [
                body for body in candidates["memories"] if "今天下午" not in body
            ]
            return _summary_reply(candidates)
        if "核对一组" in messages[0].content:
            return '{"decisions": []}'
        return "长期偏好已经核对。"

    monkeypatch.setattr(EchoLLM, "chat", model)

    config = document_config(tmp_path)
    if not document_mode:
        config["globals"]["write_document"] = False
        config["constructor"]["default"] = {"target": "hybrid"}
    with closing(assemble_runtime(config=config)) as runtime:
        api = runtime.api
        store = built_component(MemoryEngine).document_store
        for kind, key in binding.items():
            api.init_collective_dimension(
                Dimension(owner.org, "", kind, key), [Member(owner)], security=admin,
            )
        store.add(owner, [MemoryUnit(
            id=f"unrelated-{index}", scope=owner, tier=MemoryTier.SEMANTIC,
            segments=[Segment(content=f"另一个团队的记录 {index}")],
            system_metadata=collective_landing_metadata("team", "another-team"),
        ) for index in range(33)])
        for kind, key in [*binding.items(), ("team", "another-team")]:
            for index in range(2):
                metadata = collective_landing_metadata(kind, key)
                if document_mode:
                    source = "team" if kind == "project" else "project"
                    metadata[source] = f"source-{index}"
                store.add(owner, [MemoryUnit(
                    id=f"{key}-{index}", scope=owner, tier=MemoryTier.SEMANTIC,
                    segments=[Segment(content=f"进货时按 {key} 的规程检查苹果")],
                    system_metadata=metadata,
                )])
        store.add(owner, [MemoryUnit(
            id="transient", scope=owner, tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="今天下午去拿货")],
            system_metadata=collective_landing_metadata("project", binding["project"]),
        )])

        team_rules = ["可共享的团队操作规程", "只在团队可见的交接规程"]
        agent_lesson = "专家专属的库存检查方法"
        if document_mode:
            for index, text in enumerate(team_rules):
                metadata = collective_landing_metadata(
                    "team", binding["team"], shareable=index == 0,
                )
                metadata["project"] = binding["project"] if index == 0 else "another-project"
                store.add(owner, [MemoryUnit(
                    id=f"rule-{index}", scope=owner, tier=MemoryTier.SEMANTIC,
                    segments=[Segment(content=text)], system_metadata=metadata,
                )])
            expert = replace(owner, agent="expert")
            metadata = collective_landing_metadata("agent", expert.agent)
            metadata.update(binding)
            store.add(expert, [MemoryUnit(
                id="lesson", scope=expert, tier=MemoryTier.SEMANTIC,
                segments=[Segment(content=agent_lesson)], system_metadata=metadata,
            )])

        job_id = api.evolve(owner, EvolveMode.MEMORY_CONSOLIDATE, security=authorized)
        job = _wait_for_memory_consolidation(api, job_id, owner, authorized)

        assert job.status.value == "succeeded", job.detail
        assert set(job.detail["archived_ids"]) == {"fruit-shop-1", "stock-takers-1"}
        assert "profile_path" not in job.detail
        if document_mode:
            paths = job.detail["summary_paths"]
            direct_paths = {
                PurePosixPath(collective_document_path(kind, key)).with_name(
                    "memory_summary.md",
                ).as_posix()
                for kind, key in binding.items()
            }
            assert set(paths) == direct_paths
            for path in direct_paths:
                body = (tmp_path / path).read_text(encoding="utf-8")
                key = PurePosixPath(path).parent.name
                assert (tmp_path / path).with_name("MEMORY.md").exists()
                assert body.startswith("# 长期记忆摘要\n\n") and key in body
                assert "今天下午" not in body and "another-team" not in body
                assert all(other not in body for other in binding.values() if other != key)
                assert agent_lesson not in body
                for rule in team_rules:
                    assert (rule in body) == (key == binding["team"])
            project_context = Context(
                scope=owner, extensions={"collective_target": "project"},
            )
            snapshot = api.read_md_file(
                project_context, "memory_summary.md", whole_document=True, security=authorized,
            )
            assert binding["project"] in snapshot["body"]
            assert all(rule not in snapshot["body"] for rule in team_rules)
            assert "<!--" not in snapshot["body"]
            team_context = Context(scope=owner, extensions={"collective_target": "team"})
            for target in ("team", "group", "agent"):
                context = Context(scope=owner, extensions={"collective_target": target})
                with pytest.raises(ValidationError, match="Invalid collective document"):
                    api.read_md_file(context, "2026-11-24.md", security=authorized)
            team_snapshot = api.read_md_file(
                team_context, "memory_summary.md", whole_document=True, security=authorized,
            )
            assert all(rule in team_snapshot["body"] for rule in team_rules)
            assert agent_lesson not in team_snapshot["body"]
            with pytest.raises(PermissionDeniedError):
                api.read_md_file(
                    project_context, "memory_summary.md", whole_document=True, security=caller,
                )
            assert len(reviews) == 2
        else:
            assert "summary_paths" not in job.detail
            assert not reviews
        unaffected = store.get(
            owner, ["fruit-shop-0", "stock-takers-0", "another-team-0", "another-team-1"],
        )
        assert all(unit.lifecycle is LifecycleState.ACTIVE for unit in unaffected)
        with pytest.raises(PermissionDeniedError, match="active membership"):
            api.evolve(
                owner, EvolveMode.MEMORY_CONSOLIDATE,
                security=bind_collective_context(caller, {"team": "another-team"}),
            )


def test_dreaming_partitions_daily_memory_and_summarizes_owned_documents(
    tmp_path, monkeypatch, built_component,
):
    from datetime import date

    from jiuwen_memory.api import EvolveMode, assemble_runtime
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.common.type_def import LifecycleState, MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.storage.markdown_impl import local_markdown_store

    security = internal_context(build_dev_authenticator())
    owner = security.auth.actor
    agent = replace(owner, agent="agent-x")

    def respond(_model, messages, **_options):
        payload = json.loads(messages[-1].content)
        if "new_memories" in payload:
            return "## 画像\n保留用户确认的信息。"
        if "未来仍值得查阅" in messages[0].content:
            return _summary_reply(payload)
        return '{"decisions": []}'

    monkeypatch.setattr(EchoLLM, "chat", respond)
    today = date(2026, 12, 8)
    monkeypatch.setattr(local_markdown_store, "datetime", SimpleNamespace(
        date=SimpleNamespace(today=lambda: today),
    ))
    with closing(assemble_runtime(config=document_config(tmp_path))) as runtime:
        api = runtime.api
        store = built_component(MemoryEngine).document_store
        first = "检查一号门的门禁配置"

        def add(identifier, project, content=first):
            unit = MemoryUnit(
                id=identifier, scope=agent, tier=MemoryTier.WORKING,
                segments=[Segment(content=content)],
                system_metadata={
                    "memory_class": "daily_memory", "project": project,
                    "shareable": True,
                },
            )
            store.add(agent, [unit])
            return unit.system_metadata["md_filename"]

        original = add("today-a", "project-a")
        assert original == "memory/project-a/daily_memory/2026-12-08.md"
        assert add("today-b", "project-a") == original
        other_project = add("other-project", "project-b")
        add("other-evidence", "project-b", "检查远端仓库的备份配置")
        today = date(2026, 12, 9)
        other_day = add("other-day", "project-a")
        lessons = {"project-a": "核对 Agent 的配置入口", "project-b": "复核导出文件的内容"}
        for project, text in lessons.items():
            store.add(agent, [MemoryUnit(
                id=f"agent-note-{project}", scope=agent, tier=MemoryTier.WORKING,
                segments=[Segment(content=text)],
                system_metadata={
                    "memory_class": "agent_memory", "collective_destination": "agent",
                    "project": project, "team": f"team-{project}", "shareable": True,
                },
            )])

        job_id = api.evolve(owner, EvolveMode.MEMORY_CONSOLIDATE, security=security)
        job = _wait_for_memory_consolidation(api, job_id, owner, security)

        assert job.status.value == "succeeded", job.detail
        assert job.detail["archived_ids"] == ["today-b"]
        assert (tmp_path / original).read_text(encoding="utf-8").count(first) == 1
        assert (tmp_path / other_project).read_text(encoding="utf-8").count(first) == 1
        assert (tmp_path / other_day).read_text(encoding="utf-8").count(first) == 1
        archived = store.get(agent, ["today-b"])[0]
        assert archived.lifecycle is LifecycleState.ARCHIVED
        assert not (tmp_path / "memory/memory_summary.md").exists()
        project_b = (tmp_path / "memory/project-b/memory_summary.md").read_text(encoding="utf-8")
        assert first in project_b and "检查远端仓库的备份配置" in project_b
        project_summary = tmp_path / "memory/project-a/memory_summary.md"
        project_body = project_summary.read_text(encoding="utf-8")
        assert first in project_body and "检查远端仓库的备份配置" not in project_body
        assert all(text not in project_body for text in lessons.values())
        documents = list((tmp_path / "memory/team_memory/agents").glob("*/MEMORY.md"))
        assert len(documents) == 1
        summary = documents[0].with_name("memory_summary.md").read_text(encoding="utf-8")
        assert all(text in summary for text in lessons.values())
        context = Context(scope=agent, extensions={"collective_target": "agent"})
        with pytest.raises(PermissionDeniedError):
            api.read_md_file(context, "memory_summary.md", whole_document=True, security=security)
        for project in lessons:
            trusted = bind_collective_context(security, {"team": f"team-{project}"})
            snapshot = api.read_md_file(
                context, "memory_summary.md", whole_document=True, security=trusted,
            )
            assert snapshot["body"].strip() == summary.strip()
        other = Context(scope=replace(agent, agent="agent-y"), extensions=context.extensions)
        assert not api.read_md_file(
            other, "memory_summary.md", whole_document=True, security=trusted,
        )["body"]
        from jiuwen_memory.storage.types import IndexRemoveMode

        store.delete(agent, ["today-b"], mode=IndexRemoveMode.HARD)
        assert (tmp_path / original).read_text(encoding="utf-8").count(first) == 1


def _wait_for_memory_consolidation(api, job_id, owner, security):
    deadline = time.monotonic() + 5
    while True:
        job = api.job_status(job_id, scope=owner, security=security)
        if job.status.value not in {"pending", "running"}:
            return job
        assert time.monotonic() < deadline, job.detail
        time.sleep(0.01)


@pytest.mark.parametrize("same_body", [False, True])
def test_consolidation_same_id_in_different_sessions(
    tmp_path, monkeypatch, built_component, same_body,
):
    from jiuwen_memory.api import EvolveMode, assemble_runtime
    from jiuwen_memory.common.embedder.embedder_impl.hashing_embedder import HashingEmbedder
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.common.type_def import LifecycleState, MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.control.engine import MemoryEngine

    security = internal_context(build_dev_authenticator())
    owner = security.auth.actor
    sessions = [replace(owner, session=label) for label in ("chat-a", "chat-b")]
    bodies = ["喜欢吃苹果", "喜欢吃苹果" if same_body else "喜欢吃苹果，也喜欢梨"]
    config = document_config(tmp_path)
    config["globals"]["write_document"] = False
    config["constructor"]["default"] = {"target": "hybrid"}
    config["kv_store"]["default"] = {"target": "memory"}
    monkeypatch.setattr(
        HashingEmbedder, "embed", lambda model, texts: [[1.0] * model.dimension() for _ in texts],
    )
    reviewed = []

    def respond(_model, messages, **_kwargs):
        payload = json.loads(messages[-1].content)
        if "pairs" in payload:
            reviewed.append({entry["text"] for entry in payload["memories"].values()})
            return json.dumps({
                "decisions": [{**pair, "action": "keep"} for pair in payload["pairs"]],
            })
        if "new_memories" in payload:
            return "## 偏好\n- 喜欢水果"
        return _summary_reply(payload)

    monkeypatch.setattr(EchoLLM, "chat", respond)
    with closing(assemble_runtime(config=config)) as runtime:
        store = built_component(MemoryEngine).document_store

        def add(bucket, text):
            store.add(bucket, [MemoryUnit(
                id="shared-id", scope=bucket, tier=MemoryTier.SEMANTIC,
                segments=[Segment(content=text)],
                system_metadata={"memory_class": "long_term_memory"},
            )])

        def dream():
            job_id = runtime.api.evolve(owner, EvolveMode.MEMORY_CONSOLIDATE, security=security)
            job = _wait_for_memory_consolidation(runtime.api, job_id, owner, security)
            assert job.status.value == "succeeded", job.detail
            return job.detail

        # The first scope is a persisted cluster member when the second scope is added.
        add(sessions[0], bodies[0])
        dream()
        add(sessions[1], bodies[1])
        detail = dream()
        first, second = (store.get(bucket, ["shared-id"])[0] for bucket in sessions)
        assert first.lifecycle is LifecycleState.ACTIVE
        if same_body:
            assert not reviewed
            assert second.lifecycle is LifecycleState.ARCHIVED
            change = detail["consolidation_changes"][0]
            assert change["kept"]["scope"]["session"] == "chat-a"
            assert change["retired"]["scope"]["session"] == "chat-b"
            assert change["kept"]["unit_id"] == change["retired"]["unit_id"] == "shared-id"
        else:
            assert reviewed == [set(bodies)]
            assert [first.content, second.content] == bodies
            assert second.lifecycle is LifecycleState.ACTIVE


@pytest.mark.parametrize("stage", ["after_pair", "after_summary", "in_profile"])
def test_consolidation_cancellation_keeps_already_committed_results(
    tmp_path, monkeypatch, built_component, stage,
):
    from jiuwen_memory.api import EvolveMode, assemble_runtime
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.common.type_def import LifecycleState, MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.control.jobs_impl.evolve_job import EvolveJob

    security = internal_context(build_dev_authenticator())
    owner = security.auth.actor
    cancel = Event()
    published_root = Event()
    published_project = Event()
    check_cancelled = EvolveJob.check_cancelled

    def check(job):
        if job.mode == EvolveMode.MEMORY_CONSOLIDATE.value and cancel.is_set():
            job.request_cancel()
        check_cancelled(job)

    def respond(_model, messages, **_kwargs):
        payload = json.loads(messages[-1].content)
        if stage == "after_summary" and payload.get("audience") != "personal":
            assert cancel.wait(5)
        if "new_memories" in payload:
            if stage == "in_profile":
                assert published_root.wait(5) and published_project.wait(5)
                cancel.set()
            return "## 偏好\n- 喜欢吃苹果"
        return _summary_reply(payload)

    monkeypatch.setattr(EvolveJob, "check_cancelled", check)
    monkeypatch.setattr(EchoLLM, "chat", respond)
    with closing(assemble_runtime(config=document_config(tmp_path))) as runtime:
        store = built_component(MemoryEngine).document_store
        commit = store.commit_consolidation
        publish = store.publish_profile

        def commit_pair(*args, **kwargs):
            committed = commit(*args, **kwargs)
            if committed and stage == "after_pair":
                cancel.set()
            return committed

        def publish_summary(*args, **kwargs):
            published = publish(*args, **kwargs)
            if published and kwargs.get("document"):
                if kwargs["document"] == "memory/MEMORY.md":
                    published_root.set()
                else:
                    published_project.set()
                if stage == "after_summary":
                    cancel.set()
            return published

        monkeypatch.setattr(store, "commit_consolidation", commit_pair)
        monkeypatch.setattr(store, "publish_profile", publish_summary)
        store.add(owner, [MemoryUnit(
            id=identifier, scope=owner, tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="喜欢吃苹果")],
            system_metadata={"memory_class": "long_term_memory", "project": "orchard"},
        ) for identifier in ("a", "b")])
        store.add(owner, [MemoryUnit(
            id="root-fact", scope=owner, tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="喜欢用表格")],
            system_metadata={"memory_class": "long_term_memory"},
        )])
        job_id = runtime.api.evolve(owner, EvolveMode.MEMORY_CONSOLIDATE, security=security)
        job = _wait_for_memory_consolidation(runtime.api, job_id, owner, security)
        assert job.status.value == "cancelled", job.detail
        assert job.detail["updated_ids"] == "a"
        assert job.detail["archived_ids"] == ["b"]
        assert job.detail["consolidation_changes"][0]["retired"]["unit_id"] == "b"
        assert job.detail["partial_write"] == "true"
        assert job.detail["retry_requires_reconciliation"] == "true"
        assert store.get(owner, ["b"])[0].lifecycle is LifecycleState.ARCHIVED
        assert "profile_path" not in job.detail
        expected = {
            "after_pair": [],
            "after_summary": ["memory/memory_summary.md"],
            "in_profile": ["memory/memory_summary.md", "memory/orchard/memory_summary.md"],
        }
        expected_paths = expected.get(stage)
        assert expected_paths is not None
        assert sorted(job.detail.get("summary_paths", [])) == expected_paths
        assert all((tmp_path / path).exists() for path in expected_paths)


@pytest.mark.parametrize("stage", ["summary", "profile"])
def test_document_retry_does_not_replay_committed_consolidation(
    tmp_path, monkeypatch, built_component, stage,
):
    from jiuwen_memory.api import EvolveMode, assemble_runtime
    from jiuwen_memory.common.errors import LLMTimeoutError
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.control.engine import MemoryEngine

    security = internal_context(build_dev_authenticator())
    owner = security.auth.actor
    failing = True
    started = Barrier(2, timeout=5)
    calls = []

    def respond(_model, messages, **_kwargs):
        payload = json.loads(messages[-1].content)
        profile = "new_memories" in payload
        kind = "profile" if profile else "summary"
        calls.append(kind)
        if failing:
            started.wait()
            if stage == kind:
                raise LLMTimeoutError("model gateway timed out")
        if profile:
            return "## 个人偏好与协作方式\n\n喜欢用表格。"
        if "memories" in payload:
            return " ".join(payload["memories"])
        return json.dumps(list(payload))

    monkeypatch.setattr(EchoLLM, "chat", respond)
    with closing(assemble_runtime(config=document_config(tmp_path))) as runtime:
        store = built_component(MemoryEngine).document_store
        units = []
        for identifier, body, memory_class in (
            ("fact", "喜欢吃苹果", "long_term_memory"),
            ("profile-input", "喜欢用表格", "user_profile"),
        ):
            units.append(MemoryUnit(
                id=identifier, scope=owner, tier=MemoryTier.SEMANTIC,
                segments=[Segment(content=body)], system_metadata={"memory_class": memory_class},
            ))
        store.add(owner, units)
        page = store.consolidation_page
        windows = []
        advance = store.advance_consolidation
        advances = []

        def record_window(*args, **kwargs):
            through, units = page(*args, **kwargs)
            windows.append((through, [unit.id for unit in units]))
            return through, units

        def record_advance(scope, buckets, key, through, *, access):
            advance(scope, buckets, key, through, access=access)
            advances.append(through)

        monkeypatch.setattr(store, "consolidation_page", record_window)
        monkeypatch.setattr(store, "advance_consolidation", record_advance)

        def dream():
            job_id = runtime.api.evolve(owner, EvolveMode.MEMORY_CONSOLIDATE, security=security)
            return _wait_for_memory_consolidation(runtime.api, job_id, owner, security)

        failed = dream()
        assert failed.status.value == "failed", failed.detail
        assert failed.detail["error_type"] == "LLMTimeoutError"
        assert failed.detail["profile_updated"] is (stage == "summary")
        assert "fact" in windows[0][1]
        assert advances == [windows[0][0]]

        calls.clear()
        failing = False
        retried = dream()
        assert retried.status.value == "succeeded", retried.detail
        assert windows[1][1] == []
        assert calls == [stage]
        assert advances == [windows[0][0], windows[1][0]]


def test_dreaming_assembly_replaces_only_consolidation_and_long_term_summary(
    tmp_path, monkeypatch, built_component,
):
    from jiuwen_memory.api import EvolveMode, assemble_runtime
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.construction.dreaming import (
        LongTermSummaryOperator,
        LongTermSummaryProducer,
        MemoryConsolidationOperator,
        MemoryConsolidationProducer,
    )
    from jiuwen_memory.control.engine import MemoryEngine

    security = internal_context(build_dev_authenticator())
    owner = security.auth.actor

    calls = []
    documents = Barrier(2, timeout=5)

    class Consolidation(MemoryConsolidationOperator):
        def consolidate_units(
            self, scope, buckets, document, matches, authorize_read, authorize_write,
            check_cancelled, access, groups, *, collective=None, result, replay_personal=False,
        ):
            calls.append(("consolidation", scope))
            return result

    class Summary(LongTermSummaryOperator):
        def summarize_documents(self, scope, *args, **kwargs):
            documents.wait()
            calls.append(("summary", scope))
            return []

        def read(self, scope, source, authorize_read, access):
            return {"body": "", "revision": ""}

    def merge(_model, messages, *, max_tokens):
        assert max_tokens == 16384
        assert json.loads(messages[-1].content)["new_memories"]
        documents.wait()
        calls.append(("profile", owner))
        return "## 偏好\n- 喜欢用表格"

    monkeypatch.setattr(EchoLLM, "max_output_tokens", 32768)
    monkeypatch.setattr(EchoLLM, "chat", merge)
    config = document_config(tmp_path)
    config["memory_consolidation"] = {"replacement": "test_cluster"}
    config["globals"]["memory_consolidation"] = {
        "enabled": False,
        "memory_consolidation": "replacement",
        "long_term_summary": {"target": "test_summary"},
    }
    with (
        MemoryConsolidationProducer.registration_scope(),
        LongTermSummaryProducer.registration_scope(),
    ):
        MemoryConsolidationProducer.register("test_cluster")(lambda _: Consolidation())
        LongTermSummaryProducer.register("test_summary")(lambda _: Summary())
        with closing(assemble_runtime(config=config)) as runtime:
            built_component(MemoryEngine).document_store.add(owner, [MemoryUnit(
                id="preference", scope=owner, tier=MemoryTier.SEMANTIC,
                segments=[Segment(content="喜欢用表格")],
                system_metadata={"memory_class": "user_profile"},
            )])
            job_id = runtime.api.evolve(owner, EvolveMode.MEMORY_CONSOLIDATE, security=security)
            job = _wait_for_memory_consolidation(runtime.api, job_id, owner, security)
            assert job.status.value == "succeeded", job.detail
            assert job.detail["profile_path"]
            assert calls[0] == ("consolidation", owner)
            assert sorted(calls[1:]) == [("profile", owner), ("summary", owner)]


def test_sdk_preserves_embedding_when_video_overlay_is_damaged(tmp_path, monkeypatch):
    from jiuwen_memory.common.embedder.embedder_impl.openai_embedder import OpenAIEmbedder
    from jiuwen_memory_entry.portal.video_impl.document_embedding import sdk_media_location

    security = internal_context(build_dev_authenticator())
    config = document_config(tmp_path)
    calls = []

    def embed(self, texts, **kwargs):
        calls.append(len(texts))
        return [[0.5] * 64 for _ in texts]

    monkeypatch.setattr(OpenAIEmbedder, "embed", embed)

    def open_provider():
        return AgentMemoryMemoryProvider(config_dict=config, security_provider=lambda: security)

    async def run():
        provider = open_provider()
        await provider.initialize()
        try:
            models = provider.runtime.api.video_resources.models
            models.save({"version": models.read(security)["version"], "models": {"embedding": {
                "model": "vectors", "provider": "openai", "dimension": 64, "base_url": "https://example.invalid/v1",
                "no_auth": True, "local_path": "", "api_key": "",
            }}}, security)
        finally:
            await provider.shutdown()
        directory, _ = sdk_media_location(tmp_path / "shadow.db", "default", security.auth.actor)
        for damage in (False, True):
            if damage:
                (directory / "video-models.db").write_bytes(b"damaged")
            provider = open_provider()
            await provider.initialize()
            try:
                calls.clear()
                units = await provider.runtime.api.add_async(
                    "text with saved vectors", security.auth.actor, security=security,
                )
                assert units and calls
            finally:
                await provider.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("legacy", [False, True])
def test_sdk_instances_cannot_mix_embedding_spaces(tmp_path, monkeypatch, legacy):
    import sqlite3

    from jiuwen_memory.common.embedder.embedder_impl.openai_embedder import OpenAIEmbedder

    sqlite_vec = pytest.importorskip("sqlite_vec")
    security = internal_context(build_dev_authenticator())
    remote = document_config(tmp_path)
    remote["embedder"]["default"] = {"target": "openai", "params": {
        "embedder_dim": 64, "embedder_base_url": "https://example.invalid/v1",
        "embedder_model": "vectors",
    }}
    monkeypatch.setattr(OpenAIEmbedder, "embed", lambda self, texts: [[0.5] * 64 for _ in texts])

    async def write(config, instance, content):
        provider = AgentMemoryMemoryProvider(
            config_dict=config, security_provider=lambda: security,
            portal={"instance_id": instance},
        )
        await provider.initialize()
        try:
            return await provider.runtime.api.add_async(
                content, security.auth.actor, security=security,
            )
        finally:
            await provider.shutdown()

    async def run():
        assert await write(remote, "first", "remote vectors")
        with closing(sqlite3.connect(tmp_path / "shadow.db")) as db:
            db.enable_load_extension(True)
            sqlite_vec.load(db)
            if legacy:
                db.execute("DROP TABLE memory_vec_space")
            incompatible = document_config(tmp_path)
            index_params = incompatible["shadow_index"]["default"]["params"]
            index_params["confirm_legacy_embedding_space"] = True
            with pytest.raises(ValidationError, match="embedding space"):
                await write(incompatible, "second", "incompatible hashing vectors")
            assert db.execute("SELECT count(*) FROM memory_vec").fetchone() == (1,)
            assert await write(remote, "third", "compatible remote vectors")
            assert db.execute("SELECT count(*) FROM memory_vec").fetchone() == (2,)

    asyncio.run(run())


def test_hashing_space_resolves_tokenizer_settings(tmp_path):
    from jiuwen_memory_entry.portal.video_impl.document_embedding import sdk_embedding_space

    config = document_config(tmp_path)

    def space():
        return sdk_embedding_space(config)["shadow_index"]["default"]["params"]["embedding_space"]

    whitespace = space()
    config["tokenizer"]["default"] = "jieba"
    search = space()
    assert search != whitespace
    config["globals"]["tokenizer_jieba_hmm"] = False
    assert space() != search
    config["embedder"]["default"]["params"]["tokenizer"] = {
        "target": "jieba", "params": {"tokenizer_jieba_hmm": True},
    }
    assert space() == search
    config["globals"]["tokenizer_jieba_mode"] = "exact"
    assert space() != search


def test_hashing_instances_cannot_mix_tokenizers(tmp_path):
    pytest.importorskip("sqlite_vec")
    pytest.importorskip("jieba")
    security = internal_context(build_dev_authenticator())

    async def write(tokenizer, name):
        config = document_config(tmp_path)
        config["tokenizer"]["default"] = tokenizer
        provider = AgentMemoryMemoryProvider(
            config_dict=config, security_provider=lambda: security, portal={"instance_id": name},
        )
        await provider.initialize()
        try:
            return await provider.runtime.api.add_async(
                "南京市长江大桥 " + name, security.auth.actor, security=security,
            )
        finally:
            await provider.shutdown()

    async def run():
        assert await write("whitespace", "first")
        with pytest.raises(ValidationError, match="embedding space"):
            await write("jieba", "second")
        assert await write("whitespace", "third")

    asyncio.run(run())


@pytest.mark.parametrize("old_marker", [False, True])
def test_sdk_confirm_legacy_index_without_portal_pin(tmp_path, old_marker):
    import sqlite3

    from jiuwen_memory.common.embedder.embedder_impl.hashing_embedder import HashingEmbedder
    from jiuwen_memory.common.factory.factory import Factory
    from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import (
        WhitespaceTokenizer,
    )
    from jiuwen_memory.common.type_def import MemoryUnit, Segment
    from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex
    from jiuwen_memory.storage.types import VectorQuery

    pytest.importorskip("sqlite_vec")
    security = internal_context(build_dev_authenticator())
    owner = security.auth.actor
    tokenizer = WhitespaceTokenizer()
    encoder = HashingEmbedder(tokenizer, dim=64)
    index = tmp_path / "shadow.db"
    query = VectorQuery(vector=encoder.embed(["historical memory"])[0], top_k=5)
    unit = MemoryUnit(id="original", scope=owner, segments=[Segment(content="historical memory")])
    with closing(SqliteDocumentShadowIndex(
        str(index), embedder=encoder, tokenizer=tokenizer,
    )) as old:
        old.insert_units(owner, [unit])
        assert [hit.id for hit in old.search_vector(owner, query)] == [unit.id]
    if old_marker:
        with closing(sqlite3.connect(index)) as db, db:
            db.execute("CREATE TABLE memory_vec_space(id INTEGER PRIMARY KEY, space TEXT NOT NULL)")
            db.execute("INSERT INTO memory_vec_space VALUES (1, ?)", (
                "unverified legacy embedding space",
            ))
    assert not list(tmp_path.glob(".portal-media-*/embedding-space.db"))

    async def visit(confirm, *, writable, dimension=64):
        config = document_config(tmp_path)
        config["globals"]["embedder_dim"] = dimension
        if confirm:
            config["shadow_index"]["default"]["params"]["confirm_legacy_embedding_space"] = True
        provider = AgentMemoryMemoryProvider(
            config_dict=config, security_provider=lambda: security, portal={"enabled": False},
        )
        stores = []
        with Factory.observe_builds(stores.append):
            await provider.initialize()
        try:
            shadow = next(store for store in stores if isinstance(store, SqliteDocumentShadowIndex))
            if writable:
                assert unit.id in [hit.id for hit in shadow.search_vector(owner, query)]
                assert await provider.runtime.api.add_async(
                    "added after upgrade", owner, security=security,
                )
                shadow.update_units(owner, [replace(unit, segments=[Segment(content="updated")])])
            else:
                if dimension == 64:
                    assert shadow.search_vector(owner, query) == []
                with pytest.raises(ValidationError, match="embedding space"):
                    shadow.update_units(owner, [
                        replace(unit, segments=[Segment(content="blocked")]),
                    ])
        finally:
            await provider.shutdown()

    asyncio.run(visit(False, writable=False))
    asyncio.run(visit(True, writable=False, dimension=32))
    asyncio.run(visit(True, writable=True))
    asyncio.run(visit(False, writable=True))


def _summary_reply(payload):
    return " ".join(payload["memories"]).strip() or "NO_MEMORY"


@requires_shared_portal
def test_sdk_video_cards_reload_and_degrade(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("sdk")
    from jiuwen_memory.common.normalizer.normalizer_impl.video_model_runtime import (
        VideoModelUpdates,
    )

    auth = build_dev_authenticator()

    def settings(browser, body=None, instance="default"):
        request = Request(
            urljoin(browser.origin, "/v1/portal-videos/settings"),
            None if body is None else json.dumps(body).encode(),
            headers={
                "Origin": browser.origin, "X-Memory-Portal-Browser": "1",
                "Content-Type": "application/json", "X-Memory-Portal-Instance": instance,
                **browser.headers,
            },
        )
        try:
            with browser.opener.open(request, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as response:
            return response.code, json.load(response)

    async def visit(stage):
        provider = AgentMemoryMemoryProvider(
            config_dict=document_config(tmp_path),
            security_provider=lambda: internal_context(auth),
        )
        owner = internal_context(auth).auth.actor
        tools = {"agent_memory_video_submit", "agent_memory_video_status"}

        def video_tools():
            return tools & {schema["name"] for schema in provider.get_tool_schemas()}

        async def invoke(name, args):
            assert name in video_tools()
            return json.loads(await provider.handle_tool_call(name, args))

        assert video_tools() == (tools if stage == "reload" else set())
        await provider.initialize(
            scope_id=owner.org, user_id=owner.user, agent_id="main_agent", session_id="chat",
        )
        try:
            browser = await asyncio.to_thread(Browser, provider.portal_url)
            target = {"instance_id": "default"} if browser.shared else {}
            code, config = await asyncio.to_thread(browser.call, "read_config", target)
            assert code == 200 and config["available"], config
            code, state = await asyncio.to_thread(settings, browser)
            assert code == 200, state
            assert set(state["models"]) == {"vision", "asr", "embedding"}
            assert state["models"]["embedding"]["provider"] == "hashing"
            if browser.shared:
                assert (await asyncio.to_thread(settings, browser, None, "other"))[0] != 200
            if stage == "initial":
                for asset in ("/portal/video-select.js", "/portal/assets/provider-qwen.svg"):
                    url = urljoin(browser.origin, asset)
                    with await asyncio.to_thread(browser.opener.open, url, timeout=5) as response:
                        assert response.status == 200 and response.read()
                assert not provider.runtime.api.supports_video_ingest()
                assert not video_tools()
                uri = (tmp_path / "chat.mp4").as_uri()
                denied = await provider.handle_tool_call(
                    "agent_memory_video_submit", {"uri": uri},
                )
                assert json.loads(denied) == {
                    "success": False, "error": "Video memory tools are disabled",
                }
                scope = Scope(org=owner.org, user=owner.user, agent="main_agent", session="chat")
                with pytest.raises(ValidationError, match="ASR is disabled"):
                    provider.runtime.api.prepare_video_ingest(
                        uri, scope, security=internal_context(auth), project="",
                    )
                for name in ("vision", "asr"):
                    item = {
                        "base_url": "https://example.invalid/v1", "model": name,
                        "api_key": "private-model-key", "no_auth": False, "enabled": True,
                    }
                    code, state = await asyncio.to_thread(settings, browser, {
                        "version": state["version"], "models": {name: item},
                    })
                    assert code == 200 and "private-model-key" not in json.dumps(state), state
                    assert provider.runtime.api.supports_video_ingest() == (name == "asr")
                    assert video_tools() == (tools if name == "asr" else set())
                from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
                from jiuwen_memory.common.llm.llm_impl.openai_llm import OpenAILLM
                from jiuwen_memory.common.security.protection.local_media import scope_directory
                from tests.integration.jiuwen_memory_entry.local.test_swarm_video import (
                    _offline_models,
                    _video_sample,
                )
                _offline_models(monkeypatch, [])
                monkeypatch.setattr(EchoLLM, "chat", OpenAILLM.chat)
                directory, = tmp_path.glob(".portal-media-*/imports")
                video = scope_directory(directory, owner, scope) / "chat.mp4"
                video.parent.mkdir(parents=True, mode=0o700)
                video.write_bytes(_video_sample(tmp_path))
                job = await invoke("agent_memory_video_submit", {"uri": video.as_uri()})
                assert job.get("job_id"), job
                async with asyncio.timeout(30):
                    while True:
                        status = await invoke(
                            "agent_memory_video_status", {"job_id": job["job_id"]},
                        )
                        if status.get("status") not in ("running", "pending"):
                            break
                        await asyncio.sleep(0.05)
                assert status["status"] == "succeeded", status
                code, state = await asyncio.to_thread(settings, browser, {
                    "version": state["version"], "models": {"asr": {"enabled": False}},
                })
                assert code == 200 and not provider.runtime.api.supports_video_ingest(), state
                blocked = await provider.handle_tool_call(
                    "agent_memory_video_submit", {"uri": video.as_uri()},
                )
                assert json.loads(blocked) == {
                    "success": False, "error": "Video memory tools are disabled",
                }
                current = provider.runtime.api.job_status(
                    job["job_id"], scope=scope, security=internal_context(auth),
                )
                assert current.status.value == "succeeded"
                previous = await provider.handle_tool_call(
                    "agent_memory_video_status", {"job_id": job["job_id"]},
                )
                assert json.loads(previous) == status
                assert video_tools() == {"agent_memory_video_status"}
                assert "agent_memory_video_submit" not in provider.system_prompt_block()
                assert "agent_memory_video_status" in provider.system_prompt_block()
                unknown = await provider.handle_tool_call(
                    "agent_memory_video_status", {"job_id": "ing_unknown"},
                )
                assert json.loads(unknown)["success"] is False
                code, state = await asyncio.to_thread(settings, browser, {
                    "version": state["version"], "models": {"asr": {"enabled": True}},
                })
                assert code == 200 and video_tools() == tools, state
                code, _ = await asyncio.to_thread(settings, browser, {
                    "version": state["version"],
                    "models": {"asr": {**item, "provider": "unsupported"}},
                })
                assert code == 400
                assert provider.runtime.api.supports_video_ingest()
                assert video_tools() == tools
                assert (await asyncio.to_thread(settings, browser))[1] == state
            else:
                assert state["models"]["asr"]["model"] == "asr"
                assert provider.runtime.api.supports_video_ingest() == (stage == "reload")
                assert video_tools() == (tools if stage == "reload" else set())
            if stage == "broken":
                code, added = await asyncio.to_thread(
                    browser.call, "add", {"content": "text after video failure", "scope": {}}
                )
                assert code == 200, added
            code, page = await asyncio.to_thread(browser.call, "list", personal_list())
            assert code == 200, page
            if stage == "broken":
                assert any(
                    memory_content(item) == "text after video failure" for item in page["items"]
                )
        finally:
            await provider.shutdown()

    asyncio.run(visit("initial"))
    asyncio.run(visit("reload"))

    def unavailable(*args, **kwargs):
        raise RuntimeError("test failure")

    monkeypatch.setattr(VideoModelUpdates, "prepare", unavailable)
    asyncio.run(visit("broken"))
