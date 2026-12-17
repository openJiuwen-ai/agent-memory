"""Sync HTTP endpoints: preview, frozen plan execute, status, revoke cleanup."""

from __future__ import annotations

import json
import os
import signal
import time

import pytest
import yaml

from jiuwen_memory.api import LocalTokenStore, Role, Scope, issue_token, token_digest
from jiuwen_memory_entry.local.client import ServiceClient
from jiuwen_memory_entry.local.discovery import ensure_service, live_discovery
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.locks import file_lock
from jiuwen_memory_entry.local.sync.grant import new_grant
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
def _sync_home(tmp_path):
    home = MemoryHome(tmp_path / "home")
    init_home(home, document_root=tmp_path / "docs", model=MODEL)
    _local_only(home.service_config)
    source = tmp_path / "codex"
    (source / "memories").mkdir(parents=True)
    (source / "memories" / "MEMORY.md").write_text(
        "# Facts\n\n- user prefers dark mode\n", encoding="utf-8"
    )
    install_id = "codex-sync"
    token = issue_token()
    directory = home.installs_dir / install_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "token").write_text(token + "\n", encoding="utf-8")
    grant = new_grant([str(source)], types={"fact"}, target_space=PROJECT)
    (directory / "install.json").write_text(
        json.dumps(
            {
                "install_id": install_id,
                "host": "codex",
                "connector_id": install_id,
                "actor": {
                    "org": ORG, "space": "", "user": "",
                    "agent": "codex-sync", "session": "",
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
            Scope(org=ORG, agent="codex-sync"), Role.ADMIN,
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
