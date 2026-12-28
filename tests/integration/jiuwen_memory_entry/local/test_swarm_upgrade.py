# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Dedicated Local startup, first Swarm connection and authenticated Portal read."""

import json
from contextlib import closing
from pathlib import Path

import pytest
import yaml

from jiuwen_memory.common.audit.audit_impl.sqlite_audit_logger import SqliteAuditLogger
from jiuwen_memory.common.type_def import MemoryUnit, Scope, Segment
from jiuwen_memory.common.type_def.audit import AuditEvent
from jiuwen_memory.config.overlay_store import SQLiteOverlayStore
from jiuwen_memory.storage.markdown_impl import experience_blocks
from jiuwen_memory.storage.markdown_impl.local_markdown_store import LocalMarkdownStore
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.install import connect, select_install
from jiuwen_memory_entry.local.portal_agents import operator_url
from jiuwen_memory_entry.local.scan import HOST_HOME_VARIABLES
from jiuwen_memory_entry.local.swarm import SwarmLocalService
from tests.integration.jiuwen_memory_entry.local.test_portal_connections import Browser

pytestmark = pytest.mark.integration


def test_worker_merges_before_connect_and_uses_local_portal(tmp_path: Path, monkeypatch):
    tmp_path = tmp_path.resolve()
    home = MemoryHome(tmp_path / "memory/agent-memory")
    for name in HOST_HOME_VARIABLES:
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(home.root))
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    init_home(
        home,
        document_root=home.root / "documents",
        model=ModelSettings(use_hashing_embedder=True),
        swarm_managed=True,
    )
    config = yaml.safe_load(home.service_config.read_bytes())
    memory = config["memory_api"]
    memory["globals"]["vector_enabled"] = False
    memory["shadow_index"]["default"]["params"].pop("embedder", None)
    home.service_config.write_text(yaml.safe_dump(config), encoding="utf-8")
    (tmp_path / "config").mkdir()
    (tmp_path / "config/config.yaml").write_text("memory: {builtin: {jiuwen: {managed: true}}}")
    old = tmp_path / "profile/agent/memory/managed-http"
    old.mkdir(parents=True)
    for path, decision in ((home.data_dir / "audit.db", "deny"), (old / "audit.sqlite3", "allow")):
        with closing(SqliteAuditLogger(str(path))) as audit:
            audit.record(AuditEvent(action="authenticate", decision=decision))
    body = "AM022 historical profile before connect"
    (old / "USER.md").write_text("# Historical preference\n" + body, encoding="utf-8")
    lesson = MemoryUnit(
        id="lesson",
        scope=Scope(org="local"),
        segments=[Segment(content="Review logs\n- Check the timestamp")],
        system_metadata={"memory_type": "experience"},
    )
    LocalMarkdownStore(root=str(old)).write(lesson.scope, [lesson])
    portal = old / "memory/.shadow/portal-config.db"
    portal.parent.mkdir(parents=True, exist_ok=True)
    SQLiteOverlayStore(portal)
    original = portal.read_bytes()
    worker = SwarmLocalService(home)
    try:
        service = worker.start(timeout=45)
        result = connect(
            home,
            "jiuwenswarm",
            project="default",
            confirm=lambda _: True,
            write_host_config=False,
            repair_token=True,
        )
        assert result.state == "complete", result
        install = select_install(home, "jiuwenswarm")
        receipt = json.loads((home.root / "swarm-migration.json").read_bytes())
        assert receipt["target"]["user"] == install.actor.user
        assert not old.exists()
        assert (home.data_dir / "swarm-legacy-portal/portal-config.db").read_bytes() == original
        name = experience_blocks.DOCUMENT_PATH
        path = home.root / "documents" / name
        lessons = experience_blocks.read_document(name, path, path.read_text(encoding="utf-8"))
        assert lessons[lesson.id].content == lesson.content
        assert lessons[lesson.id].scope == Scope(org="local", space=install.project)
        browser = Browser(f"http://127.0.0.1:{service.port}")
        browser.bootstrap(
            operator_url(home, target_install_id=result.install_id, agent="main_agent")
        )
        status, page = browser.post("/v1/list", {"extensions": {"personal": {}}})
        assert status == 200 and body in str(page), page
    finally:
        worker.close()
