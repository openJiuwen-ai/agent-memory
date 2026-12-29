"""Real local service onboarding without another connected administrator."""

from __future__ import annotations

import json
import os
import signal

import pytest
import yaml

from jiuwen_memory_entry.local import discovery as discovery_module
from jiuwen_memory_entry.local.client import ServiceClient
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.install import connect, disconnect
from jiuwen_memory_entry.local.locks import file_lock

pytestmark = pytest.mark.integration

MODEL = ModelSettings(llm_base_url="https://api.deepseek.com", llm_model="m")
ORG = "local"
SPACE = "default"


def _local_only(path) -> None:
    settings = yaml.safe_load(path.read_text(encoding="utf-8"))
    api = settings["memory_api"]
    # These tests exercise installation and authorization, not file watching or consolidation.
    api["globals"].update(watch_document=False, memory_consolidation={"enabled": False})
    api["tokenizer"] = {"default": {"target": "whitespace"}}
    api["shadow_index"]["default"]["params"]["tokenizer"] = "default"
    api["llm"] = {"default": "echo"}
    api["embedder"] = {
        "default": {
            "target": "hashing",
            "params": {"tokenizer": "default", "embedder_dim": 64},
        }
    }
    api["extractor"] = {
        "default": {"target": "keyword", "params": {"tokenizer": "default"}}
    }
    api["reranker"] = {
        "default": {"target": "overlap", "params": {"tokenizer": "default"}}
    }
    path.write_text(yaml.safe_dump(settings, sort_keys=False), encoding="utf-8")


def _stop(home: MemoryHome) -> None:
    discovery = discovery_module.read_discovery(home)
    if discovery is None:
        return
    if discovery_module.live_discovery(home) == discovery:
        try:
            os.kill(discovery.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    # On Windows SIGTERM can leave service.json behind. The lock is released on exit.
    with file_lock(home.run_dir / "local-server.lock", timeout=30):
        discovery_module.clear_discovery(home, nonce=discovery.instance_nonce)


def _token(home: MemoryHome, install_id: str) -> str:
    return (home.installs_dir / install_id / "token").read_text(encoding="utf-8").strip()


def _actor(home: MemoryHome, install_id: str) -> str:
    data = json.loads(
        (home.installs_dir / install_id / "install.json").read_text(encoding="utf-8")
    )
    return str(data["actor"]["agent"])


def test_local_service_reuses_port_after_restart(tmp_path, request):
    home = MemoryHome(tmp_path / "home")
    init_home(home, document_root=tmp_path / "docs", model=MODEL)
    _local_only(home.service_config)
    request.addfinalizer(lambda: _stop(home))

    first = discovery_module.ensure_service(home, timeout=180, allow_start=True)
    _stop(home)
    with pytest.raises(discovery_module.ServiceUnavailable):
        discovery_module.ensure_service(home)
    second = discovery_module.ensure_service(home, timeout=180, allow_start=True)

    assert second.port == first.port


def test_new_harness_joins_and_reconnects_without_another_connection(
    tmp_path, monkeypatch, request
):
    home = MemoryHome(tmp_path / "home")
    init_home(home, document_root=tmp_path / "docs", model=MODEL)
    _local_only(home.service_config)
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path / "hermes"))
    request.addfinalizer(lambda: _stop(home))

    discovery_module.ensure_service(home, timeout=180, allow_start=True)
    codex = connect(home, "codex", hooks=False, confirm=lambda _text: True)
    assert codex.state == "complete", codex.message
    codex_actor = _actor(home, codex.install_id)

    discovery = discovery_module.ensure_service(home, timeout=180)
    status, _body = ServiceClient(discovery, "").post(
        "/local/ensure-membership",
        {
            "secret_id": "a" * 32,
            "secret": "not-issued",
            "org": ORG,
            "space": SPACE,
            "member": {"scope": {"org": ORG, "agent": "forged"}},
        },
    )
    assert status == 403
    owner = ServiceClient(discovery, _token(home, codex.install_id))
    status, space = owner.post("/v1/get_space", {"org": ORG, "space": SPACE})
    assert status == 200, space
    assert [item["agent"] for item in space["owners"]] == [codex_actor]

    disconnect(home, codex.install_id)
    hermes = connect(home, "hermes", hooks=False, confirm=lambda _text: True)
    assert hermes.state == "complete", hermes.message
    assert hermes.install_id != codex.install_id
    hermes_client = ServiceClient(discovery, _token(home, hermes.install_id))
    status, body = hermes_client.post("/v1/get_space", {"org": ORG, "space": SPACE})
    assert status == 200, body

    codex_reconnected = connect(home, "codex", hooks=False, confirm=lambda _text: True)
    assert codex_reconnected.state == "complete", codex_reconnected.message
    assert codex_reconnected.install_id == codex.install_id
    owner = ServiceClient(discovery, _token(home, codex.install_id))
    status, body = owner.post(
        "/v1/list_space_members", {"org": ORG, "space": SPACE}
    )
    assert status == 200, body
    members = body["members"] if isinstance(body, dict) else body
    roles = {
        item["scope"]["agent"]: (
            item["content_role"],
            item["governance_role"],
        )
        for item in members
    }
    hermes_actor = _actor(home, hermes.install_id)
    assert roles[hermes_actor] == ("contributor", "none")
    assert roles[codex_actor] == ("editor", "owner")

    old_hermes_token = _token(home, hermes.install_id)
    disconnect(home, hermes.install_id)
    hermes_reconnected = connect(
        home, "hermes", hooks=False, confirm=lambda _text: True
    )
    assert hermes_reconnected.state == "complete", hermes_reconnected.message
    assert hermes_reconnected.install_id == hermes.install_id
    new_hermes_token = _token(home, hermes.install_id)
    assert new_hermes_token != old_hermes_token
    status, _body = ServiceClient(discovery, old_hermes_token).post(
        "/v1/get_space", {"org": ORG, "space": SPACE}
    )
    assert status == 401
    status, body = ServiceClient(discovery, new_hermes_token).post(
        "/v1/get_space", {"org": ORG, "space": SPACE}
    )
    assert status == 200, body
