# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Third-party document writes through the installed Portal and Local entry points."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import date
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import yaml

from jiuwen_memory.api import (
    BatchWriteItem,
    Credentials,
    LocalTokenStore,
    PermissionDeniedError,
    Role,
    Scope,
    SpaceMember,
    SpaceSpec,
    Surface,
    ValidationError,
    assemble_runtime,
    build_dev_authenticator,
    issue_token,
    new_request_context,
    token_digest,
)
from jiuwen_memory.common.llm.base import LlmProducer
from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
from jiuwen_memory.construction.classifier_impl import llm_classifier
from jiuwen_memory.construction.classifier_impl.llm_classifier import LLMClassifier
from jiuwen_memory_adapter.continuity.mcp import _apply_local_scope, _LocalConnection
from jiuwen_memory_entry.local.discovery import live_discovery
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.hosts.registry import HOSTS
from jiuwen_memory_entry.local.install import Installation, _write_record
from jiuwen_memory_entry.local.service import LocalService
from jiuwen_memory_entry.local.sync.access import SourceAccess
from jiuwen_memory_entry.local.sync.engine import SyncEngine
from jiuwen_memory_entry.local.sync.grant import new_grant
from jiuwen_memory_entry.local.sync.ledger import SyncLedger
from jiuwen_memory_entry.local.sync.model import ImportItem, ItemId, ScanResult
from jiuwen_memory_entry.local.sync.readers.hermes import HermesReader
from jiuwen_memory_entry.local.sync.readers.workbuddy import WorkBuddyReader
from jiuwen_memory_entry.portal.requests import invoke_agent_mcp, invoke_browser_api
from tests.support.whitebox import private_method

pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[4]


class _DocumentModel(EchoLLM):
    """Only the explicitly named model sees the classification prompt."""


@LlmProducer.register("document_classification_fixture")
def _build_model(config):
    return _DocumentModel()


def _offline_model(config):
    config["globals"].update(
        watch_document=False, embedder_dim=64, memory_consolidation={"enabled": False},
    )
    config["shadow_index"]["default"]["params"]["tokenizer"] = "default"
    config["tokenizer"] = {"default": "whitespace"}
    config["llm"] = {"default": "document_classification_fixture"}
    config["embedder"] = {"default": {"target": "hashing", "params": {"tokenizer": "default"}}}


@pytest.fixture
def portal(tmp_path, request):
    path = _ROOT / "deploy/local/document-memory-http.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))["memory_api"]
    config["markdown_store"]["default"]["params"]["root"] = str(tmp_path)
    config["shadow_index"]["default"]["params"]["db_path"] = str(tmp_path / "shadow.db")
    _offline_model(config)
    config["globals"]["importance_category_map"] = {"default": "0.62"}
    if hasattr(request, "param"):
        # Global values cannot turn on a missing or disabled local binding.
        config["globals"]["classify_memory_class"] = True
        if request.param == "missing":
            del config["classifier"]["agent_direct"]
        else:
            config["classifier"]["agent_direct"]["params"]["classify_memory_class"] = False
    owner = {"actor": {"org": "local", "user": "alice"}}
    auth = build_dev_authenticator(identities={"owner": owner})
    security = new_request_context(
        auth.authenticate(Credentials(api_key="owner")), surface=Surface.HTTP,
    )
    with closing(assemble_runtime(config=config)) as runtime:
        yield runtime.api, security


def _import_files(api, security, root, reader, files, ledger, scope):
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    grant = new_grant(
        [str(root)], types={"profile", "fact", "daily_log"}, target_space=scope.space or "init",
    )
    install = SimpleNamespace(
        install_id=reader.host, host=reader.host, actor=security.auth.actor,
    )
    engine = SyncEngine(api, ledger, write_scope=scope, check_target_outputs=True)
    args = (security, install, reader, SourceAccess(grant), grant)
    preview = engine.run_scan(*args, dry_run=True)
    assert preview.added == len(files)
    assert not ledger.sources_for_install(install.install_id)
    report = engine.run_scan(*args)
    assert not report.failed and not report.unconfirmed_writes
    assert report.added == preview.added
    assert engine.run_scan(*args).skipped == preview.added
    units = []
    for source in ledger.sources_for_install(install.install_id):
        for output in ledger.outputs_by_op(source.op_id):
            unit = api.get(output.unit_id, scope, security=security)
            assert unit.scope == scope
            assert unit.system_metadata["source_app"] == reader.host
            assert unit.system_metadata["sync_created_by"] == source.op_id
            assert unit.system_metadata["importance"]
            digest = hashlib.sha256(unit.content.strip().encode()).hexdigest()
            assert output.initial_digest == digest
            units.append(unit)
    return units


def _count(api, security, memory_class):
    payload = {"extensions": {"personal": {"memory_class": memory_class}}}
    return invoke_browser_api(api, "list", payload, security=security)["count"]


def test_import_uses_reader_kind_and_source_day_without_llm(portal, tmp_path, monkeypatch):
    api, security = portal
    classify = Mock(side_effect=AssertionError("known sources must not invoke a model"))
    monkeypatch.setattr(LLMClassifier, "classify", classify)
    files = {
        "user-a-personal/USER.md": "# USER.md - About Your Human\n- **City:** 北京\n- **Name:** \n",
        "memory/a_memery.md": "# User Memory Profile\n## Memory Block\n- 喜欢游泳\n",
        "memory/2025-03-12.md": "计划 2025-03-20 交付报告",
        "memory/2025-02-30.md": "没有合法日期",
        "MEMORY.md": "构建工具是 uv",
    }
    with closing(SyncLedger(tmp_path / "ledger.db")) as ledger:
        units = _import_files(
            api, security, tmp_path / "workbuddy", WorkBuddyReader(), files, ledger,
            security.auth.actor,
        )
        units += _import_files(
            api, security, tmp_path / "hermes", HermesReader(),
            {"memories/USER.md": "用户喜欢苹果", "memories/MEMORY.md": "项目使用 SQLite"},
            ledger, security.auth.actor,
        )
    classify.assert_not_called()
    assert len(units) == 7
    for unit in units:
        metadata = unit.system_metadata
        assert metadata["importance"] == "0.62"
        if "2025-03-20" in unit.content:
            assert unit.temporal.t_message.date().isoformat() == "2025-03-12"
            expected = ("daily_memory", "episodic", "memory/daily_memory/2025-03-12.md")
        elif "没有合法日期" in unit.content:
            assert unit.temporal.t_message is None
            expected = ("daily_memory", "episodic", f"memory/daily_memory/{date.today()}.md")
        elif "uv" in unit.content or "SQLite" in unit.content:
            expected = ("long_term_memory", "semantic", "memory/MEMORY.md")
        else:
            expected = ("user_profile", "semantic", "USER.md")
        assert (metadata["memory_class"], unit.tier.value, metadata["md_filename"]) == expected
        assert unit.content in (tmp_path / expected[2]).read_text(encoding="utf-8")
    assert _count(api, security, "user_profile") == 3
    assert _count(api, security, "long_term_memory") == 2
    assert _count(api, security, "daily_memory") == 2


def test_installed_agent_classifies_original_once_without_reclassifying_browser_or_sdk(
    portal, tmp_path, monkeypatch,
):
    api, security = portal
    prompt = "记住我今年20岁"
    model = Mock(return_value=json.dumps([{
        "source_id": 1, "memory_class": "user_profile", "tier": "episodic", "tags": ["年龄"],
        "is_credential": False, "project_fact": False, "content": "model rewrite",
    }]))
    monkeypatch.setattr(_DocumentModel, "chat", model)
    result = invoke_agent_mcp(api, "add", {"content": prompt}, security, source_app="dsh")
    assert len(result) == 1
    assert api.get(result[0]["id"], security.auth.actor, security=security).content == prompt
    assert result[0]["tier"] == "semantic"
    assert result[0]["tags"] == ["年龄"]
    metadata = result[0]["system_metadata"]
    assert metadata["source_app"] == "dsh"
    assert metadata["memory_class"] == "user_profile"
    assert metadata["md_filename"] == "USER.md"
    assert prompt in (tmp_path / "USER.md").read_text(encoding="utf-8")
    assert _count(api, security, "user_profile") == 1
    invoke_browser_api(api, "add", {"scope": {}, "content": prompt}, security=security)
    fake = {
        "source_app": "dsh", "source_key": "profile|USER.md|item",
        "sync_created_by": "fake", "sync_initial_digest": "fake", "infer": "false",
    }
    unit, = api.add(prompt, security.auth.actor, security=security, system_metadata=fake)
    assert unit.system_metadata["memory_class"] == "long_term_memory"
    assert _count(api, security, "user_profile") == 1
    model.assert_called_once()
    assert "memory_class" in model.call_args.args[0][0].content
    assert 0 < model.call_args.kwargs["timeout"] < 60


@pytest.mark.parametrize("portal", ["missing", "disabled"], indirect=True)
def test_agent_model_requires_explicit_binding(portal, monkeypatch):
    api, security = portal
    model = Mock(side_effect=AssertionError("classification is not enabled"))
    monkeypatch.setattr(_DocumentModel, "chat", model)
    result = invoke_agent_mcp(
        api, "add", {"content": "保留原文"}, security, source_app="dsh",
    )
    model.assert_not_called()
    assert result[0]["tier"] == "semantic"
    assert result[0]["system_metadata"]["memory_class"] == "long_term_memory"
    assert result[0]["system_metadata"]["importance"] == "0.62"


@pytest.mark.parametrize(
    "key", ["memory_class", "is_credential", "author_principal", "_direct_kind"],
)
def test_public_writes_cannot_set_classification(portal, key):
    api, security = portal
    with pytest.raises(ValidationError):
        api.add(
            "external", security.auth.actor, security=security, system_metadata={key: "profile"},
        )
    with pytest.raises(ValidationError):
        invoke_agent_mcp(api, "add", {"content": "external", key: "profile"}, security,
                         source_app="dsh")
    result = api.batch_add(
        [BatchWriteItem(content="external", system_metadata={key: "profile"})],
        security.auth.actor, security=security,
    )
    assert result.outcomes[0].error_type == "ValidationError"


def test_split_log_recovers_all_outputs_without_a_second_write(portal, tmp_path, monkeypatch):
    api, security = portal
    original = api.add
    writes = []

    def lose_response(*args, **kwargs):
        writes.append((args, kwargs, original(*args, **kwargs)))
        raise TimeoutError("lost response after commit")

    monkeypatch.setattr(api, "add", lose_response)
    text = ("原始日志内容" * 1600) + "结束"
    with closing(SyncLedger(tmp_path / "ledger.db")) as ledger:
        units = _import_files(
            api, security, tmp_path / "workbuddy", WorkBuddyReader(),
            {"memory/2025-03-15.md": text}, ledger, security.auth.actor,
        )
        source, = ledger.sources_for_install("workbuddy")
        assert source.state == "ok" and set(source.refs) == {unit.id for unit in units}
        assert len(units) > 1 and len(writes) == 1
        for unit in units:
            assert unit.system_metadata["md_filename"] == "memory/daily_memory/2025-03-15.md"
            assert unit.system_metadata["memory_class"] == "daily_memory"
            assert unit.tier.value == "episodic"
            assert "_direct_kind" not in unit.system_metadata
            output = ledger.get_output(unit.id)
            assert unit.system_metadata["source_digest"] != output.initial_digest
        args, kwargs, written = writes[0]
        replay = original(*args, **kwargs)
        assert [unit.id for unit in replay] == [unit.id for unit in written]
        assert "".join(unit.content for unit in replay) == text
        receipt = api.operation_receipt(source.op_id, security.auth.actor, security=security)
        assert all("_direct_kind" not in unit.system_metadata for unit in receipt.units)
    assert _count(api, security, "daily_memory") == len(units)


def _extract_profile(messages, *, evidence="", **options):
    source_id = re.search(r"(?m)^\[ID: ([^\]]+)\]", messages[-1].content)[1]
    return json.dumps([{
        "source_id": source_id, "target": "fact", "tier": "semantic",
        "memory_class": "user_profile", "content": "The user prefers green tea.",
        **({"evidence_type": "user_statement", "evidence": evidence} if evidence else {}),
        "confidence": 0.95, "is_credential": False, "project_fact": False,
    }])


def test_session_turn_still_extracts_derived_profile(portal, tmp_path, monkeypatch):
    api, security = portal
    monkeypatch.setattr(_DocumentModel, "chat", staticmethod(_extract_profile))
    item = ImportItem(
        item_id=ItemId("session_turn", "fixture", "turn1"), root=str(tmp_path),
        text="User: I prefer green tea.\nAssistant: Got it.",
    )
    grant = new_grant([str(tmp_path)], types={"session_turn"}, target_space="init")
    install = SimpleNamespace(install_id="dsh", host="dsh", actor=security.auth.actor)
    reader = SimpleNamespace(scan=lambda *args, **kw: ScanResult(items=[item]))
    with closing(SyncLedger(tmp_path / "ledger.db")) as ledger:
        engine = SyncEngine(api, ledger, write_scope=security.auth.actor)
        report = engine.run_scan(security, install, reader, SourceAccess(grant), grant)
        assert report.added == 1, report
        source, = ledger.sources_for_install("dsh")
        unit = api.get(source.refs[0], security.auth.actor, security=security)
        assert unit.content == "The user prefers green tea."
        assert unit.system_metadata["memory_class"] == "user_profile"
        assert "sync_initial_digest" not in unit.system_metadata


@pytest.mark.parametrize("response", ["not-json", TimeoutError()])
def test_agent_classification_failure_persists_original_once(portal, response, monkeypatch):
    api, security = portal
    model = Mock(side_effect=[response])
    monkeypatch.setattr(_DocumentModel, "chat", model)
    result = invoke_agent_mcp(
        api, "add", {"content": "保留原文"}, security, source_app="dsh",
    )
    model.assert_called_once()
    unit = api.get(result[0]["id"], security.auth.actor, security=security)
    assert (unit.content, unit.tier.value) == ("保留原文", "semantic")
    assert unit.system_metadata["md_filename"] == "memory/MEMORY.md"
    assert _count(api, security, "long_term_memory") == 1


def test_agent_write_commits_while_model_ignores_timeout(portal, monkeypatch):
    api, security = portal
    started, release, finished = Event(), Event(), Event()

    def slow_chat(messages, **options):
        started.set()
        release.wait(5)
        finished.set()
        return json.dumps([{
            "source_id": 1, "tier": "semantic", "memory_class": "user_profile",
            "is_credential": False, "project_fact": False,
        }])

    monkeypatch.setattr(llm_classifier, "_AGENT_CLASSIFY_SECONDS", 0.2)
    monkeypatch.setattr(_DocumentModel, "chat", staticmethod(slow_chat))
    try:
        result = invoke_agent_mcp(
            api, "add", {"content": "保留原文"}, security, source_app="dsh",
        )
        assert started.is_set() and not finished.is_set()
        assert result[0]["system_metadata"]["md_filename"] == "memory/MEMORY.md"
    finally:
        release.set()
    assert finished.wait(3)
    unit = api.get(result[0]["id"], security.auth.actor, security=security)
    assert unit.content == "保留原文"
    assert _count(api, security, "long_term_memory") == 1
    assert _count(api, security, "user_profile") == 0


def _register(home, name, actor, role):
    token = issue_token()
    with closing(LocalTokenStore(str(home.data_dir / "tokens.db"))) as store:
        store.register(name, token_digest(token), actor, role)
        return token, new_request_context(store.resolve(token), surface=Surface.HTTP)


@contextmanager
def _running_service(service):
    # LocalService normally runs in its own process and tightens the POSIX umask.
    previous_mask = os.umask(0o077) if os.name != "nt" else None
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            serving = pool.submit(service.serve)
            try:
                deadline = time.monotonic() + 60
                discovery = live_discovery(service.home)
                while discovery is None:
                    if serving.done():
                        pytest.fail(f"LocalService stopped with code {serving.result()}")
                    if time.monotonic() >= deadline:
                        pytest.fail("LocalService did not become ready")
                    time.sleep(0.05)
                    discovery = live_discovery(service.home)
                yield discovery.port
            finally:
                service.request_stop()
            assert serving.result(timeout=15) == 0
    finally:
        if previous_mask is not None:
            os.umask(previous_mask)


@pytest.fixture
def local_service(tmp_path):
    home = MemoryHome(tmp_path / "home")
    init_home(home, document_root=tmp_path / "documents", model=ModelSettings())
    settings = yaml.safe_load(home.service_config.read_text(encoding="utf-8"))
    _offline_model(settings["memory_api"])
    home.service_config.write_text(yaml.safe_dump(settings), encoding="utf-8")
    service = LocalService(home)
    with _running_service(service) as port:
        _, admin = _register(home, "admin", Scope(org="local", user="operator"), Role.ADMIN)
        service.api.create_space(SpaceSpec(org="local", space="init"), security=admin)
        clients = {}
        for host in ("workbuddy", "dsh"):
            name = f"{host}-test"
            actor = HOSTS[host].install_actor(name, "local")
            install = Installation(name, host, name, actor, "init", state="connected")
            _write_record(home, install)
            token, security = _register(home, name, actor, Role.USER)
            service.api.add_space_member("local", "init", SpaceMember(scope=actor), security=admin)
            clients[host] = (install, token, security)
        yield service.api, service, port, clients


def _ordinary_recall(port, token):
    with httpx.Client(
        base_url=f"http://127.0.0.1:{port}", headers={"Authorization": f"Bearer {token}"},
        trust_env=False,
    ) as client:
        response = client.post(
            "/local/hook/recall",
            json={"host_session_id": "session", "turn_id": "turn", "prompt": "profilecheck",
                  "top_k": 10, "project": "init"},
        )
        assert response.status_code == 200, response.text
        return {item["content"] for item in response.json()["view"]["items"]}


def _local_add(service, port, install, token, content):
    scope = {"org": install.actor.org, "space": install.project}
    payload = _apply_local_scope(
        "agent_memory_add", {"content": content}, scope, local_source=install.host,
    )
    with closing(_LocalConnection(
        SimpleNamespace(port=port), service.home, token, install.install_id,
        default_scope=scope, source_app=install.host,
    )) as bridge:
        result = bridge.call("add", payload)
    assert isinstance(result, list), result
    return result


def test_local_hook_uses_bound_owner_for_future_ordinary_turns_only(local_service, monkeypatch):
    from functools import partial

    from jiuwen_memory.storage.markdown_impl.profile_document import accepts_input
    from jiuwen_memory_entry.local.portal_agents import bind_ordinary_owner
    from jiuwen_memory_entry.local.profile import project_profile_context
    from jiuwen_memory_entry.local.turns import TurnKey

    api, service, port, clients = local_service
    source, token, _ = clients["dsh"]
    _write_record(service.home, replace(source, capture="all", hooks=True))
    actor = Scope(org="local", user="owner")
    owner = Installation("jiuwenswarm-test", "jiuwenswarm", "swarm", actor, "init",
                         state="connected")
    _write_record(service.home, owner)
    secret, security = _register(service.home, owner.install_id, actor, Role.USER)
    (service.home.installs_dir / owner.install_id / "token").write_text(secret, encoding="utf-8")
    _, admin = _register(
        service.home, "admin-hook", Scope(org="local", user="operator"), Role.ADMIN,
    )
    api.add_space_member("local", "init", SpaceMember(scope=actor), security=admin)
    turn = {"host_session_id": "session", "prompt": "I prefer green tea.", "project": "init",
            "ordinary_user": "untrusted", "user": "untrusted"}
    model = partial(_extract_profile, evidence=turn["prompt"])
    monkeypatch.setattr(_DocumentModel, "chat", staticmethod(model))
    with httpx.Client(
        base_url=f"http://127.0.0.1:{port}", headers={"Authorization": f"Bearer {token}"},
        trust_env=False,
    ) as client:
        def hook(action, turn_id):
            body = {**turn, "turn_id": turn_id}
            if action == "capture":
                body["answer"] = "Got it."
            response = client.post(f"/local/hook/{action}", json=body)
            assert response.status_code == 200, response.text
            return response.json()

        hook("recall", "old")
        assert bind_ordinary_owner(service.home, source.install_id, owner.install_id)
        hook("recall", "new")

        def pending_user(turn_id):
            key = TurnKey(source.connector_id, "init", turn["host_session_id"], turn_id)
            return service.turn_store().get_pending(key).ordinary_user

        assert pending_user("old") == ""
        assert pending_user("new") == actor.user
        result = hook("capture", "new")
        assert result["status"] == "committed", result
        assert hook("capture", "new")["status"] == "committed"
        scope = replace(source.actor, user=actor.user, space="init")
        page = api.list(scope, security=security, limit=100)
        unit, = [item for item in page.items if item.content == turn["prompt"]]
        assert unit.scope == scope
        assert unit.system_metadata["author_principal"] == "user:owner"
        assert unit.system_metadata["source_app"] == "dsh"
        assert accepts_input(unit)
        personal = replace(actor, space="init")
        security = project_profile_context(security, "init")
        targets = private_method(api, "_consolidation_targets")
        buckets = private_method(api, "_consolidation_buckets")
        can_read = private_method(api, "_can_read_summary_input")
        assert scope in buckets(personal, security, None, dict(targets(personal, security))[None])
        assert can_read(unit, security, consolidation_owner=personal)
        hook("recall", "revoked")
        with closing(LocalTokenStore(str(service.home.data_dir / "tokens.db"))) as store:
            store.revoke(owner.install_id)
        assert hook("capture", "revoked")["status"] == "rejected"


def test_local_mcp_and_import_profiles_are_injected_only_for_their_author(
    local_service, monkeypatch, tmp_path,
):
    api, service, port, clients = local_service
    install, token, security = clients["dsh"]
    _, other_token, other = clients["workbuddy"]
    scope = Scope(org="local", space="init")
    model = Mock(return_value=json.dumps([{
        "source_id": 1, "tier": "semantic", "memory_class": "user_profile", "tags": ["年龄"],
        "is_credential": False, "project_fact": False,
    }]))
    monkeypatch.setattr(_DocumentModel, "chat", model)
    content = "profilecheck 我今年20岁"
    result = _local_add(service, port, install, token, content)
    assert result[0]["system_metadata"]["memory_class"] == "user_profile"
    assert result[0]["system_metadata"]["md_filename"] == "USER.md"
    assert "_direct_kind" not in result[0]["system_metadata"]
    assert api.get(result[0]["id"], scope, security=security).content == content
    with closing(SyncLedger(tmp_path / "ledger.db")) as ledger:
        own = "profilecheck 喜欢游泳"
        _import_files(
            api, other, tmp_path / "workbuddy", WorkBuddyReader(), {"USER.md": own}, ledger, scope,
        )
    model.assert_called_once()
    shared = "profilecheck shared project"
    api.add(shared, scope, security=other)
    assert _ordinary_recall(port, token) == {content, shared}
    assert _ordinary_recall(port, other_token) == {own, shared}

    # Losing access after search must never expose the stale profile hit.
    original_get = api.get
    revoked = []

    def revoke_profile(unit_id, target, *, security):
        if unit_id == result[0]["id"]:
            revoked.append(target)
            raise PermissionDeniedError(message="profile access revoked")
        return original_get(unit_id, target, security=security)

    monkeypatch.setattr(api, "get", revoke_profile)
    assert _ordinary_recall(port, token) == {shared}
    assert revoked == [scope]


def test_classified_credential_is_never_injected_by_ordinary_hooks(local_service, monkeypatch):
    api, service, port, clients = local_service
    install, token, security = clients["dsh"]
    model = Mock(return_value=json.dumps([{
        "source_id": 1, "tier": "semantic", "memory_class": "user_profile",
        "tags": ["sensitive-value"], "is_credential": True, "project_fact": False,
    }]))
    monkeypatch.setattr(_DocumentModel, "chat", model)
    scope = Scope(org="local", space="init")
    content = "profilecheck sensitive-value"
    result = _local_add(service, port, install, token, content)
    model.assert_called_once()
    unit = api.get(result[0]["id"], scope, security=security)
    assert unit.content == content
    assert unit.system_metadata["is_credential"] == "true"
    assert unit.system_metadata["memory_class"] == "long_term_memory"
    assert unit.system_metadata["md_filename"].endswith("/MEMORY.md")
    assert "sensitive-value" not in unit.tags
    shared = "profilecheck shared"
    api.add(shared, scope, security=security)
    for _, install_token, _ in clients.values():
        assert _ordinary_recall(port, install_token) == {shared}


def test_local_experience_mcp_checks_installation_before_extraction(local_service, monkeypatch):
    api, _, port, clients = local_service
    install, token, _ = clients["dsh"]
    scope = {"org": "local", "space": install.project, "agent": install.actor.agent}
    task = {"prompt": "verify", "answer": "done", "steps": [{"tool": "test", "result": "ok"}]}

    def submission(**extras):
        return _apply_local_scope("agent_memory_submit_experience", task | extras, scope,
                                  local_source="dsh")

    payload = submission()
    writes = Mock(return_value=[])
    monkeypatch.setattr(api, "add", writes)
    headers = {"Authorization": f"Bearer {token}", "X-Jiuwen-Local-MCP": "add"}
    with httpx.Client(
        base_url=f"http://127.0.0.1:{port}", headers=headers, trust_env=False,
    ) as client:
        for axis in ("space", "agent"):
            forged = {**payload, "scope": {**scope, axis: "other"}}
            assert client.post("/v1/add", json=forged).status_code == 403
        assert client.post("/v1/add", json={**payload, "content": "changed"}).status_code == 400
        writes.assert_not_called()
        response = client.post("/v1/add", json=payload)
        assert response.status_code == 200, response.text
        writes.assert_called_once()
        assert writes.call_args.kwargs["security"].auth.actor == install.actor

        refs = [{"id": "lesson", "ref": "0.e"}]
        with_refs = submission(retrieved=refs)
        changed = with_refs["content"].replace("0.e", "0.n")
        assert client.post("/v1/add", json={**with_refs, "content": changed}).status_code == 400
        writes.assert_called_once()
        response = client.post("/v1/add", json=with_refs)
        assert response.status_code == 200 and writes.call_count == 2, response.text
        submitted = writes.call_args.kwargs
        original_id = payload["system_metadata"]["trajectory_id"]
        assert submitted["system_metadata"]["trajectory_id"] == original_id
        assert json.loads(submitted["content"])["retrieved"] == refs


def test_local_add_requires_live_installation_and_fixed_shape(local_service, monkeypatch):
    _, service, port, clients = local_service
    install, token, _ = clients["dsh"]
    model = Mock()
    monkeypatch.setattr(_DocumentModel, "chat", model)
    scope = {"org": "local", "space": "init"}
    payload = _apply_local_scope("agent_memory_add", {"content": "text"}, scope, local_source="dsh")
    with httpx.Client(
        base_url=f"http://127.0.0.1:{port}", headers={"Authorization": f"Bearer {token}"},
        trust_env=False,
    ) as client:
        # Bare SDK calls and older bridges cannot select the model using source_app.
        response = client.post("/v1/add", json=payload)
        assert response.status_code == 200, response.text
        assert response.json()[0]["system_metadata"]["memory_class"] == "long_term_memory"
        client.headers["X-Jiuwen-Local-MCP"] = "add"
        for changes in (
            {"scope": {**scope, "space": "other"}},
            {"system_metadata": {"source_app": "workbuddy"}},
            {"system_metadata": {"source_app": "dsh", "memory_class": "user_profile"}},
            {"continuity": {}},
        ):
            assert client.post("/v1/add", json={**payload, **changes}).status_code == 400
        _write_record(service.home, replace(install, state="disconnected"))
        assert client.post("/v1/add", json=payload).status_code == 403
        client.headers["Authorization"] = "Bearer invalid"
        assert client.post("/v1/add", json=payload).status_code == 401
    model.assert_not_called()
