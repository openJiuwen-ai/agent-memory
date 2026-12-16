"""Sync HTTP endpoints: preview, frozen plan execute, status, revoke cleanup."""

from __future__ import annotations

import json
import os
import signal
import time
from contextlib import closing

import pytest
import yaml
import zstandard

from jiuwen_memory.api import LocalTokenStore, Role, Scope, issue_token, token_digest
from jiuwen_memory_entry.local import cli
from jiuwen_memory_entry.local.client import ServiceClient
from jiuwen_memory_entry.local.discovery import ensure_service, live_discovery
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.install import set_sync_grant
from jiuwen_memory_entry.local.locks import file_lock
from jiuwen_memory_entry.local.sync.grant import new_grant
from jiuwen_memory_entry.local.sync.ledger import SourceRow, SyncLedger
from jiuwen_memory_entry.local.sync.readers import normalized_digest
from jiuwen_memory_entry.local.sync.space import space_lock

pytestmark = pytest.mark.integration

MODEL = ModelSettings(
    llm_base_url="https://api.deepseek.com", llm_model="m",
    llm_api_key_ref="env:KEY", embedder_base_url="http://x/v1",
    embedder_model="m", embedder_api_key_ref="env:KEY",
)
ORG = "local"
PROJECT = "sync-project"


def _local_only(service_config) -> None:
    settings = yaml.safe_load(service_config.read_text(encoding="utf-8"))
    api = settings["memory_api"]
    api["tokenizer"] = {"default": {"target": "whitespace"}}
    api["shadow_index"]["default"]["params"]["tokenizer"] = "default"
    api["llm"] = {"default": "echo"}
    api["embedder"] = {
        "default": {"target": "hashing", "params": {"tokenizer": "default", "embedder_dim": 64}}
    }
    api["extractor"] = {
        "default": {"target": "keyword", "params": {"tokenizer": "default"}}
    }
    api["reranker"] = {
        "default": {"target": "overlap", "params": {"tokenizer": "default"}}
    }
    service_config.write_text(yaml.safe_dump(settings, sort_keys=False), encoding="utf-8")


@pytest.fixture(name="sync_home")
def _sync_home(tmp_path, request):
    home = MemoryHome(tmp_path / "home")
    init_home(home, document_root=tmp_path / "docs", model=MODEL)
    _local_only(home.service_config)
    host = getattr(request, "param", "codex")
    source = tmp_path / host
    (source / "memories").mkdir(parents=True)
    (source / "memories" / "MEMORY.md").write_text(
        "# Facts\n\n- user prefers dark mode\n", encoding="utf-8"
    )
    install_id = f"{host}-sync"
    token = issue_token()
    directory = home.installs_dir / install_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "token").write_text(token + "\n", encoding="utf-8")
    types = {"session_turn"} if host == "dsh" else {"fact"}
    grant = new_grant([str(source)], types=types, target_space=PROJECT)
    (directory / "install.json").write_text(
        json.dumps(
            {
                "install_id": install_id,
                "host": host,
                "connector_id": install_id,
                "actor": {
                    "org": ORG, "space": "", "user": "",
                    "agent": install_id, "session": "",
                },
                "project": PROJECT,
                "capture": "off",
                "state": "connected",
                "hooks": False,
                "sync": grant.as_dict(),
            }
        ),
        encoding="utf-8",
    )
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    try:
        store.register(
            install_id, token_digest(token),
            Scope(org=ORG, agent=install_id), Role.ADMIN,
        )
    finally:
        store.close()
    yield home, token, source
    discovery = live_discovery(home)
    if discovery is not None:
        try:
            os.kill(discovery.pid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and live_discovery(home) is not None:
            time.sleep(0.1)


def test_sync_mirror_ignores_injected_context(sync_home):
    from jiuwen_memory_entry.local.capture_filter import CONTEXT_CLOSE, CONTEXT_OPEN

    home, token, _source = sync_home
    discovery = ensure_service(home, timeout=90)
    client = ServiceClient(discovery, token)
    status, space = client.post(
        "/v1/create_space",
        {"spec": {"org": ORG, "space": PROJECT,
                  "owner": {"org": ORG, "agent": "codex-sync"}}},
    )
    assert status == 200, space
    status, before = client.post(
        "/v1/list", {"scope": {"org": ORG, "space": PROJECT}}
    )
    assert status == 200, before
    status, body = client.post(
        "/local/sync/mirror",
        {
            "profile": "default",
            "target": "memory",
            "content": f"{CONTEXT_OPEN}\ninjected recall\n{CONTEXT_CLOSE}",
            "action": "add",
            "project": PROJECT,
        },
    )
    assert status == 200, body
    assert body == {"ignored": True, "reason": "injected context"}, body
    status, after = client.post(
        "/v1/list", {"scope": {"org": ORG, "space": PROJECT}}
    )
    assert status == 200, after
    assert len(after["items"]) == len(before["items"]), after
    assert all(
        "injected recall" not in item["content"] for item in after["items"]
    ), "injected context is never written"


def test_sync_frozen_plan_rejects_changed_source(sync_home):
    home, token, source = sync_home
    discovery = ensure_service(home, timeout=90)
    client = ServiceClient(discovery, token)
    status, space = client.post(
        "/v1/create_space",
        {"spec": {"org": ORG, "space": PROJECT,
                  "owner": {"org": ORG, "agent": "codex-sync"}}},
    )
    assert status == 200, space
    status, preview = client.post("/local/sync", {"dry_run": True})
    assert status == 200, preview
    (source / "memories" / "MEMORY.md").write_text(
        "# Facts\n\n- user prefers dark mode\n- user likes tea\n", encoding="utf-8"
    )
    status, changed = client.post("/local/sync", {"plan_id": preview["plan_id"]})
    assert status == 409, changed
    status, fresh = client.post("/local/sync", {"dry_run": True})
    assert status == 200, fresh
    assert fresh["added"] == 2, fresh


def _sync_client(sync_home):
    home, token, _source = sync_home
    client = ServiceClient(ensure_service(home, timeout=90), token)
    status, body = client.post(
        "/v1/create_space",
        {"spec": {"org": ORG, "space": PROJECT,
                  "owner": {"org": ORG, "agent": "codex-sync"}}},
    )
    assert status == 200, body
    return client


def _sync_lock(home, kind):
    if kind == "install":
        return file_lock(home.installs_dir / "codex-sync" / "sync.lock")
    return space_lock(PROJECT, home.data_dir)


@pytest.mark.parametrize("lock_kind", ["install", "space"])
def test_sync_preview_remains_read_only_while_sync_is_busy(sync_home, lock_kind):
    home, _token, _source = sync_home
    client = _sync_client(sync_home)
    ledger_path = home.data_dir / "local_sync.db"
    assert not ledger_path.exists(), "a new installation has no sync ledger"
    with _sync_lock(home, lock_kind):
        status, preview = client.post("/local/sync", {"dry_run": True})
    assert status == 200, preview
    assert preview["failed"] == [], preview
    assert preview["added"] == 1 and preview["plan_id"], preview
    assert not ledger_path.exists(), "preview must not initialize a persistent ledger"
    status, before = client.post("/v1/list", {"scope": {"org": ORG, "space": PROJECT}})
    assert status == 200 and not before["items"], before
    status, applied = client.post("/local/sync", {"plan_id": preview["plan_id"]})
    assert status == 200 and applied["added"] == 1 and not applied["failed"], applied


@pytest.mark.parametrize("lock_kind", ["install", "space"])
def test_sync_apply_reports_busy_and_preserves_plan_for_retry(sync_home, lock_kind):
    home, _token, _source = sync_home
    client = _sync_client(sync_home)
    status, preview = client.post("/local/sync", {"dry_run": True})
    assert status == 200, preview
    with _sync_lock(home, lock_kind):
        status, busy = client.post("/local/sync", {"plan_id": preview["plan_id"]})
    assert status == 409, busy
    assert "already running" in busy["error"], busy
    status, applied = client.post("/local/sync", {"plan_id": preview["plan_id"]})
    assert status == 200 and applied["added"] == 1 and not applied["failed"], applied
    status, repeat = client.post("/local/sync", {"dry_run": True})
    assert status == 200 and repeat["added"] == 0 and repeat["skipped"] == 1, repeat


@pytest.mark.parametrize("endpoint, body", [
    ("recover", {}),
    ("resolve", {"op": "pending-op", "action": "adopt"}),
])
def test_sync_recovery_reports_space_busy_instead_of_internal_error(sync_home, endpoint, body):
    home, _token, _source = sync_home
    client = _sync_client(sync_home)
    with space_lock(PROJECT, home.data_dir):
        status, busy = client.post(f"/local/sync/{endpoint}", body)
    assert status == 409, busy
    assert "already running" in busy["error"], busy


@pytest.mark.parametrize("lock_kind", ["install", "space"])
@pytest.mark.parametrize("action", ["add", "delete"])
def test_sync_mirror_reports_busy_and_succeeds_after_unlock(sync_home, lock_kind, action):
    home, _token, _source = sync_home
    client = _sync_client(sync_home)
    payload = {"target": "memory", "content": "User prefers concise answers.", "action": action}
    if action == "delete":
        status, created = client.post("/local/sync/mirror", {**payload, "action": "add"})
        assert status == 200 and created["unit_ids"], created
    query = {"scope": {"org": ORG, "space": PROJECT}}
    status, before = client.post("/v1/list", query)
    assert status == 200, before
    with _sync_lock(home, lock_kind):
        status, busy = client.post("/local/sync/mirror", payload)
    assert status == 409, busy
    assert busy["conflict"] is True and "already running" in busy["error"], busy
    status, unchanged = client.post("/v1/list", query)
    assert status == 200 and unchanged["items"] == before["items"], unchanged
    status, applied = client.post("/local/sync/mirror", payload)
    assert status == 200, applied
    if action == "add":
        assert applied["unit_ids"], applied
    else:
        assert set(applied["deleted"] + applied["retained"]) == set(created["unit_ids"]), applied


def test_sync_revoke_reports_busy_and_succeeds_after_unlock(sync_home):
    home, _token, _source = sync_home
    client = _sync_client(sync_home)
    status, created = client.post(
        "/local/sync/mirror", {"target": "memory", "content": "User prefers concise answers."},
    )
    assert status == 200 and created["unit_ids"], created
    query = {"scope": {"org": ORG, "space": PROJECT}}
    status, before = client.post("/v1/list", query)
    assert status == 200, before
    with space_lock(PROJECT, home.data_dir):
        status, busy = client.post("/local/sync/revoke", {"delete": "current"})
    assert status == 409 and "already running" in busy["error"], busy
    status, unchanged = client.post("/v1/list", query)
    assert status == 200 and unchanged["items"] == before["items"], unchanged
    status, applied = client.post("/local/sync/revoke", {"delete": "current"})
    assert status == 200, applied
    assert set(applied["deleted"] + applied["retained"]) == set(created["unit_ids"]), applied


@pytest.mark.parametrize("sync_home", ["hermes"], indirect=True)
def test_sync_applies_remaining_fact_when_an_approved_write_becomes_uncertain(sync_home):
    home, token, source = sync_home
    first = "user prefers dark mode"
    second = "user likes tea"
    (source / "memories" / "MEMORY.md").write_text(
        f"- {first}\n- {second}\n", encoding="utf-8",
    )
    client = ServiceClient(ensure_service(home, timeout=90), token)
    scope = {"org": ORG, "space": PROJECT}
    status, body = client.post(
        "/v1/create_space", {"spec": {**scope, "owner": {"org": ORG, "agent": "hermes-sync"}}},
    )
    assert status == 200, body
    status, preview = client.post("/local/sync", {"dry_run": True})
    assert status == 200 and preview.get("added") == 2, preview
    uncertain = SourceRow(
        "hermes-sync", str(source.resolve()), f"fact|default:MEMORY|{normalized_digest(first)}",
        PROJECT, "old", op_id="op", state="unconfirmed",
    )
    db = home.data_dir / "local_sync.db"
    with closing(SyncLedger(db)) as ledger:
        ledger.put_source(uncertain)

    status, report = client.post("/local/sync", {"plan_id": preview.get("plan_id")})
    assert status == 200 and report.get("added") == 1, report
    assert report.get("blocked") == report.get("unconfirmed") == 1 and report.get("failed") == []
    status, items = client.post("/v1/list", {"scope": scope})
    assert status == 200, items
    units = items.get("items", [])
    assert len(units) == 1
    assert units[0].get("segments")[0].get("content") == second
    with closing(SyncLedger(db, read_only=True)) as ledger:
        assert ledger.get_source(*uncertain.key) == uncertain


@pytest.mark.parametrize("sync_home", ["hermes"], indirect=True)
def test_sync_applies_approved_write_when_mirror_delete_becomes_unsafe(sync_home):
    home, token, source = sync_home
    grant = new_grant([str(source)], types={"fact"}, target_space=PROJECT, mirror_deletes=True)
    set_sync_grant(home, "hermes-sync", grant)
    client = ServiceClient(ensure_service(home, timeout=90), token)
    scope = {"org": ORG, "space": PROJECT}
    status, body = client.post(
        "/v1/create_space", {"spec": {**scope, "owner": {"org": ORG, "agent": "hermes-sync"}}},
    )
    assert status == 200, body
    status, initial = client.post("/local/sync", {"dry_run": True})
    assert status == 200 and initial["added"] == 1, initial
    status, seeded = client.post("/local/sync", {"plan_id": initial["plan_id"]})
    assert status == 200 and seeded["added"] == 1, seeded

    (source / "memories" / "MEMORY.md").write_text("- user likes tea\n", encoding="utf-8")
    status, preview = client.post("/local/sync", {"dry_run": True})
    assert status == 200 and preview["added"] == 1 and len(preview["deletes"]) == 1, preview
    other = SourceRow("dsh-sync", "other", "session_turn|s|0", PROJECT, "d", "op", state="writing")
    db = home.data_dir / "local_sync.db"
    with closing(SyncLedger(db)) as ledger:
        ledger.put_source(other)

    status, report = client.post("/local/sync", {"plan_id": preview["plan_id"]})
    assert status == 200 and report["added"] == 1 and not report["failed"], report
    assert report["deletion_deferred"] and not report["deletes"] and not report["unconfirmed"]
    status, items = client.post("/v1/list", {"scope": scope})
    assert status == 200, items
    assert {unit["segments"][0]["content"] for unit in items["items"]} == {
        "user prefers dark mode", "user likes tea",
    }
    with closing(SyncLedger(db)) as ledger:
        ledger.update_source_state(other, "ok")
    status, fresh = client.post("/local/sync", {"dry_run": True})
    assert status == 200 and fresh["added"] == 0 and fresh["deletes"] == preview["deletes"]


@pytest.mark.parametrize("sync_home", ["hermes", "dsh"], indirect=True)
def test_sync_cli_isolates_unconfirmed_turns_in_shared_space(sync_home, capsys):
    home, token, source = sync_home
    host = source.name
    install_id = f"{host}-sync"
    # One DSH turn has an unknown outcome under a previous grant. A second
    # turn on that install and a fact on another install must both be eligible.
    dsh = source.parent / "dsh"
    session = "sessions/project/session-1/session.v4.jsonl.zstd"
    if host == "dsh":
        events = []
        for text in ("do not resend", "user prefers dark mode"):
            events.extend((
                {"type": "user/message", "payload": {"source": "user", "text": text}},
                {"type": "assistant/message", "payload": {"text": "noted"}},
                {"type": "turn/end"},
            ))
        data = "\n".join(map(json.dumps, events)).encode()
        (dsh / session).parent.mkdir(parents=True)
        (dsh / session).write_bytes(zstandard.ZstdCompressor().compress(data))
    old = SourceRow(
        "dsh-sync", str(dsh.resolve()), f"session_turn|{session}|turn:0", PROJECT,
        "prior-digest", op_id="private-op", grant_id="previous-grant", state="unconfirmed",
    )
    db = home.data_dir / "local_sync.db"
    with closing(SyncLedger(db)) as ledger:
        ledger.put_source(old)

    client = ServiceClient(ensure_service(home, timeout=90), token)
    status, body = client.post(
        "/v1/create_space",
        {"spec": {"org": ORG, "space": PROJECT, "owner": {"org": ORG, "agent": install_id}}},
    )
    assert status == 200, body
    args = ["sync", "run", host, "--install", install_id, "--home", str(home.root)]
    blocked = int(host == "dsh")
    assert cli.main([*args, "--yes"]) == blocked
    preview, applied = map(json.loads, capsys.readouterr().out.splitlines())
    assert preview["plan_id"] and not applied["plan_id"]
    for report in (preview, applied):
        assert report["added"] == 1 and report["failed"] == []
        assert report["unconfirmed"] == report["blocked"] == blocked
        assert not report["truncated"] and not report["deletion_deferred"]
    status, items = client.post("/v1/list", {"scope": {"org": ORG, "space": PROJECT}})
    assert status == 200 and len(items["items"]) == 1, items
    unit = items["items"][0]
    assert "user prefers dark mode" in unit["segments"][0]["content"]
    assert unit["system_metadata"]["source_app"] == host
    assert cli.main([*args, "--dry-run"]) == 0
    repeat = json.loads(capsys.readouterr().out)
    assert (repeat["added"], repeat["skipped"], repeat["blocked"]) == (0, 1, blocked)
    status, detail = client.post("/local/sync/status", {})
    assert status == 200 and not detail["missing_from_source"], detail
    assert detail["other_install_unconfirmed"] is (host == "hermes")
    if host == "hermes":
        assert not detail["unconfirmed"] and "private-op" not in json.dumps(detail)
    else:
        assert [op["op"] for op in detail["unconfirmed"]] == ["private-op"]
        with closing(SyncLedger(db)) as ledger:
            ledger.put_source(SourceRow(
                install_id, old.root, "session_turn|old|turn:1", PROJECT, "old",
                op_id="second-op", state="writing",
            ))
    status, recovery = client.post("/local/sync/recover", {})
    assert status == 200, recovery
    expected = {"private-op", "second-op"} if host == "dsh" else set()
    assert set(recovery["unconfirmed"]) == expected
    with closing(SyncLedger(db, read_only=True)) as ledger:
        assert ledger.get_source(*old.key) == old


@pytest.mark.parametrize("sync_home", ["hermes"], indirect=True)
def test_mirror_keeps_unconfirmed_source_and_accepts_unrelated_writes(sync_home):
    home, token, source = sync_home
    content = "previous write with an unknown outcome"
    old = SourceRow(
        "hermes-sync", str(source.resolve()), f"fact|default:MEMORY|{normalized_digest(content)}",
        PROJECT, "old", op_id="old-op", grant_id="previous-grant", state="writing",
        refs=["previous-unit"],
    )
    db = home.data_dir / "local_sync.db"
    with closing(SyncLedger(db)) as ledger:
        ledger.put_source(old)
    client = ServiceClient(ensure_service(home, timeout=90), token)
    status, body = client.post(
        "/v1/create_space",
        {"spec": {"org": ORG, "space": PROJECT, "owner": {"org": ORG, "agent": old.install_id}}},
    )
    assert status == 200, body
    for action in ("add", "delete"):
        status, body = client.post("/local/sync/mirror", {"action": action, "content": content})
        assert status == 409 and body["conflict"] and "unconfirmed" in body["error"], body
    status, body = client.post("/local/sync/mirror", {"content": "a different fact"})
    assert status == 200 and len(body["unit_ids"]) == 1, body
    with closing(SyncLedger(db, read_only=True)) as ledger:
        assert ledger.get_source(*old.key) == old
        assert not ledger.pending_for_space(PROJECT)
