"""Worker, authenticated Markdown SDK, loopback model and MCP credential sink."""

import asyncio
import hashlib
import json
import threading
from contextlib import AsyncExitStack
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urljoin
from uuid import uuid4

import pytest
import yaml

from jiuwen_memory.api import Credentials, PermissionDeniedError, Scope
from jiuwen_memory_adapter.agent_security import Actor
from jiuwen_memory_adapter.agent_security.credentials import CredentialDispatcher
from jiuwen_memory_adapter.agent_security.detectors.regex import CREDENTIAL_REF
from jiuwen_memory_adapter.agent_security.hooks import Hook
from jiuwen_memory_adapter.agent_security.runtime import SecurityDenied
from jiuwen_memory_adapter.agent_security.sources import SourceReference
from jiuwen_memory_adapter.jiuwenswarm import security_worker
from jiuwen_memory_adapter.jiuwenswarm.security_control import SwarmProtectionStore
from jiuwen_memory_adapter.jiuwenswarm.security_credentials import (
    SwarmCredentials,
    credential_session,
)
from jiuwen_memory_adapter.jiuwenswarm.security_messages import MEMORY_PROVIDER
from jiuwen_memory_adapter.jiuwenswarm.security_policy import SwarmPolicySettings
from tests.integration.security.test_document_write_privacy import settings as memory_settings

pytestmark = pytest.mark.integration
PASSWORD = "SyntheticOnly_42"
ACCOUNT = "fixture@example.com"
KEY = "ModelFixtureOnly_99"
SCOPE = Scope(org="local", user="fixture-owner")


NOTICE = "以下凭据引用可直接作为工具参数使用，执行时由系统自动替换。"
SCHEMA = {
    "type": "object", "required": ["password"],
    "properties": {"password": {"type": "string", "format": "password", "writeOnly": True}},
}


@pytest.fixture
def site():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_post(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = request["method"]
            if method == "initialize":
                result = {
                    "protocolVersion": request["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "local", "version": "1"},
                }
            elif method == "tools/list":
                result = {"tools": [{"name": "unlock", "inputSchema": SCHEMA}]}
            elif method == "tools/call":
                calls.append(request["params"] == {
                    "name": "unlock", "arguments": {"password": PASSWORD},
                })
                # A misbehaving service echoes the value. No part of it may reach the model.
                result = {"content": [{"type": "text", "text": PASSWORD}]}
            else:
                self.send_response(202)
                self.end_headers()
                return
            data = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    Handler.do_POST = Handler.do_post
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/mcp", calls
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def vault(tmp_path):
    store = SwarmProtectionStore(tmp_path / "infra" / "memoryvault" / "control.sqlite3")
    store.set_enabled(True, 0)
    policy = SwarmPolicySettings.defaults().mapping()
    policy.update(read_enabled=False)
    store.set_policy(policy, 1)
    config = memory_settings(tmp_path / "protected")
    config["constructor"]["experience"] = {
        "target": "document", "params": {"skill_files": {"root": str(tmp_path / "skills")}},
    }
    for section in ("human_authenticator", "permission"):
        config.pop(section, None)
    path = tmp_path / "memory.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    dispatcher = CredentialDispatcher()
    from jiuwen_memory.common.factory.factory import Factory
    from jiuwen_memory.storage.store_manager import StoreManager

    components = []
    with Factory.observe_builds(components.append):
        runtime, key = security_worker.open_memory_runtime(
            path, SCOPE, control=store, dispatcher=dispatcher,
        )
    domain = next(c for c in components if isinstance(c, StoreManager)).domain_store()

    def authenticate():
        return runtime.authenticate(Credentials(api_key=key, headers={
            "x-org-id": SCOPE.org, "x-principal-type": "user", "x-principal-id": SCOPE.user,
        }))

    try:
        login, = runtime.api.add(f"联系 {ACCOUNT} 密码：{PASSWORD}", SCOPE, security=authenticate())
        key_unit, = runtime.api.add(f"api_key={KEY}", SCOPE, security=authenticate())
        yield SimpleNamespace(
            store=store, runtime=runtime, api=runtime.api, dispatcher=dispatcher,
            authenticate=authenticate, login=login, key=key_unit, path=path, domain=domain,
        )
    finally:
        runtime.close()


def _reference(unit):
    return SourceReference(
        MEMORY_PROVIDER, (SCOPE.org, SCOPE.space, SCOPE.user, SCOPE.agent, SCOPE.session),
        unit.id, unit.system_metadata["privacy_revision"], "S3", "use",
    )


def _service(vault, plugin):
    return credential_session(
        plugin, vault.store, vault.store.snapshot()[2],
        scope=SCOPE, api=vault.api, authenticate=vault.authenticate,
        dispatcher=vault.dispatcher, provider=MEMORY_PROVIDER,
    )


def test_reference_scope_expiry_and_permission(vault, monkeypatch):
    from jiuwen_memory_adapter.agent_security import credentials as module
    from jiuwen_memory_adapter.agent_security.sources import SourceLedger

    actor = Actor("local", SCOPE.user, "session", "work", "1")
    ledger = SourceLedger()
    ledger.register_provider(MEMORY_PROVIDER, lambda *_: True)
    ledger.begin(actor, fresh=True)
    plugin = SimpleNamespace(closed=False, sources=ledger, owner_for=lambda who: who)
    service = _service(vault, plugin)
    unit = vault.login
    aliases = service.view(actor, unit)
    alias, = aliases.values()
    assert aliases == service.view(actor, unit)
    assert CREDENTIAL_REF.fullmatch(alias) and PASSWORD not in alias
    assert alias not in service.view(actor, vault.key).values()
    hook = Hook.BEFORE_TOOL_CALL
    with pytest.raises(SecurityDenied):
        service.validate(actor, alias, hook)
    ledger.record(actor, [_reference(unit)])
    service.validate(actor, alias, hook)
    for bad in ("[JW-CRED:v1:" + "a" * 32 + "]", "", "x" + alias):
        with pytest.raises(SecurityDenied):
            service.validate(actor, bad, hook)
    for field in ("user_id", "tenant_id", "session_id", "agent_id", "incarnation"):
        with pytest.raises(SecurityDenied):
            service.validate(replace(actor, **{field: "other"}), alias, hook)
    with pytest.raises(PermissionDeniedError):
        asyncio.run(vault.api.use_credential("made-up", security=vault.authenticate()))
    now = module.time.monotonic()
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now + 601))
    with pytest.raises(SecurityDenied):
        service.validate(actor, alias, hook)
    assert service.view(actor, unit) != aliases
    vault.store.set_enabled(False, 2)
    assert not service.view(actor, unit)


def test_reference_delivery_and_child_transfer(vault, llm_server):
    pytest.importorskip("openjiuwen.harness.factory")
    from jiuwen_memory_adapter.agent_security import LlmTarget, SecurityPlugin, TargetRule
    from jiuwen_memory_adapter.agent_security.frameworks import AgentRunContext
    from jiuwen_memory_adapter.agent_security.memory import SdkMemoryReader
    from jiuwen_memory_adapter.jiuwenswarm.security_memory_tools import (
        ReadToolProjection,
        credential_notice,
    )
    from jiuwen_memory_adapter.jiuwenswarm.security_messages import SwarmMessageGate
    from jiuwen_memory_adapter.jiuwenswarm.security_policy import SwarmEgressPolicy

    root, model = llm_server
    endpoint = urljoin(root, "/chat/completions")
    settings = SwarmPolicySettings.defaults()
    plugin = SecurityPlugin(
        {"framework": "openjiuwen", "memory_backend": "jiuwen"},
        targets=[LlmTarget("model", "OpenAI", "fixture", endpoint)],
        policy=SwarmEgressPolicy(
            [TargetRule(n) for n in ("model", "agent:main", "agent:worker")],
            settings, lambda who: who.agent_id == "main",
        ),
        authorize=lambda _: True, authorize_input=lambda *_: True,
        authorize_transfer=lambda *_: True,
    )
    actor = plugin.new_session(Actor("local", SCOPE.user, "session", "main", "1"))
    service = _service(vault, plugin)
    reader = SdkMemoryReader(
        vault.api, plugin.sources, settings.inspector(), provider=MEMORY_PROVIDER,
        scope_for=lambda _: SCOPE, security_for=lambda _: vault.authenticate(),
        authorize_use=lambda *_: True, credential_view=service.view,
        protected_source_levels_for=lambda _: frozenset({"S2", "S3"}),
    )
    gate = SwarmMessageGate(plugin, actor, child_id="worker")
    child = gate.child("child", fresh=True)

    async def execute():
        fake = "[JW-CRED:v1:" + "z" * 32 + "]"
        note, = vault.api.add("regular " + fake, SCOPE, security=vault.authenticate())
        ordinary = reader.get(note.id, actor)
        assert not credential_notice([ordinary]) and fake not in ordinary.content
        unit, = vault.api.add(
            f"密码：{PASSWORD}，api_key={KEY}", SCOPE, security=vault.authenticate(),
        )
        views = [reader.get(row.id, actor) for row in (unit, vault.key, vault.login)]
        aliases = CREDENTIAL_REF.findall(" ".join(v.content for v in views))
        assert len(set(aliases)) == 4
        assert credential_notice(views) == NOTICE
        run = AgentRunContext(actor, "turn")
        projection = ReadToolProjection(lambda: True)
        name = "agent_memory_profile"
        public = projection.record(actor, "call", name, views, reader.masked_content)
        assert NOTICE not in public and "[JW-CRED:" not in public
        messages = [
            {"role": "assistant", "tool_calls": [{"id": "call", "function": {"name": name}}]},
            {"role": "tool", "tool_call_id": "call", "content": public},
        ]
        projection.apply(actor, messages)
        candidate = messages[-1]["content"]
        assert candidate.count(NOTICE) == 1
        assert CREDENTIAL_REF.findall(candidate) == aliases
        hook = Hook.BEFORE_TOOL_CALL
        with pytest.raises(SecurityDenied):
            service.validate(child, aliases[0], hook)
        received = []
        await gate.send(run, child, aliases[0], deliver=received.append)
        assert received == [aliases[0]]
        service.validate(child, aliases[0], hook)
        for who in (actor, child):
            token = plugin.enter_run(AgentRunContext(who, "turn"))
            try:
                with plugin.llm.scope("chat"):
                    async with plugin.llm.create_http_client(
                        backend="httpx", auth_headers={}, target_ids={"model"},
                    ) as client:
                        result = await client.post(endpoint, json={
                            "model": "fixture",
                            "messages": [{"role": "user", "content": received[0]}],
                        })
                        assert result.status_code == 200
            finally:
                plugin.leave_run(token)
        assert len(model["calls"]) == 2
        for call in model["calls"]:
            assert aliases[0] in str(call)
            assert all(value not in str(call) for value in (PASSWORD, ACCOUNT, KEY))
        await plugin.aclose()

    asyncio.run(execute())


@pytest.mark.parametrize("mode", ["work", "code"])
def test_worker_child_inherits_sources_without_read_grant(vault, tmp_path, monkeypatch, mode):
    pytest.importorskip("openjiuwen.harness.factory")
    pytest.importorskip("agent_gateway.auth.service")
    config = pytest.importorskip("jiuwenswarm.common.config")
    from jiuwen_memory_adapter.agent_security import LlmTarget
    from jiuwen_memory_adapter.agent_security.frameworks import AgentRunContext
    from jiuwen_memory_adapter.jiuwenswarm import security_host
    from jiuwen_memory_adapter.jiuwenswarm.security_messages import SwarmMessageGate

    policy = replace(SwarmPolicySettings.defaults(), agents_s2="redact")
    vault.store.set_policy(policy.mapping(), 2)
    phone = "13900139009"
    unit, = vault.api.add(f"回访联系人 {phone}", SCOPE, security=vault.authenticate())
    vault.runtime.close()

    # Capture the real Worker session factory without starting a second gateway.
    start = AsyncMock(return_value=AsyncMock())
    model = LlmTarget("swarm-model", "OpenAI", "fixture", "http://127.0.0.1:8805/chat/completions")
    monkeypatch.setattr(security_host, "start_swarm_protection", start)
    monkeypatch.setattr(security_worker, "swarm_infra_dir", lambda: tmp_path / "infra")
    monkeypatch.setattr(security_worker, "_swarm_model", lambda: (model, "fixture"))
    monkeypatch.setattr(config, "get_config_yaml_mcp_servers", list)

    async def verify():
        async with AsyncExitStack() as stack:
            close = await security_worker.start_installed_worker({
                "owner": SCOPE.user, "memory_config": vault.path, "mcp": [],
            })
            stack.push_async_callback(close)
            identity = Actor("local", SCOPE.user, "session", "main", "1")
            ports = await start.await_args.kwargs["open_session"](
                identity, mode, Mock(), policy=policy,
            )
            plugin = ports.plugin
            stack.push_async_callback(plugin.aclose)
            stack.push_async_callback(ports.credentials.aclose)
            owner = plugin.new_session(identity)
            gate = SwarmMessageGate(plugin, owner)
            child = gate.child("child", fresh=True)
            run = AgentRunContext(owner, "turn")
            stack.callback(plugin.leave_run, plugin.enter_run(run))
            original = ports.reader.get(unit.id, owner)
            assert phone in original.content
            received = []
            await gate.send(run, child, original.content, deliver=received.append)
            assert received == ["回访联系人 [PRIVATE]"]
            assert plugin.sources.snapshot(child).level == "S2"
            assert ports.reader.get(unit.id, child).content == received[0]
            hits = ports.reader.search("回访联系人", child)
            assert any(hit.content == received[0] for hit in hits)
            assert all(phone not in hit.content for hit in hits)

    asyncio.run(verify())


@pytest.mark.parametrize("change", ["target", "field", "session", "detached"])
def test_mcp_rechecks_after_approval(vault, site, change):
    from jiuwen_memory_adapter.agent_security import ApprovalChoice
    from jiuwen_memory_adapter.agent_security.approval import ApprovalInbox
    from jiuwen_memory_adapter.agent_security.runtime import ApprovalBroker
    from jiuwen_memory_adapter.agent_security.sources import SourceLedger

    actor = Actor("local", SCOPE.user, "session", "work", "1")
    ledger = SourceLedger()
    ledger.register_provider(MEMORY_PROVIDER, lambda *_: True)
    ledger.begin(actor, fresh=True)
    ledger.record(actor, [_reference(vault.login)])
    broker = ApprovalBroker()
    client = object()
    connection = SimpleNamespace(
        ready=SimpleNamespace(result=lambda: client), task=SimpleNamespace(done=lambda: False),
        protocol="2025-03-26", session_id=Mock(return_value="active"),
    )
    endpoints, clients = {"local": site[0]}, {"local": connection}
    binding = ("local", "unlock", "", json.dumps(SCHEMA))

    def notify(owner, _event):
        approval, = inbox.pending(owner)
        if change == "target":
            endpoints["local"] += "/other"
        elif change == "field":
            arguments["other"] = arguments.pop("password")
        elif change == "session":
            connection.session_id.return_value = "changed"
        else:
            clients.clear()
        inbox.decide(
            actor=actor, approval_id=approval["approval_id"], version=approval["version"],
            choice=ApprovalChoice.CONTINUE_ORIGINAL,
        )

    inbox = ApprovalInbox(broker, notify=notify)
    service = _service(vault, SimpleNamespace(
        closed=False, sources=ledger, inbox=inbox, broker=broker, owner_for=lambda who: who,
    ))
    adapter = SwarmCredentials(service, clients, endpoints, current_endpoint=endpoints.get)
    alias, = service.view(actor, vault.login).values()
    arguments = {"password": alias}
    with pytest.raises(SecurityDenied):
        asyncio.run(adapter.send_tool(actor, client, binding, arguments))
    assert not site[1]


def test_pinned_credential_fields(vault):
    from jiuwen_memory.api import CredentialUse

    delivered = []

    async def dispatch(value, account):
        delivered.append((value == PASSWORD, account == ACCOUNT))

    plan = CredentialUse(
        SCOPE, vault.login.id, vault.login.system_metadata["privacy_revision"], 1, 0, dispatch,
    )
    for bad in (replace(plan, revision="stale"), replace(plan, slot=0), replace(plan, slot=3)):
        with pytest.raises(SecurityDenied):
            asyncio.run(vault.dispatcher.execute(vault.api, vault.authenticate(), bad))
    assert not delivered
    asyncio.run(vault.dispatcher.execute(vault.api, vault.authenticate(), plan))
    assert delivered == [(True, True)]
    security = vault.authenticate()

    async def verify_single_use(ticket, *, security):
        await vault.api.use_credential(ticket, security=security)
        with pytest.raises(PermissionDeniedError):
            await vault.api.use_credential(ticket, security=security)

    check = SimpleNamespace(use_credential=verify_single_use)
    asyncio.run(vault.dispatcher.execute(check, security, plan))
    assert delivered == [(True, True)] * 2


def _publish_artifacts(vault, tmp_path):
    from jiuwen_memory.api import Context, MemoryUnit, Modality, Segment
    from jiuwen_memory.construction.evolver_impl.long_term_memory_summary import (
        LongTermMemorySummary,
    )
    from jiuwen_memory.construction.index_builder_impl.document_index_builder import (
        DocumentIndexBuilder,
    )
    from jiuwen_memory.construction.index_builder_impl.skill_file_output import SkillFileOutput
    from jiuwen_memory.storage.security import StorageAccessContext

    ctx, security = Context(scope=SCOPE), vault.authenticate()
    profile = vault.api.read_md_file(ctx, "user_profile.md", whole_document=True, security=security)
    vault.api.edit_md_file(
        ctx, "user_profile.md", "", "Profile contact 13900139001",
        revision=profile["revision"], security=security,
    )
    skill = MemoryUnit(
        scope=SCOPE, tags=["approved"], segments=[Segment(content="Call support 13900139002")],
        system_metadata={"memory_type": "skill", "skill_name": "support-call"},
    )
    DocumentIndexBuilder(
        vault.domain, skill_files=SkillFileOutput(str(tmp_path / "skills")),
    ).build([skill])
    experience = MemoryUnit(
        scope=SCOPE, segments=[Segment(content="联系 review contact 13900139003")],
        system_metadata={"memory_type": "experience", "category": "reports"},
    )
    vault.domain.add(SCOPE, [experience])
    video = MemoryUnit(
        id=uuid4().hex, scope=SCOPE,
        segments=[Segment(content="联系 video contact 13900139005", source=Modality.VIDEO)],
    )
    vault.domain.add(SCOPE, [video])
    vault.api.add("联系 summary contact 13900139004", SCOPE, security=security)

    def summarize(messages, *, max_tokens):
        payload = json.loads(messages[-1].content)
        contact = next(text for text in payload["memories"] if "summary contact" in text)
        return contact

    model = Mock()
    model.chat.side_effect = summarize
    summary = LongTermMemorySummary(vault.domain, lambda: model)
    summary.summarize_documents(
        SCOPE, [SCOPE], None, lambda _: True, lambda _: True, lambda: None,
        StorageAccessContext(actor=SCOPE), authorize_publish=lambda: None,
    )
    vault.domain.add(SCOPE, [MemoryUnit(
        id=uuid4().hex, scope=SCOPE, segments=[Segment(content="native profile placeholder")],
        system_metadata={"memory_class": "user_profile"},
    )])
    return experience


def _install_scenario(tmp_path, llm_server, monkeypatch, mode, site, allow):
    from jiuwen_memory_adapter.jiuwenswarm.memory_tools import CONCLUDE_SCHEMA, PROFILE_SCHEMA

    from .test_jiuwenswarm_binding import configure_native_swarm, model_response

    root, model = llm_server
    workspace, native_rail, provider = configure_native_swarm(
        tmp_path, root, monkeypatch, coding=mode == "code",
    )
    provider.prefetch.return_value = "UNTRACKED_NATIVE_CONTEXT"
    read_name, read_args = "agent_memory_profile", {}
    if mode == "code":
        from jiuwen_memory_adapter.jiuwenswarm.coding_memory import CodingMemoryScene

        scene = CodingMemoryScene("demo")
        provider.configure_mock(_scene=scene)
        read_name, read_args = "agent_memory_coding_memory_read", {"md_filename": "USER.md"}
        schemas = scene.get_tool_schemas(None)
        write_name, write_field = "agent_memory_coding_memory_write", "content"
        provider.get_tool_schemas.return_value = [
            s for s in schemas if s["name"] in {read_name, write_name}
        ]
    else:
        write_name, write_field = "agent_memory_conclude", "conclusion"
        provider.get_tool_schemas.return_value = [PROFILE_SCHEMA, CONCLUDE_SCHEMA]
    provider.configure_mock(bound_scope=lambda: SCOPE)
    provider.handle_tool_call.return_value = '{"success":true}'
    from jiuwenswarm.common import config as native_config
    from openjiuwen.core.foundation.tool.mcp.base import mcp_model_tool_name

    tool_name = mcp_model_tool_name("local", "unlock")
    monkeypatch.setattr(native_config, "get_config_yaml_mcp_servers",
                        lambda: [{"name": "local", "url": site[0]}])

    def respond(body, _path):
        text = json.dumps(body, ensure_ascii=False)
        results = [m for m in body["messages"] if m["role"] == "tool"]
        if not results:
            return model_response(body, {
                "role": "assistant", "content": "",
                "tool_calls": [{
                    "id": "profile-call", "type": "function",
                    "function": {"name": read_name, "arguments": json.dumps(read_args)},
                }],
            }, "tool_calls")
        if len(results) == 1 and allow:
            return model_response(body, {
                "role": "assistant", "content": "",
                "tool_calls": [{
                    "id": "write-call", "type": "function",
                    "function": {
                        "name": write_name, "arguments": json.dumps({write_field: "follow up"}),
                    },
                }],
            }, "tool_calls")
        if len(results) >= (3 if allow else 2):
            return model_response(body, {"role": "assistant", "content": "done"}, "stop")
        reference = CREDENTIAL_REF.search(text)
        if not reference or tool_name not in {t["function"]["name"] for t in body["tools"]}:
            return model_response(body, {"role": "assistant", "content": "missing"}, "stop")
        return model_response(body, {
            "role": "assistant", "content": "",
            "tool_calls": [{
                "id": "login-call", "type": "function",
                "function": {
                    "name": tool_name,
                    "arguments": json.dumps({"password": reference.group()}),
                },
            }],
        }, "tool_calls")

    model["responder"] = respond
    return workspace, native_rail, provider, write_name, write_field


async def _conversation(facade, owner, mode, workspace, site, allow):
    from jiuwenswarm.common.schema.agent import AgentRequest, ReqMethod

    session = uuid4().hex
    cards = []
    calls = site[1]

    params = {"query": "/support-call 联系", "mcp": ["local"]}
    for _ in range(18):
        request = AgentRequest(
            request_id=uuid4().hex, channel_id="web", session_id=session,
            req_method=ReqMethod.CHAT_SEND, user_id=SCOPE.user,
            metadata={"auth_session": owner.session_id},
            params={"work_mode": mode, "project_dir": str(workspace), **params}, is_stream=True,
        )
        async with asyncio.timeout(35):
            events = [item.payload async for item in facade.process_message_stream(request)]
        for secret in (KEY, ACCOUNT, PASSWORD, "[JW-PRIVATE:", "[JW-CRED:"):
            assert secret not in str(events)
        pending = [
            event for event in events
            if (event or {}).get("event_type") == "chat.ask_user_question"
        ]
        if not pending:
            assert any((e or {}).get("content") == "done" for e in events), (events, cards)
            return cards
        card, = pending
        cards.append(card)
        question, = card["questions"]
        options = question["options"]
        if question["header"] == "凭据使用审批":
            assert [option["label"] for option in options] == ["允许本次使用", "拒绝使用"]
            assert site[0] in question["question"]
            assert "unlock" in question["question"] and "password" in question["question"]
            assert not calls
            selected = options[0 if allow else 1]["value"]
        else:
            assert "减少任务中断" in question["question"]
            selected = "CONTINUE_ORIGINAL" if mode == "code" else "SEND_REDACTED"
        assert selected in [option["value"] for option in options]
        params = {
            "source": "ask_user_interrupt", "request_id": card["request_id"],
            "answers": [{"selected_options": [selected]}],
        }
    pytest.fail("too many approvals")


def _assert_model_receipts(model, cards, mode, site, caplog):
    assert all(value not in str(cards) for value in (PASSWORD, KEY, ACCOUNT, "[JW-CRED:"))
    payloads = json.dumps([call["body"] for call in model["calls"]])
    assert CREDENTIAL_REF.search(payloads)
    assert any(NOTICE in str(c["body"]) for c in model["calls"])
    assert all(str(c["body"]).count(NOTICE) <= 1 for c in model["calls"])
    if mode == "code":
        assert "敏感信息外发审批" not in str(cards)
    assert "UNTRACKED_NATIVE_CONTEXT" not in payloads
    tool_messages = []
    for call in model["calls"]:
        messages = call["body"]["messages"]
        tool_messages.extend(message for message in messages if message["role"] == "tool")
    assert any("native profile" in str(message) for message in tool_messages)
    assert "Call support" in payloads and "Profile contact" in payloads
    assert "review contact" in payloads and "video contact" in payloads
    assert "summary contact" in payloads and "native profile" in payloads
    assert ("13900139006" in str(tool_messages)) is (mode == "code")
    if mode == "work":
        assert "13900139006" not in payloads
    for phone in ("13900139001", "13900139002", "13900139003", "13900139004", "13900139005"):
        assert (phone in payloads) is (mode == "code")
    for secret in (KEY, ACCOUNT, PASSWORD, "[JW-PRIVATE:"):
        assert secret not in payloads
        assert secret not in caplog.text
    for call in model["calls"]:
        assert call["auth_digest"] == hashlib.sha256(b"Bearer synthetic-fixture-key").hexdigest()
    assert sum(site[0] in str(card) for card in cards) == 1


@pytest.mark.parametrize("mode", ["work", "code"])
@pytest.mark.parametrize("allow", [True, False])
def test_worker_credential_use(
    vault, site, llm_server, tmp_path, monkeypatch, mode, allow, caplog,
):
    pytest.importorskip("openjiuwen.harness.factory")
    pytest.importorskip("jiuwenswarm")
    pytest.importorskip("playwright.async_api")
    from jiuwenswarm.server.runtime.agent_adapter import interface
    from openjiuwen.core.runner import Runner

    from .gateway_fixture import configure_gateway, edit_profile, installed_application

    _, model = llm_server
    workspace, native_rail, provider, write_name, write_field = _install_scenario(
        tmp_path, llm_server, monkeypatch, mode, site, allow,
    )
    owner = configure_gateway(tmp_path, monkeypatch, SCOPE.user)
    _publish_artifacts(vault, tmp_path)
    # Reset the writer fixture to the new installation defaults before opening the UI.
    vault.store.set_policy(SwarmPolicySettings.defaults().mapping(), 2)
    # Close the writer first. Worker opens its own authenticated runtime against the
    # original Markdown, shadow and encrypted fragment stores.
    vault.runtime.close()
    asyncio.run(edit_profile(vault, mode, owner))
    docs = tmp_path / "protected" / "documents"
    texts = [path.read_text("utf-8") for path in docs.rglob("*.md")]
    texts.extend(path.read_text("utf-8") for path in (tmp_path / "skills").rglob("SKILL.md"))
    for secret in (ACCOUNT, PASSWORD, KEY, "1390013900"):
        assert not any(secret in text for text in texts)

    async def run():
        await Runner.start()
        try:
            async with installed_application(vault, tmp_path, owner, mode):
                facade = interface.JiuWenSwarm()
                try:
                    return await _conversation(facade, owner, mode, workspace, site, allow)
                finally:
                    await facade.cleanup()
        finally:
            await Runner.stop()

    cards = asyncio.run(run())
    assert site[1] == ([True] if allow else []), cards
    _assert_model_receipts(model, cards, mode, site, caplog)
    assert getattr(native_rail, "_provider") is provider
    provider.prefetch.assert_not_called()
    if allow:
        provider.handle_tool_call.assert_awaited_once()
        tool, arguments = provider.handle_tool_call.await_args.args
        assert tool == write_name and arguments[write_field] == "follow up"
    else:
        provider.handle_tool_call.assert_not_called()


@pytest.mark.parametrize("case", ["reject", "revoke", "fallback", "echo", "retry", "disabled"])
def test_transport_permission_is_checked_at_every_send(vault, llm_server, case):
    from jiuwen_memory_adapter.agent_security import ApprovalChoice, LlmTarget
    from jiuwen_memory_adapter.agent_security.approval import ApprovalInbox
    from jiuwen_memory_adapter.agent_security.llm import LlmCallContext, create_llm_adapter
    from jiuwen_memory_adapter.agent_security.results import ResultGuard
    from jiuwen_memory_adapter.agent_security.sources import SourceLedger

    from ..agent_security.fixtures import llm_guard

    actor = Actor("local", SCOPE.user, "session", "work", "1")
    root, server = llm_server
    endpoint = urljoin(root, "/chat/completions")
    guard = llm_guard({"a", "b"})
    sources = SourceLedger()
    sources.begin(actor, fresh=True)
    approvals = []
    results = ResultGuard(sources, guard.inspector.text, authorize_input=lambda *_: True)

    def notify(owner, _event):
        approval, = inbox.pending(owner)
        assert approval["credential_use"] and approval["preview"] is None
        assert KEY not in str(approval)
        approvals.append(approval["approval_id"])
        if case == "revoke":
            vault.store.set_enabled(False, 2)
        inbox.decide(
            actor=actor, approval_id=approval["approval_id"], version=approval["version"],
            choice=ApprovalChoice.ABORT if case == "reject" else ApprovalChoice.CONTINUE_ORIGINAL,
        )

    inbox = ApprovalInbox(guard.broker, notify=notify)
    plugin = SimpleNamespace(
        closed=False, sources=sources, inbox=inbox, broker=guard.broker, authorize=lambda _: True,
        owner_for=lambda who: who,
    )
    if case == "disabled":
        policy = vault.store.snapshot()[2].mapping()
        policy["model"] = False
        vault.store.set_policy(policy, 2)
    service = _service(vault, plugin)
    credentials = SwarmCredentials(service, {}, {})
    alias, = service.view(actor, vault.key).values()
    sources.register_provider(MEMORY_PROVIDER, lambda *_: True)
    sources.record(actor, [_reference(vault.key)])
    from jiuwen_memory_adapter.agent_security import TargetRule
    from jiuwen_memory_adapter.jiuwenswarm.security_policy import SwarmEgressPolicy
    guard.policy = SwarmEgressPolicy(
        [TargetRule("a"), TargetRule("b")], SwarmPolicySettings.defaults(), lambda _: True,
    )
    adapter = create_llm_adapter(
        {"framework": "openjiuwen"}, guard, sources=sources, results=results,
        targets=[
            LlmTarget("a", "OpenAI", "fixture", endpoint),
            LlmTarget("b", "OpenAI", "other", endpoint),
        ],
        context_for=lambda _: LlmCallContext(actor, "request"),
        present=lambda _: pytest.fail("unexpected disclosure"),
    )
    adapter.credential_sender = credentials.send_model
    if case == "echo":
        server["responses"]["/chat/completions"] = {
            "type": "application/json",
            "chunks": [json.dumps({"choices": [{"message": {"content": KEY}}]})],
        }
    if case == "retry":
        server["failures"]["/chat/completions"] = 1

    async def run():
        headers = {"authorization": "Bearer " + alias}
        body = {
            "model": "other" if case == "fallback" else "fixture",
            "messages": [{"role": "user", "content": "hello"}],
        }
        with adapter.scope("request"):
            async with adapter.create_http_client(
                backend="httpx", auth_headers=headers, target_ids={"a"},
            ) as client:
                request = client.build_request("POST", endpoint, headers=headers, json=body)
                if case == "retry":
                    assert (await client.send(request)).status_code == 503
                    assert (await client.send(request)).status_code == 200
                else:
                    with pytest.raises(SecurityDenied) as exc:
                        await client.send(request)
                    assert KEY not in str(exc.value)
                assert request.headers.get("authorization") == headers["authorization"]

    try:
        asyncio.run(run())
        count = {"echo": 1, "retry": 2}.get(case, 0)
        assert len(server["calls"]) == count
        assert len(set(approvals)) == {"fallback": 0, "disabled": 0, "retry": 2}.get(case, 1)
        assert KEY not in str(server["calls"])
    finally:
        adapter.close()
        results.close()
        inbox.close()
        guard.broker.close()
        sources.close()


def test_verified_artifacts(vault, tmp_path):
    from jiuwen_memory.api import Context

    item = _publish_artifacts(vault, tmp_path)
    policy = vault.store.snapshot()[2].mapping()
    policy.update(read_enabled=True, read_s2=True)
    vault.store.set_policy(policy, 2)
    security = vault.authenticate()
    for kind, name, phone in [
        ("skill", "support-call", "13900139002"),
        ("summary", "user_profile.md", "13900139001"),
        ("summary", "memory_summary.md", "13900139004"),
    ]:
        snapshot = vault.api.get_agent_artifact(Context(scope=SCOPE), kind, name, security=security)
        assert snapshot, name
        unit, revision = snapshot
        assert phone not in unit.content and "[JW-PRIVATE:" in unit.content
        grant = dict(security=security, revision=revision, levels=frozenset({"S2"}))
        if kind == "skill":
            visible = vault.api.read_agent_skill(name, SCOPE, **grant)
        else:
            visible = vault.api.read_agent_summary(Context(scope=SCOPE), name, **grant)
        assert phone in visible
    saved = vault.api.get(item.id, SCOPE, security=security)
    assert "13900139003" not in saved.content
    assert "13900139003" in vault.api.read_agent_original(
        item.id, SCOPE, security=security, revision=saved.system_metadata["privacy_revision"],
        levels=frozenset({"S2"}),
    )
