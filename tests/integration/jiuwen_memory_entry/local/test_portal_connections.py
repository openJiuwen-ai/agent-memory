"""Use the real operator CLI, browser cookie, resident service and isolated host writers."""

from __future__ import annotations

import asyncio
import dataclasses
import io
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import asdict, dataclass, replace
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urljoin, urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from uuid import uuid4

# isort: split
import tomllib

import pytest
import yaml
import zstandard

from jiuwen_memory.api import (
    SHARED_PROJECT_SEARCH_HEADER,
    LocalTokenStore,
    Role,
    Scope,
    issue_token,
    token_digest,
)
from jiuwen_memory_entry.local import cli
from jiuwen_memory_entry.local import install as local_install
from jiuwen_memory_entry.local.client import ServiceClient
from jiuwen_memory_entry.local.discovery import ServiceUnavailable, live_discovery, service_env
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    Installation,
    InstanceRef,
    _load_install,
    _update_record,
    _write_record,
    disconnect,
    step_connector,
    step_install_id,
    step_token,
)
from jiuwen_memory_entry.local.portal_agents import operator_url
from jiuwen_memory_entry.local.portal_catalog import save_snapshot, scan_snapshot
from jiuwen_memory_entry.local.scan import (
    HOST_HOME_VARIABLES,
    SCAN_INTERVAL,
    ScanGrant,
    instance_key,
    load_scan_grant,
    probe_all,
    record_scan_start,
    save_scan_grant,
)
from jiuwen_memory_entry.local.sync.grant import new_grant
from jiuwen_memory_entry.local.turns import TurnKey, TurnStore, scene_route
from tests.integration.jiuwen_memory_entry.local import portal_server
from tests.integration.jiuwen_memory_entry.local.fixtures import start_pair
from tests.integration.jiuwen_memory_entry.local.test_sync_endpoints import _local_only
from tests.integration.portal.test_document_portal import (
    document_config,
    memory_content,
    personal_list,
    personal_search,
)

pytestmark = pytest.mark.integration

_WORKFLOW_SERVER = [sys.executable, "-m", portal_server.__name__]


@pytest.fixture(autouse=True)
def isolated_agent_path(tmp_path, monkeypatch):
    # Parent, resident service and scan worker all use the same temporary launchers.
    monkeypatch.setenv("PATH", str(tmp_path))
    prefix = f"JiuwenMemoryTest-{uuid4()}"
    monkeypatch.setenv("JIUWEN_TEST_INSTALL_PREFIX", prefix)
    with portal_server.isolated_launchers():
        yield
    if os.name == "nt":
        import winreg

        for host in ("dsh", "workbuddy", "codebuddy"):
            key = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\{prefix}-{host}"
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
            except FileNotFoundError:
                pass


def agent_launcher(tmp_path, host):
    launcher = tmp_path / (f"{host}.cmd" if os.name == "nt" else host)
    launcher.write_text(
        "@echo off\nexit /b 0\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n",
        encoding="utf-8",
    )
    launcher.chmod(0o700)
    products = {"dsh": "DeepSeek Harness", "workbuddy": "WorkBuddy", "codebuddy": "CodeBuddy"}
    if os.name == "nt" and host in products:
        import winreg

        product = products[host]
        directory = tmp_path / "programs" / host
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{product}.exe").write_bytes(b"test-only desktop installation evidence")
        if host != "dsh":
            manifest = directory / "resources/app.asar.unpacked/cli/product.json"
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(json.dumps({"dataFolderName": f".{host}"}), encoding="utf-8")
        prefix = os.environ["JIUWEN_TEST_INSTALL_PREFIX"]
        key = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\{prefix}-{host}"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as registration:
            winreg.SetValueEx(registration, "DisplayName", 0, winreg.REG_SZ, product)
            winreg.SetValueEx(registration, "InstallLocation", 0, winreg.REG_SZ, str(directory))
    return launcher


def _exclude_desktop_apps(tmp_path, *, allow_dsh=False):
    # Installed desktop apps can otherwise be detected even with an isolated PATH.
    # A file at the test home makes it ineligible for first-launch auto-connect.
    for name in ("JIUWEN_WORKBUDDY_HOME", "JIUWEN_CODEBUDDY_HOME"):
        (tmp_path / name).touch()
    if not allow_dsh:
        (tmp_path / "JIUWEN_DSH_HOME").touch()


def _prepare_home(tmp_path, monkeypatch, *, prefix=""):
    home = MemoryHome(tmp_path / f"{prefix}memory")
    monkeypatch.setenv("JIUWEN_MACOS_APP_SCAN", "0")
    for variable in HOST_HOME_VARIABLES:
        monkeypatch.setenv(variable, str(tmp_path / variable))
    monkeypatch.setenv("JIUWEN_WORKBUDDY_PROJECTS", str(tmp_path / "workbuddy-project"))
    # Use the running Python by absolute path. No DSH CLI is installed in this fixture.
    monkeypatch.setenv("PATH", str(tmp_path))
    init_home(
        home,
        document_root=tmp_path / f"{prefix}documents",
        model=ModelSettings(
            llm_base_url="http://127.0.0.1:1/v1",
            llm_model="offline",
            embedder_base_url="http://127.0.0.1:1/v1",
            embedder_model="offline",
        ),
    )
    _local_only(home.service_config)
    return home


@pytest.fixture(name="service_home")
def _service_home(tmp_path, monkeypatch):
    return _prepare_home(tmp_path, monkeypatch)


@contextmanager
def _local_service(tmp_path, monkeypatch, *, prefix=""):
    home = _prepare_home(tmp_path, monkeypatch, prefix=prefix)
    with _run_workflow(home, tmp_path / f"{prefix}resident.log", monkeypatch) as value:
        yield value


@pytest.fixture
def service(service_home, tmp_path):
    with running_service(service_home, tmp_path / "resident.log") as discovery:
        yield service_home, discovery


@pytest.fixture(name="workflow_service")
def _workflow_service(service_home, tmp_path, monkeypatch):
    with _run_workflow(service_home, tmp_path / "resident.log", monkeypatch) as value:
        yield value


def _configure_workflow(service_home, monkeypatch):
    # CLI setup uses the same launch checks as the server's connect/enable worker.
    monkeypatch.setattr(local_install, "check_bridge", portal_server.check_launch)
    # Repeated connector reloads do not need a document watcher or a Dreaming scheduler.
    settings = yaml.safe_load(service_home.service_config.read_text(encoding="utf-8"))
    settings["memory_api"]["globals"].update(
        watch_document=False, memory_consolidation={"enabled": False},
    )
    service_home.service_config.write_text(yaml.safe_dump(settings), encoding="utf-8")


@pytest.fixture
def portal_service(service_home, monkeypatch):
    # Keep workflow_service for tests of process environment, isolation and restart.
    _configure_workflow(service_home, monkeypatch)
    with portal_server.embedded_workflow(service_home) as discovery:
        yield service_home, discovery


@contextmanager
def _run_workflow(service_home, log, monkeypatch):
    _configure_workflow(service_home, monkeypatch)
    command = [*_WORKFLOW_SERVER, "local", str(service_home.root)]
    with running_service(service_home, log, command=command) as discovery:
        yield service_home, discovery


@contextmanager
def running_service(home, log, *, command=None):
    with log.open("wb") as output:
        process = subprocess.Popen(
            command or [sys.executable, "-m", "jiuwen_memory_entry.local.service", str(home.root)],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            deadline = time.monotonic() + 60
            discovery = live_discovery(home)
            while discovery is None:
                if process.poll() is not None or time.monotonic() >= deadline:
                    pytest.fail(log.read_text(encoding="utf-8", errors="replace")[-2000:])
                time.sleep(0.1)
                discovery = live_discovery(home)
            yield discovery
        finally:
            _stop_process(process)


def _stop_process(process):
    process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


@pytest.mark.parametrize("frozen", [False, True], ids=["source", "frozen"])
def test_service_releases_host_directory_while_serving(tmp_path, monkeypatch, frozen):
    home = MemoryHome(tmp_path / "memory")
    host = tmp_path / ".jiuwenswarm"
    host.mkdir()
    for variable in HOST_HOME_VARIABLES:
        monkeypatch.setenv(variable, str(tmp_path / variable))
    monkeypatch.setenv("PATH", str(tmp_path))
    init_home(
        home, document_root=tmp_path / "documents",
        model=ModelSettings(llm_base_url="http://127.0.0.1:1/v1", llm_model="offline"),
    )
    _local_only(home.service_config)
    # Keep dependencies on PYTHONPATH but require the source launcher's workers
    # to find the package themselves after leaving the original working directory.
    source = Path(__file__).resolve().parents[4]
    paths = os.getenv("PYTHONPATH", "").split(os.pathsep)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(
        p for p in paths if p and Path(p).resolve() != source
    ))
    (home.root / "jiuwen_memory_entry.py").write_text(
        "raise RuntimeError('imported from writable data directory')", encoding="utf-8"
    )
    # Mirror the launcher's chdir and -m dispatch, then run the real service.
    bootstrap = (
        "import os, runpy, sys\n"
        "if os.name == 'nt': import pywintypes\n"
        "sys.path[0] = sys.argv.pop(1)\n"
        "os.chdir(sys.argv.pop(1))\n"
        "if sys.argv.pop(1) == 'frozen': sys.frozen = True\n"
        "runpy.run_module('jiuwen_memory_entry.local.service', run_name='__main__')"
    )
    mode = "frozen" if frozen else "source"
    relative_home = os.path.relpath(home.root, host)
    command = [sys.executable, "-c", bootstrap, str(source), str(host), mode, relative_home]
    with running_service(home, tmp_path / "service.log", command=command) as discovery:
        cwd = Path(f"/proc/{discovery.pid}/cwd")
        if cwd.exists():
            assert cwd.samefile(home.root), "service did not enter the memory home"
        renamed = host.rename(tmp_path / "swarm.bak")
        renamed.rmdir()
        assert live_discovery(home) == discovery, "service changed after releasing host cwd"
        browser = Browser(f"http://127.0.0.1:{discovery.port}")
        browser.bootstrap(operator_url(home))
        status, result = browser.call("list", personal_list())
        assert status == 200, result
        if not frozen:
            browser.perform("scan")
        assert not host.exists(), "Portal access recreated the host directory"


def test_service_scan_worker_runs_from_memory_home(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local import service as service_module

    host = tmp_path / "starter"
    host.mkdir()
    home = MemoryHome(tmp_path / "memory")
    init_home(home, document_root=tmp_path / "docs", model=ModelSettings())
    monkeypatch.chdir(host)
    child = home.enter_background_directory()
    host.rmdir()
    (child.root / "jiuwen_memory_entry.py").write_text(
        "raise RuntimeError('loaded a module from the data directory')", encoding="utf-8"
    )
    # Start the scheduled worker without granting it access to any real clients.
    monkeypatch.setattr(service_module, "load_scan_grant", lambda _: ScanGrant(allowed=True))
    launch = subprocess.Popen
    workers = []

    def capture_worker(*args, **kwargs):
        worker = launch(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(subprocess, "Popen", capture_worker)
    resident = service_module.LocalService(child)
    try:
        assert resident.scan_tick(time.time()), "scheduled scan did not start"
        (process,) = workers
        code = process.wait(timeout=60)
    finally:
        for worker in workers:
            if worker.poll() is None:
                _stop_process(worker)
    log = (child.data_dir / "scan.log").read_text(encoding="utf-8", errors="replace")
    assert code == 0 and "scan is not allowed" in log, log
    assert not host.exists(), "background worker recreated the original working directory"


def _write_skill_draft(home, name, project="default", *, tools=None):
    from jiuwen_memory.common.type_def import MemoryUnit, Segment
    from jiuwen_memory.construction.abstractor_impl.skill_abstractor import (
        _GeneratedSkill,
        _render_skill_md,
    )
    from jiuwen_memory.construction.index_builder_impl.skill_file_output import SkillFileOutput

    content = _render_skill_md(
        _GeneratedSkill(description="校验 CSV", tools=tools or [], steps=["核对列名"]), name,
    )
    writer = SkillFileOutput(str(home.data_dir / "skills"), drafts_only=True)
    writer.write(MemoryUnit(
        id=name, scope=Scope(org="local", space=project), tags=["draft"],
        segments=[Segment(content=content)], system_metadata={"skill_name": name},
    ))
    return content


def _register_swarm(home, actor):
    target = Installation(
        f"jiuwenswarm-{actor.user}", "jiuwenswarm", actor.user, actor, "default",
        state=STATE_CONNECTED,
    )
    _write_record(home, target)
    token = step_token(home, target)
    step_connector(home, target)
    return target, token


def _swarm_portal(home, discovery, target):
    browser = Browser(f"http://127.0.0.1:{discovery.port}")
    browser.bootstrap(operator_url(home, target_install_id=target.install_id, agent="jiuwenswarm"))
    return browser


def test_portal_experience_consolidation_is_separate_and_space_bound(service, tmp_path):
    from base64 import b64decode
    from io import BytesIO
    from zipfile import ZipFile

    from jiuwen_memory.control.engine_impl.dreaming_registry import DreamingRegistry
    from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore

    home, discovery = service
    reader = Scope(org="local", user="experience-viewer")
    give_test_clients_membership(home, discovery, reader=reader, reader_role="viewer")

    source, _ = _register_swarm(home, reader)
    owner, token = _register_swarm(home, Scope(org="local", user="fixture-owner"))
    client = ServiceClient(discovery, token)
    client.reload()
    _wait_for_service(client, {"org": "local", "space": "default"})
    viewer = _swarm_portal(home, discovery, source)
    # This space reserves direct experience listing and consolidation for editors.
    assert viewer.call("experience_list", {})[0] == 403
    assert viewer.call("experience_consolidate", {})[0] == 403
    assert viewer.call("experience_activity", {})[0] == 403

    browser = _swarm_portal(home, discovery, owner)
    status, data = browser.call("experience_list", {})
    assert status == 200, data
    assert data["dreaming"] == {"status": "idle"}
    assert data["can_view_skills"]
    assert browser.call("experience_skills", {})[1]["items"] == []
    _write_skill_draft(home, "hidden", "elsewhere")
    _write_skill_draft(home, "csv-check", "elsewhere", tools=["private-tool"])
    content = _write_skill_draft(home, "csv-check")
    assert viewer.call("experience_skills", {})[0] == 403
    assert viewer.call("experience_skill", {"name": "csv-check"})[0] == 403
    assert viewer.call("experience_skill_install", {
        "name": "csv-check", "targets": ["codex-test"], "revision": "stale",
    })[0] == 403
    assert browser.call("experience_skill", {"name": "hidden"})[0] == 404
    assert browser.call("experience_skill", {"name": "../csv-check"})[0] == 400
    listing = browser.call("experience_skills", {"query": "校验", "days": 7})[1]
    assert listing["count"] == 1
    status, page = browser.call("experience_skills", {"days": 30, "offset": 1})
    assert status == 200 and page == {"count": 1, "items": []}
    for bad_days in (True, "7", -1, 8):
        assert browser.call("experience_skills", {"days": bad_days})[0] == 400
    assert [row["name"] for row in listing["items"]] == ["csv-check"]
    assert set(listing["items"][0]) == {"name", "description", "created_at"}
    skill = browser.call("experience_skill", {"name": "csv-check"})[1]
    assert skill["content"] == content
    assert skill["install_targets"] == []
    assert browser.call("experience_skill_install", {
        "name": "hidden", "revision": skill["revision"], "targets": ["codex-test"],
    })[0] == 404
    ordinary = Browser(browser.base)
    code, grant = client.post("/portal/api/launch", {"experience_space": "default"})
    assert code == 200
    ordinary.bootstrap(grant["portal_url"])
    code, preview = ordinary.call("experience_skill", {"name": "csv-check"})
    assert code == 200 and "install_targets" not in preview
    assert ordinary.call("experience_skill_install", {
        "name": "csv-check", "revision": skill["revision"], "targets": ["codex-test"],
    })[0] == 403
    with ZipFile(BytesIO(b64decode(skill["zip"]))) as archive:
        assert archive.namelist() == ["csv-check/SKILL.md"]
        assert archive.read("csv-check/SKILL.md").decode() == content
    for verb in ("experience_activity", "experience_consolidate"):
        assert browser.call(verb, {"space": "another-project"})[0] == 400
        assert browser.call(verb, {"skill": True})[0] == 400
    status, job = browser.call("experience_consolidate", {})
    assert status == 200, job
    deadline = time.monotonic() + 5
    while job["status"] in {"pending", "running"} and time.monotonic() < deadline:
        status, job = browser.call("experience_activity", {})
        assert status == 200, job
    assert job["status"] == "succeeded" and not job["automatic"], job
    assert job["participating"] == job["merged"] == job["retired"] == 0
    assert browser.call("experience_list", {})[1]["dreaming"] == job
    status, personal = browser.call("dreaming_activity", {})
    assert status == 200 and not personal.get("completed"), personal

    database = tmp_path / "documents" / "memory" / ".shadow" / "memory-dreaming.db"
    assert database.is_file()
    with closing(SQLiteKVStore(str(database))) as store:
        schedules = DreamingRegistry(store).load_all()
    experience = [e for e in schedules if e.mode == "experience_consolidate"]
    assert len(experience) == 1
    assert experience[0].scope == Scope(org="local", space="default")
    assert experience[0].interval == 86_400
    assert any(e.mode == "memory_consolidate" and e.interval == 14_400 for e in schedules)


def test_install_reviewed_skill_to_connected_hosts(workflow_service, tmp_path):
    from jiuwen_memory_entry.local.scan import _installs

    home, discovery = workflow_service
    roots = {}
    for host in ("codex", "hermes", "dsh", "workbuddy"):
        agent_launcher(tmp_path, host)
        root = tmp_path / f"JIUWEN_{host.upper()}_HOME"
        root.mkdir()
        roots[host] = root
        if host == "dsh":
            for profile in ("desktop", "web"):
                (root / "profiles" / profile).mkdir(parents=True)
        elif host == "hermes":
            (root / "config.yaml").write_text("model: offline\n", encoding="utf-8")
        else:
            filename = "auth.json" if host == "codex" else "settings.json"
            (root / filename).write_text("{}", encoding="utf-8")
    give_test_clients_membership(home, discovery)
    # Use the regular bridge and skill writers without five unrelated runtime reloads.
    for installation in _installs(home):
        if installation.host in roots:
            step_token(home, installation)
            local_install.step_hosts(home, replace(installation, hooks=False))
            _update_record(
                home, installation, state=STATE_CONNECTED, hooks=False,
                mcp_check=local_install.VERIFIED,
            )
    owner, _ = _register_swarm(home, Scope(org="local", user="fixture-owner"))
    browser = _swarm_portal(home, discovery, owner)
    cards = browser.perform("scan")
    assert all(cards["dsh", profile]["status"] == "connected" for profile in ("desktop", "web"))
    name = "csv-check"
    content = _write_skill_draft(home, name, tools=["python"])
    code, skill = browser.call("experience_skill", {"name": name})
    assert code == 200, skill
    targets = {row["host"]: row["target"] for row in skill["install_targets"]}
    assert targets.keys() == roots.keys() and len(skill["install_targets"]) == 4, cards
    assert {row["install_status"] for row in skill["install_targets"]} == {"available"}
    data = {"name": name, "revision": skill["revision"], "targets": list(targets.values())}
    verb = "experience_skill_install"
    for forged in ({"path": "elsewhere"}, {"content": "changed"}, {"targets": ["../host"]},
                   {"targets": []}, {"targets": [targets["hermes"]] * 2}):
        assert browser.call(verb, {**data, **forged})[0] == 400
    draft, = (home.data_dir / "skills" / "distilled").glob(f"*/{name}/SKILL.md")
    original = draft.read_text(encoding="utf-8")
    draft.write_text(original.replace("tools:", "hooks: {}\ntools:", 1), encoding="utf-8")
    assert browser.call(verb, data)[0] == 409
    code, changed = browser.call("experience_skill", {"name": name})
    assert code == 200 and changed["revision"] != skill["revision"]
    assert browser.call(verb, {**data, "revision": changed["revision"]})[0] == 400
    draft.write_text(original, encoding="utf-8")
    paths = {host: root / "skills" / name / "SKILL.md" for host, root in roots.items()}
    assert not any(p.exists() for p in paths.values())
    code, result = browser.call(verb, data)
    assert code == 200 and result["results"] == dict.fromkeys(data["targets"], "installed"), result
    for path in paths.values():
        assert path.read_bytes() == content.encode()
        assert list(path.parent.iterdir()) == [path]
    code, installed = browser.call("experience_skill", {"name": name})
    assert code == 200 and len(installed["install_targets"]) == 4
    assert {row["install_status"] for row in installed["install_targets"]} == {"already_installed"}
    paths["hermes"].write_text("local edits", encoding="utf-8")
    _, reopened = browser.call("experience_skill", {"name": name})
    states = {row["host"]: row["install_status"] for row in reopened["install_targets"]}
    assert states == {**dict.fromkeys(roots, "already_installed"), "hermes": "conflict"}
    browser.perform("disconnect", target=targets["codex"])
    code, result = browser.call(verb, data)
    assert code == 200 and result["results"] == {
        targets["codex"]: "unavailable", targets["hermes"]: "conflict",
        targets["workbuddy"]: "already_installed", targets["dsh"]: "already_installed",
    }, result
    assert paths["codex"].read_bytes() == content.encode()
    assert paths["hermes"].read_bytes() == b"local edits"


def test_operator_portal_manages_memories_from_all_agents(service):
    home, discovery = service
    identities = (
        Scope(org="local", space="default", agent="test-agent-one"),
        Scope(org="local", space="project-two", user="test-user-two"),
    )
    markers = ("operator view agent memory", "operator view user memory")
    units = []
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    try:
        for index, (scope, marker) in enumerate(zip(identities, markers, strict=True)):
            token = issue_token()
            store.register(
                f"operator-view-reader-{index}", token_digest(token), scope, Role.USER,
                allow_scope=True,
            )
            status, result = ServiceClient(discovery, token).post(
                "/v1/add", {"content": marker, "scope": asdict(scope)},
            )
            assert status == 200, result
            units.append(result[0])
        foreign_scope = Scope(org="foreign", user="outsider")
        foreign_token = issue_token()
        store.register(
            "operator-view-foreign", token_digest(foreign_token), foreign_scope, Role.USER,
            allow_scope=True,
        )
        status, result = ServiceClient(discovery, foreign_token).post(
            "/v1/add", {"content": "outside operator organization", "scope": asdict(foreign_scope)},
        )
        assert status == 200, result
        foreign_unit = result[0]
    finally:
        store.close()

    browser = Browser(f"http://127.0.0.1:{discovery.port}")
    browser.bootstrap(operator_url(home))
    operator_token = (
        home.run_dir / "portal-operator" / "token"
    ).read_text(encoding="utf-8").strip()
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    try:
        principal = store.principal_for_install("portal-operator")
        assert principal is not None and principal.role is Role.USER
    finally:
        store.close()
    status, denied = ServiceClient(discovery, operator_token).post(
        "/v1/create_space", {"spec": {"org": "local", "space": "operator-escalation"}},
    )
    assert status == 403, denied

    status, page = browser.call("list", personal_list())
    assert status == 200, page
    assert page["count"] == 2, page
    assert {memory_content(unit) for unit in page["items"]} == set(markers)
    assert {tuple(agent) for agent in page["agents"]} == {("", ""), ("test-agent-one", "")}

    status, found = browser.call("search", personal_search("operator view agent memory"))
    assert status == 200 and found["items"], found
    hit = found["items"][0]
    # Personal search hits expose the owning scope at top level; item is the retrieval payload.
    assert hit["scope"]["agent"] == "test-agent-one"

    status, detail = browser.call(
        "get", {"scope": asdict(identities[0]), "unit_id": units[0]["id"]},
    )
    assert status == 200, detail
    assert memory_content(detail) == markers[0]

    status, updated = browser.call("update", {
        "scope": asdict(identities[0]),
        "unit_id": units[0]["id"],
        "patch": {"content": "operator updated agent memory"},
    })
    assert status == 200, updated
    assert memory_content(updated) == "operator updated agent memory"
    assert updated["scope"] == asdict(identities[0])

    status, denied_batch = browser.call("batch_update", {
        "selector": {
            "scope": asdict(identities[0]),
            "unit_ids": [updated["id"]],
        },
        "patches": [{"tags": [], "mode": "overwrite"}],
    })
    assert status == 403, denied_batch

    status, forgotten = browser.call("delete", {
        "selector": {
            "scope": asdict(identities[1]),
            "unit_ids": [units[1]["id"]],
            "mode": "forget",
        },
    })
    assert status == 200, forgotten
    assert forgotten == [units[1]["id"]]

    status, denied = browser.call("update", {
        "scope": asdict(foreign_scope),
        "unit_id": foreign_unit["id"],
        "patch": {"content": "cross-organization update"},
    })
    assert status == 403, denied

    status, page = browser.call("list", personal_list())
    assert status == 200, page
    assert page["count"] == 1
    assert memory_content(page["items"][0]) == "operator updated agent memory"


def test_portal_set_launcher_rescans_without_authorizing_background(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    with _local_service(tmp_path, monkeypatch, prefix="launcher-") as service:
        home, discovery = service
        codex = Path(os.environ["JIUWEN_CODEX_HOME"])
        codex.mkdir()
        (codex / "config.toml").write_text("", encoding="utf-8")
        browser = Browser(f"http://127.0.0.1:{discovery.port}")
        browser.bootstrap(operator_url(home))

        scanned = browser.perform("scan")
        codex_card = scanned[("codex", "")]
        assert codex_card["status"] == "not_ready"
        assert codex_card["launcher_supported"] is True

        launcher = Path(os.environ["PATH"]) / "manual" / "codex"
        launcher.parent.mkdir()
        launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        launcher.chmod(0o755)
        result = browser.perform(
            "set_launcher",
            target=codex_card["instance_target"],
            path=str(launcher),
        )

        assert result[("codex", "")]["status"] == "available"
        grant = load_scan_grant(home)
        assert grant.allowed is False
        assert grant.launcher_overrides == {
            instance_key("codex", {"config_root": str(codex.resolve())}): str(launcher)
        }


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink loop")
def test_portal_rejects_launcher_symlink_loop_as_validation_error(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    with _local_service(tmp_path, monkeypatch, prefix="launcher-loop-") as (
        home, discovery,
    ):
        codex = Path(os.environ["JIUWEN_CODEX_HOME"])
        codex.mkdir()
        (codex / "config.toml").write_text("", encoding="utf-8")
        browser = Browser(f"http://127.0.0.1:{discovery.port}")
        browser.bootstrap(operator_url(home))
        card = browser.perform("scan")[("codex", "")]
        assert card["status"] == "not_ready"
        directory = tmp_path / "launcher-loop"
        directory.mkdir()
        first = directory / "codex"
        second = directory / "codex-other"
        first.symlink_to(second)
        second.symlink_to(first)

        status, error = browser.call("agent_connections", {
            "action": "set_launcher",
            "target": card["instance_target"],
            "path": str(first),
        })

        assert status == 400, error
        assert not (home.root / "scan.json").exists()
        assert browser.call("agent_connections", {"action": "status"})[0] == 200


def test_existing_dsh_connection_can_rebind_launcher_after_narrow_path_restart(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("HOME", str(tmp_path))
    home = _prepare_home(tmp_path, monkeypatch, prefix="existing-launcher-")
    launcher = agent_launcher(tmp_path, "dsh")
    web = Path(os.environ["JIUWEN_DSH_HOME"]) / "profiles" / "web"
    web.mkdir(parents=True)
    (web / "cordis.yml").write_text("[]\n", encoding="utf-8")

    with _run_workflow(
        home, tmp_path / "existing-launcher-first.log", monkeypatch,
    ) as (home, discovery):
        browser = Browser(f"http://127.0.0.1:{discovery.port}")
        browser.bootstrap(operator_url(home))
        old_target = browser.perform("scan")[("dsh", "web")]["target"]
        connected = browser.perform("connect", target=old_target)
        assert connected[("dsh", "web")]["status"] == "connected"
        launcher.unlink()
        save_snapshot(
            home,
            scan_snapshot(probe_all(ScanGrant(allowed=True))),
        )

    with _run_workflow(
        home, tmp_path / "existing-launcher-second.log", monkeypatch,
    ) as (home, discovery):
        browser = Browser(f"http://127.0.0.1:{discovery.port}")
        browser.bootstrap(operator_url(home))
        historical = next(
            card for card in browser.agents()["clients"]
            if card["host"] == "dsh" and card["variant"] == "web"
        )
        assert historical["status"] == "unverified"
        assert "instance_target" not in historical
        launcher = tmp_path / "manual-launcher" / "dsh"
        launcher.parent.mkdir()
        launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        launcher.chmod(0o755)
        state_path = home.root / "scan.json"
        before = state_path.read_bytes() if state_path.is_file() else None

        status, error = browser.call("agent_connections", {
            "action": "set_launcher",
            "target": old_target,
            "path": str(launcher),
        })

        assert status == 400, error
        assert (
            state_path.read_bytes() if state_path.is_file() else None
        ) == before
        unverified = browser.perform("scan")[("dsh", "web")]

        assert unverified["status"] == "unverified"
        assert unverified["instance_target"] == old_target
        assert unverified["launcher_supported"] is True

        rebound = browser.perform(
            "set_launcher",
            target=unverified["instance_target"],
            path=str(launcher),
        )[("dsh", "web")]

        assert rebound["status"] == "connected"
        grant = load_scan_grant(home)
        assert grant.allowed is False
        assert grant.launcher_overrides == {
            instance_key("dsh", {
                "config_root": str(Path(os.environ["JIUWEN_DSH_HOME"]).resolve()),
                "profile": "web",
            }): str(launcher.absolute())
        }


def test_cli_scan_yes_connects_manual_candidate_without_a_terminal(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    with _local_service(tmp_path, monkeypatch, prefix="scan-yes-") as (home, _discovery):
        codex = Path(os.environ["JIUWEN_CODEX_HOME"])
        codex.mkdir()
        (codex / "config.toml").write_text("", encoding="utf-8")
        launcher = Path(os.environ["PATH"]) / "manual" / "codex"
        launcher.parent.mkdir()
        launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        launcher.chmod(0o755)
        save_scan_grant(home, ScanGrant(
            allowed=True,
            auto_connect=True,
            launcher_overrides={
                instance_key("codex", {"config_root": str(codex.resolve())}): str(launcher)
            },
        ))

        assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

        records = []
        for directory in home.installs_dir.iterdir():
            record = _load_install(home, directory.name)
            if record is not None and record.host == "codex":
                records.append(record)
        assert len(records) == 1 and records[0].state == STATE_CONNECTED


def test_snapshot_keeps_foreground_only_instance_out_of_background_preflight(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("HOME", str(tmp_path))
    with _local_service(tmp_path, monkeypatch, prefix="snapshot-auto-") as (
        home, discovery,
    ):
        codex = Path(os.environ["JIUWEN_CODEX_HOME"])
        codex.mkdir()
        config = codex / "config.toml"
        config.write_text(
            '[mcp_servers.jiuwen-memory]\nurl = "http://old.example/mcp"\n',
            encoding="utf-8",
        )
        before = config.read_bytes()
        launcher = Path(os.environ["PATH"]) / "manual" / "codex"
        launcher.parent.mkdir()
        launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        launcher.chmod(0o755)
        save_scan_grant(home, ScanGrant(
            allowed=True,
            auto_connect=True,
            launcher_overrides={
                instance_key("codex", {"config_root": str(codex.resolve())}): str(launcher)
            },
        ))
        browser = Browser(f"http://127.0.0.1:{discovery.port}")
        browser.bootstrap(operator_url(home))

        cards = browser.perform("scan")
        assert cards[("codex", "")]["status"] == "available"
        status = browser.agents()

        assert status["confirmation"] is None
        assert "replacement_required" not in status["issues"]
        assert cli.main(["scan", "run", "--background", "--home", str(home.root)]) == 0
        assert config.read_bytes() == before
        assert not list(home.installs_dir.glob("*/install.json"))


class Browser:
    def __init__(self, base):
        self.base = base
        self.opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
        self.session_token = None

    def post(self, route, body, **headers):
        if self.session_token and route.startswith("/v1/"):
            headers.setdefault("X-Memory-Portal-Session", self.session_token)
        request = Request(
            urljoin(self.base, route),
            b"" if body is None else json.dumps(body).encode(),
            {"Content-Type": "application/json", "Origin": self.base, **headers},
        )
        # Local may start a source probe for options, preview and apply (DSH/WorkBuddy).
        # Keep status polling and unrelated requests on the short timeout.
        probes_sources = (
            route == "/v1/agent_import"
            and isinstance(body, dict)
            and body.get("action") in ("options", "preview", "apply")
        )
        try:
            with self.opener.open(request, timeout=30 if probes_sources else 5) as response:
                return response.status, json.load(response)
        except HTTPError as response:
            with response:
                return response.status, json.load(response)

    def bootstrap(self, url):
        token = parse_qs(urlsplit(url).fragment)["access"][0]
        status, session = self.post("/portal/api/bootstrap", {"token": token})
        assert status == 200, session
        self.session_token = session.get("session_token")
        assert self.post("/portal/api/bootstrap", {"token": token})[0] == 401

    def call(self, verb, payload):
        return self.post(f"/v1/{verb}", payload, **{"X-Memory-Portal-Browser": "1"})

    def agents(self, action="status", **kwargs):
        code, data = self.call("agent_connections", {"action": action, **kwargs})
        assert code == 200, data
        return data

    def wait_for_agent_action(self, action, result):
        deadline = time.monotonic() + 100
        delay = 0.025
        while result["busy"]:
            assert time.monotonic() < deadline, f"{action} did not finish"
            time.sleep(delay)
            delay = min(delay * 2, 0.15)
            try:
                code, data = self.post("/v1/agent_connections", {"action": "status"},
                                       **{"X-Memory-Portal-Browser": "1"})
            except (OSError, URLError):  # resident rebinds the same port on reload
                continue
            if code == 503:
                continue
            assert code == 200, data
            result = data
        return result

    def perform(self, action, *, expected_issues=(), confirm_replacement=False, **kwargs):
        result = self.wait_for_agent_action(action, self.agents(action, **kwargs))
        if confirm_replacement and result["issues"] == ["replacement_required"]:
            token = result["confirmation"]["replacement_token"]
            result = self.wait_for_agent_action(
                action,
                self.agents(action, replace=True, replacement_token=token, **kwargs),
            )
        assert result["issues"] == list(expected_issues)
        return {(c["host"], c["variant"]): c for c in result["clients"]}


@dataclass(frozen=True)
class TaskProject:
    name: str
    install: Installation
    token: str
    task_id: str = ""
    marker: str = ""

    @property
    def scope(self):
        return {"org": "local", "space": self.name}


@dataclass(frozen=True)
class TaskMemoryScenario:
    home: MemoryHome
    discovery: object
    alpha: TaskProject
    bravo: TaskProject


def _create_task_project(home, discovery, admin, owner, name):
    actor = Scope(org="local", user=f"{name}-member")
    install = Installation(
        f"jiuwenswarm-{name}",
        "jiuwenswarm",
        f"jiuwenswarm-{name}",
        actor,
        name,
        state=STATE_CONNECTED,
    )
    _write_record(home, install)
    token = step_token(home, install)
    step_connector(home, install)

    scope = {"org": "local", "space": name}
    status, existing = admin.post("/v1/get_space", scope)
    if status != 200:
        status, existing = admin.post(
            "/v1/create_space",
            {"spec": {**scope, "owner": asdict(owner)}},
        )
    assert status == 200, existing
    status, added = admin.post(
        "/v1/add_space_member",
        {
            **scope,
            "member": {"scope": asdict(actor), "content_role": "contributor"},
        },
    )
    assert status == 200, added
    return TaskProject(name=name, install=install, token=token)


def _wait_for_service(client, scope):
    deadline = time.monotonic() + 30
    while True:
        try:
            status, _ = client.post("/v1/get_space", scope)
        except (OSError, URLError, ServiceUnavailable):
            status = 503
        if status != 503:
            break
        assert time.monotonic() < deadline, "Local service did not finish reloading"
        time.sleep(0.1)
    assert status == 200


def _write_task(discovery, project):
    client = ServiceClient(discovery, project.token)
    marker = f"marker of {project.name} {uuid4()}"
    status, task = client.post(
        "/v1/continuity_task",
        {
            "scope": project.scope,
            "request": {
                "operation": "create",
                "request_id": f"create-{project.name}",
                "title": f"{project.name} task",
            },
        },
    )
    assert status == 200, task
    task_id = task.get("task_id")
    revision = task.get("revision")
    assert isinstance(task_id, str) and task_id
    assert isinstance(revision, int)

    status, bound = client.post(
        "/v1/continuity_task",
        {
            "scope": project.scope,
            "request": {
                "operation": "bind",
                "request_id": f"bind-{project.name}",
                "task_id": task_id,
                "expected_revision": revision,
                "connector_id": project.install.connector_id,
                "context_id": f"{project.name}-context",
            },
        },
    )
    assert status == 200, bound
    task_body = bound.get("task")
    assert isinstance(task_body, dict)
    bindings = task_body.get("bindings")
    assert isinstance(bindings, list) and bindings
    binding = bindings[-1]
    assert isinstance(binding, dict)
    binding_id = binding.get("binding_id")
    assert isinstance(binding_id, str) and binding_id

    status, units = client.post(
        "/v1/add",
        {
            "content": marker,
            "scope": project.scope,
            "continuity": {
                "task_id": task_id,
                "binding_id": binding_id,
                "event_id": f"event-{project.name}",
            },
        },
    )
    assert status == 200, units
    return replace(project, task_id=task_id, marker=marker)


@pytest.fixture
def task_memory_scenario(service):
    return _task_scenario(*service)


def _task_scenario(home, discovery, *, team=False):
    owner = Scope(org="local", user="task-project-owner")
    admin_token = issue_token()
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    try:
        store.register("task-project-admin", token_digest(admin_token), owner, Role.ADMIN)
    finally:
        store.close()
    admin = ServiceClient(discovery, admin_token)
    alpha = _create_task_project(home, discovery, admin, owner, "alpha")
    bravo = _create_task_project(home, discovery, admin, owner, "bravo")
    ServiceClient(discovery, alpha.token).reload()
    _wait_for_service(ServiceClient(discovery, alpha.token), alpha.scope)
    if team:
        for kind, key in (("project", "repo-a"), ("team", "team-1")):
            status, result = admin.post("/v1/init_collective_dimension", {
                "dimension": {**alpha.scope, "kind": kind, "id": key},
                "members": [{"scope": {**alpha.scope, "user": "alpha-member",
                                       "agent": "main_agent"}, "role": "manager"}],
            })
            assert status == 200, result
    return TaskMemoryScenario(
        home=home,
        discovery=discovery,
        alpha=_write_task(discovery, alpha),
        bravo=_write_task(discovery, bravo),
    )


@pytest.fixture
def swarm_scenario(tmp_path, monkeypatch, request):
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory_entry.local.service import LocalService

    def extract(_self, messages, **_options):
        prompt = messages[-1].content
        if not isinstance(prompt, str) or "orchidprotocol" not in prompt:
            return "[]"
        marker = "orchidprotocolcode" if "orchidprotocolcode" in prompt else "orchidprotocol"
        if '"source_segments"' in prompt:
            source = json.loads(prompt)["source_segments"][0]
            return json.dumps([{
                "source_id": source["id"], "destination": "project", "kind": "experience",
                "evidence": "orchidprotocol", "content": "orchidprotocol team fact",
            }])
        match = re.search(r"\[ID:\s*([^\]]+)\]", prompt)
        if not match:
            return "[]"
        fact = f"{marker} project fact"
        return json.dumps([{
            "source_id": match[1], "target": "fact", "tier": "semantic",
            "content": fact, "evidence": fact, "title": "Protocol",
            "evidence_type": "user_statement",
            "memory_class": "long_term_memory", "confidence": 1.0, "project_fact": True,
        }])

    monkeypatch.setattr(EchoLLM, "chat", extract)
    home = MemoryHome(tmp_path / "memory")
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(home.root))
    for variable in HOST_HOME_VARIABLES:
        monkeypatch.setenv(variable, str(tmp_path / variable))
    init_home(home, document_root=tmp_path / "documents", model=ModelSettings(
        llm_base_url="http://127.0.0.1:1/v1", llm_model="offline",
    ))
    _local_only(home.service_config)
    config = yaml.safe_load(home.service_config.read_text(encoding="utf-8"))
    del config["memory_api"]["extractor"]
    if getattr(request, "param", None) == "video":
        from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import _configure_default_video

        api = config["memory_api"]
        api["globals"]["video_archive"] = False
        api["normalizer"] = {}
        api["extractor"] = {}
        media = tmp_path / "media"
        media.mkdir()
        _configure_default_video(api, {
            "local_media_roots": [{"root": str(media), "scope": {
                "org": "local", "user": "alpha-member", "space": "alpha", "agent": "main_agent",
            }}],
            "video_base_url": "https://example.invalid/v1", "video_model": "vision",
            "asr_base_url": "https://example.invalid/v1", "asr_model": "asr",
        })
    home.service_config.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    service = LocalService(home)
    thread = Thread(target=service.serve, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not live_discovery(home) and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.1)
        discovery = live_discovery(home)
        assert discovery is not None
        yield _task_scenario(home, discovery, team=True)
    finally:
        service.request_stop()
        thread.join(60)
        assert not thread.is_alive()


@pytest.mark.parametrize("swarm_scenario", ["video"], indirect=True)
def test_swarm_local_video_jobs_use_install_scope(swarm_scenario, tmp_path, monkeypatch):
    from jiuwen_memory.common.normalizer.normalizer_impl.video_normalizer import VideoNormalizer
    from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import AgentMemoryMemoryProvider

    def process(_normalizer, path, run_root):
        assert path.is_relative_to(run_root) and path.read_bytes() == b"fixture"
        return (
            [{"id": "clip", "time_range": [0, 1], "visual_summary": "purple cloud"}],
            [{"task_id": "event", "time_span": [0, 1], "child_clip_ids": ["clip"],
              "narrative_summary": "purple sunset"}],
        )

    monkeypatch.setattr(VideoNormalizer, "_run_pipeline", process)
    video = tmp_path / "media" / "sample.mp4"
    video.write_bytes(b"fixture")
    providers = [
        AgentMemoryMemoryProvider(connection="local", install_id=project.install.install_id,
                                  local_scene=True)
        for project in (swarm_scenario.alpha, swarm_scenario.bravo)
    ]

    async def run():
        alpha, bravo = providers
        try:
            for provider in providers:
                await provider.initialize(agent_id="main_agent", session_id="")
            names = {schema["name"] for schema in alpha.get_tool_schemas()}
            assert {"agent_memory_video_submit", "agent_memory_video_status"} <= names
            args = {"uri": video.as_uri(), "project": "repo-a"}
            submitted = json.loads(await alpha.handle_tool_call("agent_memory_video_submit", args))
            assert "job_id" in submitted, submitted
            alias = {**args, "uri": video.as_uri().replace("sample.mp4", "%73ample.mp4")}
            repeated = json.loads(await alpha.handle_tool_call("agent_memory_video_submit", alias))
            assert repeated["reused"] and repeated["job_id"] == submitted["job_id"], repeated
            query = {"job_id": submitted["job_id"]}
            async with asyncio.timeout(10):
                while True:
                    result = json.loads(
                        await alpha.handle_tool_call("agent_memory_video_status", query)
                    )
                    if result.get("status") not in {"pending", "running"}:
                        break
                    await asyncio.sleep(0.02)
            assert result.get("status") == "succeeded" and len(result["unit_ids"]) == 2, result
            denied = json.loads(await bravo.handle_tool_call("agent_memory_video_status", query))
            assert denied["success"] is False and "unit_ids" not in denied
            denied = json.loads(await bravo.handle_tool_call("agent_memory_video_submit", args))
            assert denied["success"] is False and "job_id" not in denied
        finally:
            for provider in providers:
                await provider.shutdown()

    asyncio.run(run())


def test_swarm_hook_business_project_does_not_select_install_space(swarm_scenario):
    scenario = swarm_scenario
    install = scenario.alpha.install
    client = ServiceClient(scenario.discovery, scenario.alpha.token)
    turns = TurnStore(scenario.home.data_dir / "local_turns.db")
    for name in ("agent", "code", "team"):
        scene = {"name": name, "project": "repo-a", "agent": "main_agent"}
        if name == "team":
            scene["coordinates"] = {"project": "repo-a", "team": "team-1"}
        marker = "orchidprotocolcode" if name == "code" else "orchidprotocol"
        prompt = marker if name == "team" else f"{marker} project fact"
        turn = {"host_session_id": "ordinary", "turn_id": name, "prompt": prompt}
        if name != "agent":
            empty = {"name": name, "project": ""}
            if name == "team":
                empty["coordinates"] = {"team": "team-1"}
            status, _ = client.post(
                "/local/hook/recall", {**turn, "project": "alpha", "scene": empty},
            )
            assert status == 400
        status, _ = client.post("/local/hook/recall", {**turn, "project": "bravo", "scene": scene})
        assert status == 403
        status, _ = client.post("/local/hook/recall", {**turn, "project": "alpha", "scene": scene})
        assert status == 200
        key = TurnKey(install.connector_id, "alpha", "ordinary", name)
        assert turns.get_pending(key).scene == scene
        status, _ = client.post("/local/hook/capture", {**turn, "project": "bravo", "answer": "a"})
        assert status == 400
        assert turns.get_pending(key).scene == scene
        recall = {**turn, "project": "alpha", "scene": scene}
        assert client.post("/local/hook/recall", recall)[0] == 200
        other = {**scene, "project": "repo-b"}
        if name == "team":
            other["coordinates"] = {"project": "repo-b", "team": "team-1"}
        assert client.post("/local/hook/recall", {**recall, "scene": other})[0] == 409
        assert turns.get_pending(key).scene == scene
        capture = {**turn, "project": "alpha", "answer": "answer"}
        assert client.post("/local/hook/capture", capture)[0] == 409
        capture["scene_route"] = scene_route(scene)
        if name == "team":
            capture["sources"] = [{"id": "1", "role": "user", "text": turn["prompt"]}]
        status, written = client.post("/local/hook/capture", capture)
        assert status == 200 and written["status"] == "committed", written
        assert turns.get_operation(key).key.project == "alpha"
        assert written["refs"], written
        status, replay = client.post("/local/hook/capture", capture)
        assert status == 200 and replay["local_op_id"] == written["local_op_id"]
        assert client.post("/local/hook/capture", {
            **capture, "scene_route": scene_route(other),
        })[0] == 409
        assert client.post("/local/hook/recall", {**recall, "scene": other})[0] == 409
        status, same = client.post("/local/hook/recall", {**recall, "turn_id": name + "-same"})
        assert status == 200 and marker in same["view"]["text"], same
        root = scenario.home.root.parent / "documents" / "memory"
        if name == "team":
            doc = root / "team_memory" / "projects" / "repo-a" / "MEMORY.md"
            expected = "orchidprotocol team fact"
        else:
            doc = root / "repo-a" / "MEMORY.md"
            expected = f"{marker} project fact"
        assert doc.read_text(encoding="utf-8").count(expected) == 1
        if name != "team":
            status, different = client.post("/local/hook/recall", {
                **recall, "turn_id": name + "-other", "scene": other,
            })
            assert status == 200 and "orchidprotocol" not in different["view"]["text"]
    unauthorized = {**scene, "agent": "outsider"}
    denied_turn = {**turn, "turn_id": "denied", "project": "alpha"}
    status, _ = client.post("/local/hook/recall", {**denied_turn, "scene": unauthorized})
    assert status == 200
    status, denied = client.post("/local/hook/capture", {
        **capture, **denied_turn, "scene_route": scene_route(unauthorized),
    })
    # Collective extraction filters unauthorized destinations but can still write personal facts.
    assert status == 200 and denied["refs"] == [], denied
    assert doc.read_text(encoding="utf-8").count(expected) == 1
    turns.close()


def _target_browser(scenario, *, write_target=True):
    browser = Browser(f"http://127.0.0.1:{scenario.discovery.port}")
    install_id = scenario.alpha.install.install_id
    target_url = operator_url(
        scenario.home,
        target_install_id=install_id,
        agent="jiuwenswarm",
    )
    if write_target:
        browser.bootstrap(target_url)
        return browser
    operator_token = (
        scenario.home.run_dir / "portal-operator" / install_id / "token"
    ).read_text(encoding="utf-8").strip()
    status, launched = ServiceClient(scenario.discovery, operator_token).post(
        "/portal/api/launch", {},
    )
    assert status == 200, launched
    portal_url = launched.get("portal_url")
    assert isinstance(portal_url, str)
    browser.bootstrap(portal_url)
    return browser


def _wait_for_browser_status(browser, expected):
    deadline = time.monotonic() + 30
    while True:
        try:
            status, body = browser.call("task_memory_catalog", {})
        except (OSError, URLError, ServiceUnavailable):
            status, body = 503, {}
        if status == expected:
            return body
        assert status in (502, 503), body
        assert time.monotonic() < deadline, "Local service did not finish reloading"
        time.sleep(0.1)


@contextmanager
def running_http_portal(config, *, port=None, host="127.0.0.1", log_path=None, reuse_worker=False):
    ipv6 = ":" in host
    if port is None:
        family = socket.AF_INET6 if ipv6 else socket.AF_INET
        with socket.socket(family) as sock:
            sock.bind((host, 0))
            port = sock.getsockname()[1]
    address = f"[{host}]" if ipv6 else host
    browser = Browser(f"http://{address}:{port}")
    config_args = [str(config)] if config is not None else []
    log_path = log_path or config.with_suffix(".log")
    command = (
        [*_WORKFLOW_SERVER, "http"] if reuse_worker
        else [sys.executable, "-m", "jiuwen_memory_entry.http_server"]
    )
    with log_path.open("wb") as log:
        server = subprocess.Popen(
            [*command, "--auth-mode", "dev", "--host", host, "--port", str(port), *config_args],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            deadline = time.monotonic() + 60
            # A refused loopback connection can block for seconds on Windows. Probe
            # only the socket with a short timeout, keeping the real launch timeout.
            while True:
                try:
                    with socket.create_connection((host, port), timeout=0.1):
                        pass
                    break
                except OSError:
                    assert server.poll() is None and time.monotonic() < deadline
                    time.sleep(0.05)
            code, grant = browser.post("/portal/api/launch", {})
            assert code == 200, grant
            browser.bootstrap(grant["portal_url"])
            yield browser
        finally:
            _stop_process(server)


@pytest.fixture(params=("local", "http"))
def hermes_reconnect_portal(request, tmp_path, monkeypatch):
    # Discovery runs in service/worker subprocesses, so provide launcher evidence on disk.
    launcher = tmp_path / "JIUWEN_HERMES_HOME" / "bin" / (
        "hermes.cmd" if os.name == "nt" else "hermes"
    )
    launcher.parent.mkdir(parents=True)
    launcher.write_text(
        "@echo off\nexit /b 0\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n",
        encoding="utf-8",
    )
    launcher.chmod(0o700)
    if request.param == "local":
        home, discovery = request.getfixturevalue("portal_service")
        browser = Browser(f"http://127.0.0.1:{discovery.port}")
        browser.bootstrap(operator_url(home))
        yield request.param, browser, home, discovery
        return

    default_home = MemoryHome(tmp_path / "resident-default")
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(default_home.root))
    for name in HOST_HOME_VARIABLES:
        monkeypatch.setenv(name, str(tmp_path / name))
    config = tmp_path / "hermes-portal.yml"
    memory = document_config(tmp_path / "documents")
    memory["globals"]["memory_consolidation"] = {"enabled": False}
    config.write_text(yaml.safe_dump({"memory_api": memory}), encoding="utf-8")
    with running_http_portal(config, reuse_worker=True) as browser:
        yield request.param, browser, None, None


@pytest.mark.timeout(180)
def test_hermes_modified_skill_requires_and_applies_real_portal_replacement(
    hermes_reconnect_portal, tmp_path
):
    portal_kind, browser, home, discovery = hermes_reconnect_portal
    profile = tmp_path / "JIUWEN_HERMES_HOME" / "profiles" / "work"
    profile.mkdir(parents=True)
    config_path = profile / "config.yaml"
    config_path.write_text("model: keep\n", encoding="utf-8")
    skill = profile / "skills" / "jiuwen-memory" / "SKILL.md"
    manifest = skill.with_name(".jiuwen-memory.json")

    def mcp_launch():
        config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        return (config.get("mcp_servers") or {}).get("jiuwen-memory")

    def token_active(token_db, token):
        store = LocalTokenStore(str(token_db))
        try:
            return store.resolve(token) is not None
        finally:
            store.close()

    cards = browser.perform("scan")
    assert cards["hermes", "work"]["status"] == "available"
    if home is not None:
        give_test_clients_membership(home, discovery)

    cards = browser.perform("connect", target=cards["hermes", "work"]["target"])
    install_id = cards["hermes", "work"]["target"]
    assert cards["hermes", "work"]["status"] == "connected"
    assert mcp_launch()["env"]["JIUWEN_MEMORY_INSTALL"] == install_id
    state_home = MemoryHome(Path(mcp_launch()["env"].get("JIUWEN_MEMORY_HTTP_STATE")
                                 or mcp_launch()["env"]["JIUWEN_MEMORY_HOME"]))
    token_db = (
        state_home.root / "agent-tokens.db"
        if portal_kind == "http"
        else state_home.data_dir / "tokens.db"
    )
    token_path = state_home.installs_dir / install_id / "token"
    old_token = token_path.read_text(encoding="utf-8").strip()
    assert token_active(token_db, old_token)
    assert skill.is_file() and manifest.is_file()

    skill.write_bytes(skill.read_bytes() + b"\ncurator note\n")
    skill_before, manifest_before = skill.read_bytes(), manifest.read_bytes()
    cards = browser.perform(
        "disconnect",
        target=install_id,
        expected_issues=("kept_changes",),
    )
    assert cards["hermes", "work"]["status"] == "disconnected"
    assert mcp_launch() is None
    assert not token_active(token_db, old_token)
    assert skill.read_bytes() == skill_before
    assert manifest.read_bytes() == manifest_before

    cards = browser.perform(
        "connect",
        target=cards["hermes", "work"]["target"],
        confirm_replacement=True,
    )
    assert cards["hermes", "work"]["status"] == "connected"
    assert cards["hermes", "work"]["target"] == install_id
    assert mcp_launch()["env"]["JIUWEN_MEMORY_INSTALL"] == install_id
    new_token = token_path.read_text(encoding="utf-8").strip()
    assert new_token != old_token and token_active(token_db, new_token)
    assert not token_active(token_db, old_token)
    verified = browser.perform(
        "verify",
        target=cards["hermes", "work"]["verify_target"],
    )["hermes", "work"]
    assert verified["status"] == "connected"
    assert "curator note" not in skill.read_text(encoding="utf-8")
    assert skill.is_file() and manifest.is_file()

    cards = browser.perform(
        "disconnect",
        target=install_id,
    )
    assert cards["hermes", "work"]["status"] == "disconnected"
    assert mcp_launch() is None
    assert not token_active(token_db, new_token)
    assert not skill.exists()


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_http_portal_without_config_keeps_connection_after_restart(tmp_path, monkeypatch, host):
    (tmp_path / "empty-home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    agent_launcher(tmp_path, "codex")
    if host == "::1":
        try:
            with socket.socket(socket.AF_INET6) as sock:
                sock.bind((host, 0))
        except OSError as exc:
            pytest.skip(f"IPv6 loopback is unavailable: {exc}")

    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(tmp_path / "state"))
    for name in HOST_HOME_VARIABLES:
        monkeypatch.setenv(name, str(tmp_path / name))
    _exclude_desktop_apps(tmp_path)
    config = tmp_path / "JIUWEN_CODEX_HOME" / "config.toml"
    config.parent.mkdir()
    config.write_text('model = "keep"\n', encoding="utf-8")

    with running_http_portal(
        None, host=host, log_path=tmp_path / "first.log", reuse_worker=True,
    ) as browser:
        connected = browser.perform("enable")["codex", ""]
        assert connected["status"] == "connected"
        original = config.read_text(encoding="utf-8")
        launch = tomllib.loads(original)["mcp_servers"]["jiuwen-memory"]
        assert launch["env"]["JIUWEN_MEMORY_HTTP_URL"] == urljoin(browser.base, "/portal/agent-mcp")
        port = urlsplit(browser.base).port

    with running_http_portal(
        None, port=port, host=host, log_path=tmp_path / "second.log",
    ) as browser:
        status = browser.agents()
        assert status["auto_connect"]
        codex = next(row for row in status["clients"] if row["host"] == "codex")
        assert (codex["target"], codex["status"]) == (connected["target"], "unverified")
        verified = browser.perform("verify", target=codex["verify_target"])["codex", ""]
        assert verified["status"] == "connected"
        assert config.read_text(encoding="utf-8") == original


@asynccontextmanager
async def _verified_codex_session(launch, stderr):
    """Verify the tools on the same real stdio bridge that will perform the write."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async with asyncio.timeout(30):
        async with stdio_client(StdioServerParameters(**launch), errlog=stderr) as streams:
            async with ClientSession(*streams) as mcp:
                await mcp.initialize()
                tools = await mcp.list_tools()
                assert {
                    "agent_memory_add", "agent_memory_search", "agent_memory_submit_experience",
                } <= {t.name for t in tools.tools}
                yield mcp


def test_http_portal_connects_codex_to_its_own_instance(tmp_path, monkeypatch):
    agent_launcher(tmp_path, "codex")
    default_home = MemoryHome(tmp_path / "resident-default")
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(default_home.root))
    for name in HOST_HOME_VARIABLES:
        monkeypatch.setenv(name, str(tmp_path / name))
    configs = []
    for name in ("selected", "other"):
        config = tmp_path / f"{name}.yml"
        config.write_text(yaml.safe_dump({
            "memory_api": document_config(tmp_path / name),
        }), encoding="utf-8")
        configs.append(config)
    root = tmp_path / "JIUWEN_CODEX_HOME"
    root.mkdir()
    config = root / "config.toml"
    original = 'model = "keep"\n'
    config.write_text(original, encoding="utf-8")

    marker = f"selected portal {uuid4()}"
    control = f"other portal {uuid4()}"
    with start_pair(
        running_http_portal(configs[0], reuse_worker=True),
        running_http_portal(configs[1], reuse_worker=True),
    ) as (selected, other):
        status = selected.agents()
        assert status["availability"] == "ready" and status["service_url"] == selected.base
        assert not status["auto_connect"] and len(status["clients"]) == 6
        assert other.call("add", {"content": control, "scope": {}})[0] == 200
        cards = selected.perform("scan")
        codex = selected.perform("connect", target=cards["codex", ""]["target"])["codex", ""]
        assert codex["status"] == "connected"
        assert codex["verify_target"] == codex["target"]

        launch = tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]["jiuwen-memory"]
        expected_endpoint = urljoin(selected.base, "/portal/agent-mcp")
        assert launch["env"]["JIUWEN_MEMORY_HTTP_URL"] == expected_endpoint

        async def mcp_write_and_search(stderr, launch_config, text):
            async with _verified_codex_session(launch_config, stderr) as mcp:
                written = await mcp.call_tool("agent_memory_add", {"content": text})
                assert not written.isError and text in written.content[0].text
                hits = await mcp.call_tool("agent_memory_search", {"query": text})
                assert not hits.isError and text in hits.content[0].text

        def write_and_search(launch_config, text):
            with (tmp_path / "http-codex-mcp.log").open("a", encoding="utf-8") as stderr:
                asyncio.run(mcp_write_and_search(stderr, launch_config, text))

        write_and_search(launch, marker)

        for browser, expected, absent in (
            (selected, marker, control), (other, control, marker),
        ):
            code, result = browser.call("list", {"extensions": {"personal": {}}})
            assert code == 200, result
            items = json.dumps(result["items"])
            assert expected in items and absent not in items, result

        directory = Path(launch["env"]["JIUWEN_MEMORY_HTTP_STATE"])
        token = (directory / "installs" / codex["target"] / "token").read_text().strip()
        headers = {"Authorization": f"Bearer {token}"}
        # Rejected requests never read a body. Unread bytes can reset the socket on
        # Windows before the client has finished reading the error response.
        assert Browser(other.base).post("/portal/agent-mcp/status", None, **headers)[0] == 401
        assert Browser(selected.base).post("/portal/agent-mcp/list", None, **headers)[0] == 404

        other_card = other.perform(
            "enable", expected_issues=["replacement_required"]
        )["codex", ""]
        assert other_card["status"] == "available"
        assert tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"] == {
            "jiuwen-memory": launch,
        }
        other_card = other.perform(
            "connect", target=other_card["target"], confirm_replacement=True
        )["codex", ""]
        assert other_card["status"] == "connected"
        assert other_card["target"] != codex["target"]
        other_launch = tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]
        assert other_launch["jiuwen-memory"]["env"]["JIUWEN_MEMORY_HTTP_URL"] == urljoin(
            other.base, "/portal/agent-mcp"
        )
        assert "JIUWEN_MEMORY_HOME" not in other_launch["jiuwen-memory"]["env"]
        switched_marker = f"switched portal {uuid4()}"
        write_and_search(other_launch["jiuwen-memory"], switched_marker)
        current = selected.perform("status")["codex", ""]
        assert current["status"] == "not_connected"
        assert "verify_target" not in current
        selected.perform(
            "connect", target=current["target"], expected_issues=["replacement_required"],
        )
        assert tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"] == other_launch
        restored = selected.perform(
            "connect", target=current["target"], confirm_replacement=True
        )["codex", ""]
        assert restored["target"] == codex["target"] and restored["status"] == "connected"
        restored_launch = tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]
        assert restored_launch == {"jiuwen-memory": launch}
        assert other.perform("status")["codex", ""]["status"] == "not_connected"
        assert (directory / "installs" / codex["target"] / "token").read_text().strip() == token
        restored_marker = f"restored portal {uuid4()}"
        write_and_search(restored_launch["jiuwen-memory"], restored_marker)
        for browser, expected, absent in (
            (selected, restored_marker, switched_marker), (other, switched_marker, restored_marker),
        ):
            code, result = browser.call("list", {"extensions": {"personal": {}}})
            assert code == 200, result
            items = json.dumps(result["items"])
            assert expected in items and absent not in items, result

        selected.perform("disconnect", target=codex["target"])
        assert Browser(selected.base).post("/portal/agent-mcp/status", None, **headers)[0] == 401
        assert tomllib.loads(config.read_text(encoding="utf-8")) == tomllib.loads(original)
        assert live_discovery(default_home) is None
        assert not default_home.service_config.exists()


def test_http_portal_unowned_skill_requires_confirmation_before_any_write(
    tmp_path, monkeypatch
):
    agent_launcher(tmp_path, "codex")
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(tmp_path / "memory-home"))
    for name in HOST_HOME_VARIABLES:
        monkeypatch.setenv(name, str(tmp_path / name))
    codex = tmp_path / "JIUWEN_CODEX_HOME"
    codex.mkdir()
    config = codex / "config.toml"
    original = (
        'model = "keep"\n'
        '[mcp_servers.jiuwen-memory]\nurl = "http://127.0.0.1:54321/mcp"\n'
        '[mcp_servers.other]\ncommand = "another-tool"\n'
    )
    config.write_text(original, encoding="utf-8")
    skill = codex / "skills" / "jiuwen-memory" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("user-owned skill\n", encoding="utf-8")

    with running_http_portal(
        None, log_path=tmp_path / "failed-skill.log", reuse_worker=True,
    ) as browser:
        cards = browser.perform("scan")
        codex_card = browser.perform(
            "connect",
            target=cards["codex", ""]["target"],
            expected_issues=["replacement_required"],
        )["codex", ""]

    assert codex_card["status"] == "available"
    assert config.read_text(encoding="utf-8") == original
    assert skill.read_text(encoding="utf-8") == "user-owned skill\n"


def test_http_portal_attributes_writes_to_the_authenticated_host(tmp_path, monkeypatch):
    agent_launcher(tmp_path, "codex")
    agent_launcher(tmp_path, "dsh")
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(tmp_path / "memory-home"))
    for name in HOST_HOME_VARIABLES:
        monkeypatch.setenv(name, str(tmp_path / name))
    codex_config = tmp_path / "JIUWEN_CODEX_HOME" / "config.toml"
    codex_config.parent.mkdir()
    codex_config.write_text('model = "keep"\n', encoding="utf-8")
    dsh_patch = tmp_path / "JIUWEN_DSH_HOME" / "profiles" / "desktop" / "cordis.patch.yml"
    dsh_patch.parent.mkdir(parents=True)
    config = tmp_path / "portal.yml"
    config.write_text(yaml.safe_dump({
        "memory_api": document_config(tmp_path / "documents"),
    }), encoding="utf-8")
    owner = Scope(org="local", user="developer")
    markers = {app: f"{app} personal memory {uuid4()}" for app in ("mcp", "codex", "dsh")}

    with running_http_portal(config, reuse_worker=True) as browser:
        client = Browser(browser.base)
        # Seed the shape of a record written before host attribution was added.
        status, body = client.post("/v1/add", {
            "scope": asdict(owner), "content": markers["mcp"],
            "system_metadata": {"source_app": "mcp"},
        })
        assert status == 200, body
        cards = browser.perform("scan")
        for key in (("codex", ""), ("dsh", "desktop")):
            cards = browser.perform("connect", target=cards[key]["target"])
            assert cards[key]["status"] == "connected", cards[key]

        codex_launch = tomllib.loads(codex_config.read_text(encoding="utf-8"))
        dsh_launch = yaml.safe_load(dsh_patch.read_text(encoding="utf-8"))[0]["insert"][0]
        environments = {
            "codex": codex_launch["mcp_servers"]["jiuwen-memory"]["env"],
            "dsh": dsh_launch["config"]["env"],
        }
        for app, env in environments.items():
            home = MemoryHome(Path(env["JIUWEN_MEMORY_HTTP_STATE"]))
            install_id = env["JIUWEN_MEMORY_INSTALL"]
            token = (home.installs_dir / install_id / "token").read_text(encoding="utf-8").strip()
            headers = {"Authorization": f"Bearer {token}"}
            status, body = client.post("/portal/agent-mcp/add", {
                "content": "spoofed source", "system_metadata": {"source_app": "spoofed"},
            }, **headers)
            assert status == 400, body
            status, body = client.post(
                "/portal/agent-mcp/add", {"content": markers[app]}, **headers,
            )
            assert status == 200, body

        status, page = browser.call("list", personal_list())
        assert status == 200 and page["count"] == 3, page
        assert set(page["sources"]) == markers.keys()
        for app, marker in markers.items():
            status, filtered = browser.call("list", personal_list(source=app))
            assert status == 200 and filtered["count"] == 1, filtered
            item = filtered["items"][0]
            assert marker in memory_content(item)
            assert item["system_metadata"]["source_app"] == app
            assert item["scope"]["user"] == owner.user and item["scope"]["org"] == owner.org
            assert not item["scope"].get("agent") and not item["system_metadata"].get("agent_label")
        status, found = browser.call("search", personal_search(markers["codex"], source="codex"))
        assert status == 200 and found["items"], found
        assert {hit["item"]["unit_id"] for hit in found["items"]} == {
            item["id"] for item in page["items"] if item["system_metadata"]["source_app"] == "codex"
        }


@pytest.mark.parametrize("durable", [True, False], ids=["document", "in-memory"])
def test_http_portal_import_uses_agent_scope_and_reuses_confirmed_results(
    tmp_path, monkeypatch, durable,
):
    agent_launcher(tmp_path, "codex")
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(tmp_path / "memory-home"))
    for name in HOST_HOME_VARIABLES:
        monkeypatch.setenv(name, str(tmp_path / name))
    codex = tmp_path / "JIUWEN_CODEX_HOME"
    (codex / "memories").mkdir(parents=True)
    (codex / "config.toml").write_text('model = "keep"\n', encoding="utf-8")
    source = codex / "memories" / "facts.md"
    source.write_text("# Facts\n\n- prefers lemon tea\n", encoding="utf-8")
    config = tmp_path / "portal.yml"
    memory = document_config(tmp_path / "documents") if durable else {}
    # The fixture force-stops HTTP, so keep the unrelated Dreaming lease out of the restart.
    memory.setdefault("globals", {})["memory_consolidation"] = {"enabled": False}
    config.write_text(yaml.safe_dump({
        "memory_api": memory,
        "http": {"agent_write_target": {"space": "", "agent": "main_agent", "session": ""}},
    }), encoding="utf-8")

    def import_request(browser, action, **fields):
        status, response = browser.call(
            "agent_import", {"action": action, "source_key": source_key, **fields}
        )
        assert status == 200, response
        return response

    def completed(browser, job):
        deadline = time.monotonic() + 20
        while job["state"] in {"queued", "running"}:
            assert time.monotonic() < deadline, job
            time.sleep(0.05)
            job = import_request(browser, "status", job_id=job["job_id"])["job"]
        return job

    with running_http_portal(config, reuse_worker=True) as browser:
        assert Browser(browser.base).post("/v1/agent_import", {"action": "options"})[0] == 404
        card = browser.perform("scan")["codex", ""]
        source_key = card["import_target"]
        card = browser.perform("connect", target=card["target"])["codex", ""]
        install_id = card["target"]
        assert browser.agents()["history_import"]
        options = import_request(browser, "options")
        assert options["roots"] == [str(codex)]
        selection = {"source_id": options["source_id"], "types": ["fact"]}
        preview = import_request(browser, "preview", **selection)
        assert preview["added"] == 1, preview
        assert browser.call("list", personal_list(source="codex"))[1]["count"] == 0

        source.write_text("# Facts\n\n- prefers mint tea\n", encoding="utf-8")
        stale = import_request(browser, "apply", plan_id=preview["plan_id"])["job"]
        assert completed(browser, stale)["state"] == "changed"
        assert browser.call("list", personal_list(source="codex"))[1]["count"] == 0
        source.write_text("# Facts\n\n- prefers mint tea\n- prefers rye bread\n", encoding="utf-8")
        preview = import_request(browser, "preview", **selection)
        assert preview["added"] == 2, preview
        job = import_request(browser, "apply", plan_id=preview["plan_id"])["job"]
        replay = import_request(browser, "apply", plan_id=preview["plan_id"])["job"]
        assert replay["job_id"] == job["job_id"]
        job = completed(browser, job)
        assert (job["state"], job["added"], job["unprocessed"]) == ("complete", 2, 0), job
        assert job["created_memories"] == 2, job

        launch = tomllib.loads((codex / "config.toml").read_text(encoding="utf-8"))
        env = launch["mcp_servers"]["jiuwen-memory"]["env"]
        token = (Path(env["JIUWEN_MEMORY_HTTP_STATE"]) / "installs" / install_id / "token")
        headers = {"Authorization": "Bearer " + token.read_text(encoding="utf-8").strip()}
        status, body = browser.post(
            "/portal/agent-mcp/add", {"content": "enjoys biking"}, **headers,
        )
        assert status == 200, body
        status, result = browser.call("list", personal_list(source="codex"))
        assert status == 200 and result["count"] == 3, result
        assert {item["scope"]["agent"] for item in result["items"]} == {"main_agent"}
        assert all("Facts" not in memory_content(item) for item in result["items"])
        status, found = browser.post("/portal/agent-mcp/search", {"query": "mint tea"}, **headers)
        assert status == 200 and found["items"], found
        repeat = import_request(browser, "preview", **selection)
        assert (repeat["added"], repeat["already_imported"]) == (0, 2), repeat
        agents = browser.agents()
        assert agents["import_jobs"][source_key]["job_id"] == job["job_id"]
        task = agents["import_tasks"][0]
        assert (task["job_id"], task["install_id"]) == (job["job_id"], source_key)
        if not durable:
            imported = next(
                item for item in result["items"] if "mint tea" in memory_content(item)
            )
            status, forgotten = browser.call("delete", {"selector": {
                "scope": imported["scope"], "unit_ids": [imported["id"]], "mode": "forget",
            }})
            assert status == 200, forgotten
            repeat = import_request(browser, "preview", **selection)
            assert (repeat["added"], repeat["already_imported"]) == (0, 2), repeat
        port = urlsplit(browser.base).port

    with running_http_portal(config, port=port, reuse_worker=True) as browser:
        assert import_request(browser, "status")["job"] == job
        if not durable:
            assert browser.call("list", personal_list(source="codex"))[1]["count"] == 0
            preview = import_request(browser, "preview", **selection)
            assert (preview["added"], preview["already_imported"]) == (2, 0), preview
            restored = import_request(browser, "apply", plan_id=preview["plan_id"])["job"]
            restored = completed(browser, restored)
            assert (restored["state"], restored["added"], restored["unprocessed"]) == (
                "complete", 2, 0,
            ), restored
            assert browser.call("list", personal_list(source="codex"))[1]["count"] == 2
            return
        source.write_text("# Facts\n\n- prefers mint tea\n", encoding="utf-8")
        preview = import_request(browser, "preview", **selection)
        assert (preview["added"], preview["already_imported"]) == (0, 1), preview
        second = import_request(browser, "apply", plan_id=preview["plan_id"])["job"]
        assert completed(browser, second)["state"] == "complete"
        assert browser.call("list", personal_list(source="codex"))[1]["count"] == 3


def test_http_portal_workbuddy_imports_only_memory_content(tmp_path, monkeypatch):
    programs = tmp_path / "test-installers"
    programs.mkdir()
    agent_launcher(programs, "workbuddy")
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(tmp_path / "memory-home"))
    for name in HOST_HOME_VARIABLES:
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    root = tmp_path / ".workbuddy"
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(root))
    custom = root / "memory" / "another-project"
    monkeypatch.setenv("JIUWEN_WORKBUDDY_PROJECTS", str(custom))
    other = custom / ".workbuddy" / "memory"
    other.mkdir(parents=True)
    (other / "MEMORY.md").write_text("- unselected project", encoding="utf-8")
    account = root / "user-demo-personal"
    account.mkdir()
    (account / "MEMORY.md").write_text(
        "# MEMORY.md - 用户长期记忆\n\n用户明确要求记住的偏好（按编号记录）：\n\n"
        "- 用户最喜欢的小动物是猫咪。\n- 喜欢喝绿茶。\n- 使用 Python。\n- 用中文回答。",
        encoding="utf-8",
    )
    (account / "USER.md").write_text(
        '---\nsummary: "User profile record"\n---\n# USER.md - About Your Human\n- **Name:**\n'
        "## Context\n- 用户从事软件开发。", encoding="utf-8",
    )
    workspace = tmp_path / "WorkBuddy" / "sample-project"
    project = workspace / ".workbuddy" / "memory"
    project.mkdir(parents=True)
    (project / "MEMORY.md").write_text("- 本项目使用 FastAPI。", encoding="utf-8")
    (project / "2026-12-14.md").write_text(
        "- 今天完成了登录模块联调。",
        encoding="utf-8",
    )
    archive = root / "memory" / "demo_memory.md"
    profile = (
        "# User Memory Profile\n> Version: 0\n\n## Memory Block\n\n偏好简短的答复。\n\n---\n"
        '<!-- RAW_JSON_START\n{"uid":"demo"}\nRAW_JSON_END -->'
    )
    archive.write_text(profile, encoding="utf-8")
    config = tmp_path / "portal.yml"
    config.write_text("memory_api: {}\n", encoding="utf-8")
    with running_http_portal(config, reuse_worker=True) as browser:
        key = ("workbuddy", "community")
        card = browser.perform("scan")[key]
        source_key = card["import_target"]

        def request(action, **fields):
            status, response = browser.call(
                "agent_import", {"action": action, "source_key": source_key, **fields}
            )
            assert status == 200, response
            return response

        options = request("options")
        assert set(options["types"]) == {"fact", "profile", "daily_log"}
        assert options["roots"] == [str(root)]
        choices = {row["path"]: row["id"] for row in options["root_choices"]}
        assert set(choices) == {str(root), str(project), str(other)}
        selection = {"source_id": options["source_id"], "types": options["types"]}

        def confirm(preview, expected):
            assert preview["added"] == expected, preview
            job = request("apply", plan_id=preview["plan_id"])["job"]
            deadline = time.monotonic() + 20
            while job["state"] in {"queued", "running"}:
                assert time.monotonic() < deadline, job
                time.sleep(0.05)
                job = request("status", job_id=job["job_id"])["job"]
            assert (job["state"], job["created_memories"]) == ("complete", expected), job

        # Existing clients send no IDs. Discovery alone cannot extend their grants.
        full_preview = request("preview", **selection)
        assert full_preview["contains_profile"] is True, full_preview
        confirm(full_preview, 6)
        project_only = request("preview", **selection, root_ids=[choices[str(project)]])
        assert (project_only["added"], project_only["already_imported"]) == (2, 0)
        assert project_only["contains_profile"] is False, project_only
        selection["root_ids"] = [choices[str(root)], choices[str(project)]]
        preview = request("preview", **selection)
        assert preview["already_imported"] == 6
        confirm(preview, 2)
        status, result = browser.call("list", personal_list(source="workbuddy"))
        assert status == 200 and result["count"] == 8, result
        assert {memory_content(item) for item in result["items"]} == {
            "用户最喜欢的小动物是猫咪。", "偏好简短的答复。", "用户从事软件开发。",
            "喜欢喝绿茶。", "使用 Python。", "用中文回答。",
            "本项目使用 FastAPI。", "今天完成了登录模块联调。",
        }
        archive.write_text(profile.replace("Version: 0", "Version: 1"), encoding="utf-8")
        repeat = request("preview", **selection)
        assert (repeat["added"], repeat["already_imported"]) == (0, 8), repeat
        selection["root_ids"] = [choices[str(other)]]
        confirm(request("preview", **selection), 1)
        selection["root_ids"] = [choices[str(root)], choices[str(other)]]
        combined = request("preview", **selection)
        assert (combined["added"], combined["already_imported"]) == (0, 7), combined


def test_http_portal_extracts_hermes_history_for_selected_profile(tmp_path, monkeypatch):
    agent_launcher(tmp_path, "hermes")
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(tmp_path / "memory-home"))
    for name in HOST_HOME_VARIABLES:
        monkeypatch.setenv(name, str(tmp_path / name))
    hermes = tmp_path / "JIUWEN_HERMES_HOME"
    work = hermes / "profiles" / "work"
    for directory, question in ((hermes, "Default profile conversation"), (work, "I prefer tea.")):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "config.yaml").write_text("{}\n", encoding="utf-8")
        with closing(sqlite3.connect(directory / "state.db")) as conn, conn:
            conn.execute(
                "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, "
                "role TEXT, content TEXT, timestamp REAL)"
            )
            conn.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?)", [
                (1, "main", "user", question, 1.0),
                (2, "other", "assistant", "Orphan reply from another session", 2.0),
                (3, "main", "assistant", "Got it.", 3.0),
            ])

    _check_session_import(tmp_path, "hermes", "work", work / "state.db")


@pytest.mark.timeout(120)
def test_http_portal_imports_shared_dsh_sessions_from_web(tmp_path, monkeypatch):
    agent_launcher(tmp_path, "dsh")
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(tmp_path / "memory-home"))
    for name in HOST_HOME_VARIABLES:
        monkeypatch.setenv(name, str(tmp_path / name))
    root = tmp_path / "JIUWEN_DSH_HOME"
    for profile in ("desktop", "web"):
        (root / "profiles" / profile).mkdir(parents=True)
    session = root / "sessions" / "project" / "session-one" / "session.v4.jsonl.zstd"
    session.parent.mkdir(parents=True)
    events = [
        {"type": "user/message", "data": {"text": "I prefer tea.", "source": "user"}},
        {"type": "assistant/message", "data": {"text": "Got it."}},
        {"type": "turn/end"},
    ]
    raw = "\n".join(json.dumps(event) for event in events)
    session.write_bytes(zstandard.ZstdCompressor().compress(raw.encode()))
    _check_session_import(tmp_path, "dsh", "web", root)


def _check_session_import(tmp_path, host, variant, source_path):
    prompts = []
    produce_memory = False

    class Model(BaseHTTPRequestHandler):
        def handle_post(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompt = data["messages"][-1]["content"]
            prompts.append(prompt)
            candidates = []
            source = re.search(r"(?m)^\[ID: ([^\]\r\n]+)\]", prompt)
            has_conversation = "I prefer tea." in prompt and "Got it." in prompt
            if produce_memory and source and has_conversation:
                candidates.append({
                    "source_id": source[1], "target": "fact", "tier": "semantic",
                    "memory_class": "long_term_memory", "confidence": 0.95,
                    "content": "The user prefers tea.", "tags": ["tea"],
                })
            body = json.dumps({"choices": [{"message": {"content": json.dumps(candidates)}}]})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body.encode())

        do_POST = handle_post  # HTTP server method dispatch.

    config = tmp_path / "portal.yml"
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as model:
        # Restarting the DSH Portal must retain both the ledger and the imported output.
        memory = document_config(tmp_path / "documents") if host == "dsh" else {}
        memory.setdefault("globals", {})["memory_consolidation"] = {"enabled": False}
        memory.update({
            "llm": {"default": {"target": "openai", "params": {
                "llm_base_url": f"http://127.0.0.1:{model.server_port}/v1",
                "llm_model": "session-test", "llm_api_key": "local-test",
            }}},
            "extractor": {"default": {"target": "agent_llm", "params": {"llm": "default"}}},
        })
        config.write_text(yaml.safe_dump({"memory_api": memory}), encoding="utf-8")
        worker = Thread(target=model.serve_forever, daemon=True)
        worker.start()
        try:
            with running_http_portal(config, reuse_worker=True) as browser:
                cards = browser.perform("scan")
                cards = browser.perform("connect", target=cards[host, variant]["target"])
                card = cards[host, variant]
                install_id = card["target"]
                source_key = card["import_target"]

                def request(action, **payload):
                    status, result = browser.call("agent_import", {
                        "action": action, "source_key": source_key, **payload,
                    })
                    assert status == 200, result
                    return result

                def apply_plan(plan_id):
                    job = request("apply", plan_id=plan_id)["job"]
                    deadline = time.monotonic() + 20
                    while job["state"] in {"queued", "running"}:
                        assert time.monotonic() < deadline, job
                        time.sleep(0.05)
                        job = request("status", job_id=job["job_id"])["job"]
                    return job

                options = request("options")
                # DSH uses a case-normalized root for its shared desktop/web identity.
                expected_root = os.path.normcase(source_path) if host == "dsh" else str(source_path)
                assert options["roots"] == [expected_root]
                assert options["types"] == ["session_turn"]
                selection = {"source_id": options["source_id"], "types": ["session_turn"]}
                preview = request("preview", **selection)
                assert (preview["added"], preview["skipped"]) == (1, 0), preview
                assert not prompts, "preview must not call the model"
                empty = apply_plan(preview["plan_id"])
                assert (empty["state"], empty["created_memories"], empty["without_output"]) == (
                    "complete", 0, 1,
                ), empty
                repeat_empty = request("preview", **selection)
                assert (repeat_empty["added"], repeat_empty["previously_without_output"]) == (0, 1)
                produce_memory = True
                calls_before = len(prompts)
                redo = request(
                    "preview", source_id=options["source_id"], reextract="without_output",
                )
                assert (redo["added"], redo["updated"]) == (1, 0), redo
                assert len(prompts) == calls_before
                job = apply_plan(redo["plan_id"])
                assert (job["state"], job["added"]) == ("complete", 1), (
                    job, config.with_suffix(".log").read_text(encoding="utf-8")[-6500:],
                )
                assert job["created_memories"] == 1, job
                assert any("I prefer tea." in prompt for prompt in prompts)
                assert all("Default profile conversation" not in prompt for prompt in prompts)
                assert all("Orphan reply" not in prompt for prompt in prompts)
                status, memories = browser.call("list", personal_list(source=host))
                assert status == 200, memories
                assert [memory_content(item) for item in memories["items"]] == [
                    "The user prefers tea."
                ]
                if host == "dsh":
                    desktop = cards["dsh", "desktop"]
                    cards = browser.perform("connect", target=desktop["target"])
                    desktop = cards["dsh", "desktop"]
                    assert desktop["target"] != install_id
                    assert desktop["import_target"] == source_key
                    assert cards["dsh", "web"]["target"] == install_id
                    agents = browser.agents()
                    assert agents["import_jobs"][source_key]["job_id"] == job["job_id"]
                    assert agents["import_tasks"][0]["job_id"] == job["job_id"]
                repeat = request("preview", **selection)
                assert (repeat["added"], repeat["already_imported"]) == (0, 1), repeat

                produce_memory = False
                calls_before = len(prompts)
                redo = request("preview", source_id=options["source_id"], reextract="with_output")
                assert (redo["added"], redo["updated"]) == (0, 1), redo
                assert len(prompts) == calls_before
                job = apply_plan(redo["plan_id"])
                assert (job["state"], job["created_memories"], job["without_output"]) == (
                    "complete", 0, 1,
                ), job
                assert len(prompts) == calls_before + 1
                status, memories = browser.call("list", personal_list(source=host))
                assert status == 200, memories
                assert [memory_content(item) for item in memories["items"]] == [
                    "The user prefers tea."
                ]
                port = urlsplit(browser.base).port
            if host == "dsh":
                # The last persisted scan predates the manual Desktop connection.
                patch_file = source_path / "profiles" / "web" / "cordis.patch.yml"
                patch = yaml.safe_load(patch_file.read_bytes())
                env = patch[0]["insert"][0]["config"]["env"]
                state = MemoryHome(Path(env["JIUWEN_MEMORY_HTTP_STATE"]))
                web_ref = {"config_root": str(source_path), "profile": "web"}
                save_snapshot(state, {
                    "at": time.time_ns(), "instances": [{"host": "dsh", "instance": web_ref}],
                })
                log_path = tmp_path / "restart.log"
                with running_http_portal(
                    config, port=port, log_path=log_path, reuse_worker=True,
                ) as app:
                    clients = app.agents()["clients"]
                    desk = next(c for c in clients if c["variant"] == "desktop")
                    assert not desk["found"] and desk["status"] == "unverified"
                    code, options = app.call("agent_import", {
                        "action": "options", "source_key": desk["import_target"],
                    })
                    assert code == 200 and desk["import_target"] == source_key
                    assert options["types"] == ["session_turn"]
                    assert options["source_id"] == selection["source_id"]
                    assert options["job"]["job_id"] == job["job_id"]
                    code, repeated = app.call("agent_import", {
                        "action": "preview", "source_key": source_key, **selection,
                    })
                    assert code == 200 and repeated["already_imported"] == 1, repeated
                    remaining = app.perform("disconnect", target=desk["target"])
                    assert remaining["dsh", "web"]["status"] == "unverified"
                    verified = app.perform(
                        "verify", target=remaining["dsh", "web"]["verify_target"],
                    )
                    assert verified["dsh", "web"]["status"] == "connected"
                    code, result = app.call("agent_import", {
                        "action": "options", "source_key": source_key,
                    })
                    assert code == 200 and result["types"] == ["session_turn"]
                    assert result["job"]["job_id"] == job["job_id"]
        finally:
            model.shutdown()
            worker.join()


def test_http_portal_auto_connect_resumes_on_the_same_instance(tmp_path, monkeypatch):
    (tmp_path / "empty-home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    agent_launcher(tmp_path, "codex")
    default_home = MemoryHome(tmp_path / "resident-default")
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(default_home.root))
    for name in HOST_HOME_VARIABLES:
        monkeypatch.setenv(name, str(tmp_path / name))
    _exclude_desktop_apps(tmp_path)
    config = tmp_path / "auto.yml"
    memory = document_config(tmp_path / "memory")
    # The fixture force-stops the server, so isolate the Agent schedule from Dreaming's lease.
    memory["globals"]["memory_consolidation"] = {"enabled": False}
    config.write_text(yaml.safe_dump({"memory_api": memory}), encoding="utf-8")
    codex = tmp_path / "JIUWEN_CODEX_HOME" / "config.toml"
    codex.parent.mkdir()
    codex.write_text('model = "keep"\n', encoding="utf-8")

    with running_http_portal(config, reuse_worker=True) as browser:
        assert not browser.agents()["auto_connect"]
        selected = browser.perform("enable")["codex", ""]
        assert browser.agents()["auto_connect"] and selected["status"] == "connected"
        launch = tomllib.loads(codex.read_text(encoding="utf-8"))["mcp_servers"]["jiuwen-memory"]
        assert launch["env"]["JIUWEN_MEMORY_HTTP_URL"] == urljoin(browser.base, "/portal/agent-mcp")
        state = MemoryHome(Path(launch["env"]["JIUWEN_MEMORY_HTTP_STATE"]))
        port = urlsplit(browser.base).port
        browser.perform("disconnect", target=selected["target"])
    hermes = tmp_path / "JIUWEN_HERMES_HOME" / "config.yaml"
    agent_launcher(tmp_path, "hermes")
    hermes.parent.mkdir()
    hermes.write_text("model: keep\n", encoding="utf-8")
    record_scan_start(state, time.time() - SCAN_INTERVAL - 1)

    with running_http_portal(config, port=port, reuse_worker=True) as browser:
        deadline = time.monotonic() + 35
        while True:
            cards = {(c["host"], c["variant"]): c for c in browser.agents()["clients"]}
            if cards["hermes", "default"]["status"] == "connected":
                break
            assert time.monotonic() < deadline, cards
            time.sleep(0.15)
        assert cards["codex", ""]["status"] == "disconnected"
        settings = yaml.safe_load(hermes.read_text(encoding="utf-8"))
        launch = settings["mcp_servers"]["jiuwen-memory"]
        assert launch["env"]["JIUWEN_MEMORY_HTTP_URL"] == urljoin(browser.base, "/portal/agent-mcp")
        assert not browser.agents("disable")["auto_connect"]
        assert not load_scan_grant(state).auto_connect
    assert not default_home.service_config.exists() and live_discovery(default_home) is None


def give_test_clients_membership(home, discovery, *, reader=None, reader_role="contributor"):
    """An existing project with an owner and explicit members in the real local service."""
    owner = Scope(org="local", user="fixture-owner")
    token = issue_token()
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    try:
        store.register("fixture-owner", token_digest(token), owner, Role.ADMIN)
        client = ServiceClient(discovery, token)
        project = {"org": "local", "space": "default"}
        code, body = client.post("/v1/get_space", project)
        if code != 200:
            spec = {**project, "owner": asdict(owner)}
            code, body = client.post("/v1/create_space", {"spec": spec})
            assert code == 200, body
        if reader is not None:
            member = {"scope": asdict(reader), "content_role": reader_role}
            code, body = client.post("/v1/add_space_member", {**project, "member": member})
            assert code == 200, body
        for result in probe_all(ScanGrant(allowed=True)).results:
            if result.state != "found":
                continue
            ref = InstanceRef(result.host, **result.instance)
            install = step_install_id(
                home, result.host, org="local", project="default", capture=None, instance=ref,
                profile=ref.profile, edition=ref.edition,
            )
            member = {
                "scope": asdict(install.actor), "content_role": "contributor",
                "governance_role": "manager" if result.host == "codex" else "none",
            }
            code, body = client.post("/v1/add_space_member", {**project, "member": member})
            assert code in {200, 409}, body
    finally:
        store.revoke("fixture-owner")
        store.close()


def test_codex_mcp_writes_only_to_the_portal_that_connected_it(
    workflow_service, tmp_path, monkeypatch,
):
    agent_launcher(tmp_path, "codex")

    selected, discovery = workflow_service
    other = MemoryHome(tmp_path / "other-memory")
    init_home(other, document_root=tmp_path / "other-documents", model=ModelSettings())
    _local_only(other.service_config)
    # The default directory points to a different live instance.
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(other.root))
    codex = tmp_path / "JIUWEN_CODEX_HOME"
    codex.mkdir()
    config = codex / "config.toml"
    config.write_text('model = "keep"\n', encoding="utf-8")

    marker = f"portal routing test {uuid4()}"
    scope = {"org": "local", "space": "default"}
    with running_service(other, tmp_path / "other-resident.log") as other_discovery:
        assert discovery.port != other_discovery.port
        browser = Browser(f"http://127.0.0.1:{discovery.port}")
        browser.bootstrap(operator_url(selected))
        other_browser = Browser(f"http://127.0.0.1:{other_discovery.port}")
        give_test_clients_membership(selected, discovery)

        cards = browser.perform("scan")
        codex_card = browser.perform("connect", target=cards["codex", ""]["target"])["codex", ""]
        assert codex_card["status"] == "connected"
        assert codex_card["verify_target"] == codex_card["target"]

        install_id = codex_card["target"]
        writer = _load_install(selected, install_id).actor
        give_test_clients_membership(other, other_discovery, reader=writer)
        other_token = issue_token()
        tokens = LocalTokenStore(str(other.data_dir / "tokens.db"))
        try:
            tokens.register("test-reader", token_digest(other_token), writer, Role.USER)
        finally:
            tokens.close()
        other_client = ServiceClient(other_discovery, other_token)
        other_browser.bootstrap(other_client.portal_url())
        control = f"other instance control {uuid4()}"
        code, result = other_client.post("/v1/add", {"content": control, "scope": scope})
        assert code == 200, result

        launch = tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]["jiuwen-memory"]
        assert launch["env"]["JIUWEN_MEMORY_HOME"] == str(selected.root.resolve())
        launch["env"].update(
            AGENT_MEMORY_URL=other_browser.base, AGENT_MEMORY_API_KEY=other_token,
        )

        async def write_memory(stderr):
            async with _verified_codex_session(launch, stderr) as mcp:
                result = await mcp.call_tool("agent_memory_add", {"content": marker})
                assert not result.isError, result.content
                payload = json.loads(result.content[0].text)
                assert isinstance(payload, list) and payload, payload

        with (tmp_path / "codex-mcp.log").open("w", encoding="utf-8") as stderr:
            asyncio.run(write_memory(stderr))

        # A personal Portal session can query the installation's writes as their author.
        token = (selected.installs_dir / install_id / "token").read_text().strip()
        selected_reader = Browser(browser.base)
        selected_reader.bootstrap(ServiceClient(discovery, token).portal_url())

        for current, expected, absent in (
            (selected_reader, marker, control), (other_browser, control, marker),
        ):
            status, result = current.call("list", {"extensions": {"personal": {}}})
            assert status == 200, result
            items = json.dumps(result["items"])
            assert expected in items and absent not in items, result


def _create_codex_and_hermes(tmp_path):
    agent_launcher(tmp_path, "codex")
    agent_launcher(tmp_path, "hermes")
    codex = tmp_path / "JIUWEN_CODEX_HOME"
    codex.mkdir()
    (codex / "config.toml").write_text('model = "keep"\n', encoding="utf-8")
    hermes = tmp_path / "JIUWEN_HERMES_HOME" / "profiles" / "work"
    hermes.mkdir(parents=True)
    (hermes / "config.yaml").write_text("model: keep\n", encoding="utf-8")
    return codex, hermes


@pytest.mark.timeout(120)
def test_operator_connects_and_disconnects_in_one_browser_session(
    portal_service, tmp_path, capsys,
):
    home, discovery = portal_service
    base = f"http://127.0.0.1:{discovery.port}"
    browser = Browser(base)
    assert cli.main(["portal", "--home", str(home.root)]) == 0
    url = capsys.readouterr().out.strip()
    assert urlsplit(url).query == "tab=agents"
    with browser.opener.open(url.split("#", 1)[0], timeout=5) as page:
        assert page.status == 200 and b'id="tab-agents"' in page.read()
    browser.bootstrap(url)

    start = browser.agents()
    assert start["availability"] == "ready" and not start["scanned"]
    assert len(start["clients"]) == 6
    assert set(card["status"] for card in start["clients"]) == {"unscanned"}
    route = "/v1/agent_connections"
    # These route and credential checks reject requests before reading their body.
    assert browser.post(route, None, Origin="http://other.invalid")[0] == 404
    assert Browser(base).post(route, None, **{"X-Memory-Portal-Browser": "1"})[0] == 401

    codex, hermes = _create_codex_and_hermes(tmp_path)
    cards = browser.perform("scan")
    assert not load_scan_grant(home).allowed
    assert not (home.run_dir / "agent-discovery.json").exists()
    assert cards["hermes", "default"]["status"] == "available"
    assert cards["hermes", "work"]["status"] == "available"
    assert not (tmp_path / "JIUWEN_DSH_HOME").exists()

    _exclude_desktop_apps(tmp_path)
    give_test_clients_membership(home, discovery)
    cards = browser.perform("connect", target=cards["codex", ""]["target"])
    install_id = cards["codex", ""]["target"]
    assert cards["codex", ""]["status"] == "connected"
    assert cards["hermes", "work"]["status"] == "available"
    assert not load_scan_grant(home).allowed
    assert {"UserPromptSubmit", "Stop"} <= json.loads((codex / "hooks.json").read_bytes())[
        "hooks"
    ].keys()
    assert "mcp_servers.jiuwen-memory" in (codex / "config.toml").read_text()
    token = (home.installs_dir / install_id / "token").read_text().strip()
    ordinary = Browser(base)
    ordinary.bootstrap(ServiceClient(discovery, token).portal_url())
    assert ordinary.agents()["availability"] == "unbound"
    assert ordinary.post(route, {"action": "scan"})[0] == 403
    assert Browser(base).post(route, None, Authorization=f"Bearer {token}")[0] == 404

    # Auto-connect adds both Hermes profiles without replacing the active Codex binding.
    (hermes.parent.parent / "memories").mkdir()
    cards = browser.perform("enable")
    assert browser.agents()["auto_connect"]
    assert cards["codex", ""]["target"] == install_id
    assert {key for key, card in cards.items() if card["status"] == "connected"} == {
        ("codex", ""), ("hermes", "work"), ("hermes", "default"),
    }
    assert "jiuwen-memory" in yaml.safe_load((hermes / "config.yaml").read_text())["mcp_servers"]
    root_config = hermes.parent.parent / "config.yaml"
    assert cards["hermes", "default"]["target"] in root_config.read_text()
    work_id = cards["hermes", "work"]["target"]
    work_dir = home.installs_dir / work_id
    assert not json.loads((work_dir / "install.json").read_bytes())["sync"]
    work_token = (work_dir / "token").read_text(encoding="utf-8").strip()
    cards = browser.perform("disconnect", target=work_id)
    assert cards["hermes", "work"]["status"] == "disconnected"
    assert cards["hermes", "default"]["target"] in root_config.read_text()
    cards = browser.perform("enable")
    assert cards["codex", ""]["target"] == install_id
    assert cards["hermes", "work"]["status"] == "disconnected"
    assert not browser.agents("disable")["auto_connect"]
    cards = browser.perform("connect", target=cards["hermes", "work"]["target"])
    assert cards["codex", ""]["status"] == cards["hermes", "work"]["status"] == "connected"
    assert cards["hermes", "work"]["target"] == work_id
    assert (work_dir / "token").read_text(encoding="utf-8").strip() != work_token
    assert Browser(base).post(
        "/portal/api/launch", None, Authorization=f"Bearer {work_token}",
    )[0] == 401
    assert (home.installs_dir / install_id / "token").read_text().strip() == token
    assert not load_scan_grant(home).dismissed


def test_cli_scan_reconnects_a_portal_disconnected_agent(
    portal_service, tmp_path, monkeypatch, capsys
):
    (tmp_path / "empty-home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    agent_launcher(tmp_path, "codex")
    _exclude_desktop_apps(tmp_path)
    home, discovery = portal_service
    codex = tmp_path / "JIUWEN_CODEX_HOME"
    codex.mkdir()
    config_file = codex / "config.toml"
    original = 'model = "fixture-offline"\n'
    config_file.write_text(original, encoding="utf-8")
    browser = Browser(f"http://127.0.0.1:{discovery.port}")
    assert cli.main(["portal", "--home", str(home.root)]) == 0
    browser.bootstrap(capsys.readouterr().out.strip())
    give_test_clients_membership(home, discovery)
    cards = browser.perform("scan")
    cards = browser.perform("connect", target=cards["codex", ""]["target"])
    assert cards["codex", ""]["status"] == "connected"
    codex_id = cards["codex", ""]["target"]
    token_file = home.installs_dir / codex_id / "token"
    original_token = token_file.read_text(encoding="utf-8").strip()

    args = ["scan", "run", "--yes", "--dry-run", "--home", str(home.root)]
    assert cli.main(args) == 0
    output = capsys.readouterr().out
    assert "scan: 1 instance(s) detected, 0 to connect, 1 only listed" in output
    assert f"found: codex config_root={codex}" in output
    assert "  connection: connected" in output
    assert f"  install: {codex_id}" in output

    cards = browser.perform("disconnect", target=codex_id)
    assert cards["codex", ""]["status"] == "disconnected"
    assert config_file.read_text(encoding="utf-8").strip() == original.strip()
    assert cli.main(args) == 0
    output = capsys.readouterr().out
    assert "scan: 1 instance(s) detected, 0 to connect, 1 only listed" in output
    assert f"found: codex config_root={codex}" in output
    assert "  connection: ignored" in output

    save_scan_grant(home, ScanGrant(allowed=True, auto_connect=True))
    hermes = tmp_path / "JIUWEN_HERMES_HOME"
    agent_launcher(tmp_path, "hermes")
    hermes.mkdir()
    (hermes / "config.yaml").write_text("model: offline\n", encoding="utf-8")
    assert cli.main(["scan", "run", "--background", "--home", str(home.root)]) == 0
    capsys.readouterr()
    codex_record = _load_install(home, codex_id)
    assert codex_record is not None and codex_record.state == "disconnected"
    hermes_records = []
    for path in home.installs_dir.glob("*/install.json"):
        record = _load_install(home, path.parent.name)
        if record is not None and record.host == "hermes":
            hermes_records.append(record)
    assert [record.state for record in hermes_records] == ["connected"]

    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")
    assert cli.main(["scan", "run", "--home", str(home.root)]) == 0
    capsys.readouterr()
    reconnected = _load_install(home, codex_id)
    assert reconnected is not None and reconnected.state == "connected"
    assert token_file.read_text(encoding="utf-8").strip() != original_token
    assert Browser(browser.base).post(
        "/portal/api/launch", None, Authorization=f"Bearer {original_token}",
    )[0] == 401
    grant = load_scan_grant(home)
    codex_key = instance_key("codex", {"config_root": str(codex.resolve())})
    assert codex_key not in grant.dismissed and codex_key in grant.included
    cards = browser.perform("scan")
    assert cards["codex", ""]["status"] == "connected"
    assert cards["codex", ""]["target"] == codex_id


@pytest.fixture
def task_document_model():
    calls = []

    class Model(BaseHTTPRequestHandler):
        def do_post(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            turn = request["messages"][-1]["content"]
            calls.append((request["model"], turn))
            category = "long_term_memory" if "Release policy" in turn else "daily_memory"
            body = json.dumps({"choices": [{"message": {"content": category}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    setattr(Model, "do_POST", Model.do_post)

    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as model:
        thread = Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{model.server_port}/v1", calls
        finally:
            model.shutdown()
            thread.join()


def test_bound_swarm_capture_reaches_project_documents_and_portal(
    tmp_path, monkeypatch, task_document_model,
):
    endpoint, model_calls = task_document_model
    for variable in HOST_HOME_VARIABLES:
        monkeypatch.setenv(variable, str(tmp_path / variable))
    home = MemoryHome(tmp_path / "memory")
    documents = tmp_path / "documents"
    init_home(home, document_root=documents, model=ModelSettings())
    _local_only(home.service_config)
    settings = yaml.safe_load(home.service_config.read_text(encoding="utf-8"))
    settings["memory_api"]["globals"]["memory_consolidation"] = {"enabled": False}
    settings["memory_api"]["llm"]["default"] = {"target": "openai", "params": {
        "llm_base_url": endpoint, "llm_model": "task-classifier", "llm_api_key": "fixture-key",
    }}
    home.service_config.write_text(yaml.safe_dump(settings), encoding="utf-8")
    install = step_install_id(
        home, "jiuwenswarm", capture=None, project="default", org="local",
        instance=InstanceRef("jiuwenswarm", str(tmp_path / "swarm-config")),
    )
    token = step_token(home, install)
    step_connector(home, install)
    _update_record(home, install, state=STATE_CONNECTED)

    def model(name, key):
        return {
            "llm.default.target": "openai",
            "llm.default.params.llm_base_url": endpoint,
            "llm.default.params.llm_model": name,
            "llm.default.params.llm_api_key": key,
        }

    with running_service(home, tmp_path / "resident.log") as discovery:
        give_test_clients_membership(home, discovery, reader=install.actor)
        client = ServiceClient(discovery, token)
        assert client.update_model_defaults(model("saved-default", "persisted-fixture-key"))[
            "applied"
        ]
        raw_config = home.service_config.read_text(encoding="utf-8")
        assert "saved-default" in raw_config and "persisted-fixture-key" not in raw_config
        scope = {"org": "local", "space": "default"}
        route = "/v1/continuity_task"
        status, task = client.post(route, {"scope": scope, "request": {
            "operation": "create", "request_id": "create-report", "title": "Report",
        }})
        assert status == 200, task
        status, binding = client.post(route, {"scope": scope, "request": {
            "operation": "bind", "request_id": "bind-report", "task_id": task["task_id"],
            "expected_revision": task["revision"], "connector_id": install.connector_id,
            "context_id": "report-session",
        }})
        assert status == 200, binding
        for turn_id, prompt, answer in (
            ("first-chapter", "Record report progress", "Finished the first draft"),
            ("release-policy", "Release policy", "Every release requires two reviewers"),
        ):
            turn = {
                "host_session_id": "report-session", "turn_id": turn_id,
                "prompt": prompt, "project": "default",
            }
            status, recall = client.post("/local/hook/recall", turn)
            assert status == 200, recall
            payload = {**turn, "answer": answer}
            if turn_id == "first-chapter":
                payload["request_model"] = model("session-choice", "session-fixture-key")
            status, capture = client.post("/local/hook/capture", payload)
            assert status == 200 and capture["status"] == "committed", capture
        assert len(model_calls) == 2
        assert [name for name, _ in model_calls] == ["session-choice", "saved-default"]
        project_docs = documents / "memory" / "default"
        diaries = list((project_docs / "daily_memory").glob("*.md"))
        assert len(diaries) == 1
        assert "Finished the first draft" in diaries[0].read_text(encoding="utf-8")
        assert "Every release requires two reviewers" in (
            project_docs / "MEMORY.md"
        ).read_text(encoding="utf-8")

        browser = Browser(f"http://127.0.0.1:{discovery.port}")
        browser.bootstrap(client.portal_url())
        status, page = browser.call("list", {"extensions": {"personal": {
            "source": "jiuwenswarm", "project": "default", "memory_class": "daily_memory",
        }}})
        assert status == 200 and page["count"] == 1, page
        assert page["items"][0]["system_metadata"]["continuity_task"] == task["task_id"]

    with running_service(home, tmp_path / "restarted.log") as discovery:
        client = ServiceClient(discovery, token)
        turn = {
            "host_session_id": "report-session", "turn_id": "after-restart",
            "prompt": "Continue the report", "project": "default",
        }
        assert client.post("/local/hook/recall", turn)[0] == 200
        status, capture = client.post(
            "/local/hook/capture", {**turn, "answer": "Second draft is ready"},
        )
        assert status == 200 and capture["status"] == "committed", capture
        assert [name for name, _ in model_calls] == [
            "session-choice", "saved-default", "saved-default",
        ]


def test_operator_portal_can_bind_an_installation_without_elevating_its_role(service):
    home, discovery = service
    actor = Scope(org="local", user="workswarm-owner")
    target = Installation(
        "jiuwenswarm-test",
        "jiuwenswarm",
        "jiuwenswarm-test",
        actor,
        "default",
        state="connected",
    )
    _write_record(home, target)
    token = step_token(home, target)
    give_test_clients_membership(home, discovery, reader=actor)
    marker = f"WorkSwarm operator target {uuid4()}"
    status, result = ServiceClient(discovery, token).post(
        "/v1/add",
        {"content": marker, "scope": {"org": "local", "space": "default"}},
    )
    assert status == 200, result

    url = operator_url(home, target_install_id=target.install_id, agent="jiuwenswarm")
    assert urlsplit(url).query == "tab=agents"

    operator_token = (
        home.run_dir / "portal-operator" / target.install_id / "token"
    ).read_text(encoding="utf-8").strip()
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    try:
        principal = store.principal_for_install(f"portal-operator:{target.install_id}")
        assert principal is not None
        assert principal.role is Role.USER
        assert store.resolve(operator_token).role is Role.USER
    finally:
        store.close()

    browser = Browser(f"http://127.0.0.1:{discovery.port}")
    browser.bootstrap(url)
    assert browser.agents()["availability"] == "ready"
    code, page = browser.call("list", personal_list())
    assert code == 200, page
    assert marker in json.dumps(page)

    standalone = Browser(f"http://127.0.0.1:{discovery.port}")
    standalone.bootstrap(operator_url(home))
    assert standalone.agents()["availability"] == "ready"
    code, page = standalone.call("list", personal_list())
    assert code == 200, page
    # The standalone Operator management view also sees the target installation's memory.
    assert marker in json.dumps(page)

    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    try:
        store.revoke(target.install_id)
    finally:
        store.close()
    assert browser.call("list", personal_list())[0] == 403


def test_targeted_operator_task_memory_is_project_bound(task_memory_scenario):
    scenario = task_memory_scenario
    target = _target_browser(scenario, write_target=False)

    status, catalog = target.call("task_memory_catalog", {})
    assert status == 200, catalog
    tasks = catalog.get("tasks")
    assert isinstance(tasks, dict)
    assert tasks.get("count") == 1
    items = tasks.get("items")
    assert isinstance(items, list)
    assert {item.get("space") for item in items} == {"alpha"}

    status, search = target.call(
        "task_memory_catalog",
        {"query": scenario.bravo.marker, "search_records": True},
    )
    assert status == 200, search
    hits = search.get("record_hits")
    assert isinstance(hits, dict)
    assert hits.get("count") == 0
    assert target.call(
        "task_memory_records",
        {"task_id": scenario.bravo.task_id, "space": scenario.bravo.name},
    )[0] == 403

    status, records = target.call(
        "task_memory_records", {"task_id": scenario.alpha.task_id},
    )
    assert status == 200, records
    assert records.get("memory_count") == 1
    record_items = records.get("items")
    assert isinstance(record_items, list) and record_items
    record_key = record_items[0].get("record_key")
    assert isinstance(record_key, str)
    status, detail = target.call(
        "task_memory_record",
        {"task_id": scenario.alpha.task_id, "record_key": record_key},
    )
    assert status == 200, detail
    assert scenario.alpha.marker in detail.get("content", "")

    _update_record(scenario.home, scenario.alpha.install, project="bravo")
    assert target.call("task_memory_catalog", {})[0] == 403


def test_standalone_operator_task_memory_aggregates_projects(task_memory_scenario):
    scenario = task_memory_scenario
    standalone = Browser(f"http://127.0.0.1:{scenario.discovery.port}")
    standalone.bootstrap(operator_url(scenario.home))

    status, aggregate = standalone.call("task_memory_catalog", {})
    assert status == 200, aggregate
    tasks = aggregate.get("tasks")
    assert isinstance(tasks, dict)
    assert tasks.get("count") == 2
    items = tasks.get("items")
    assert isinstance(items, list)
    assert {item.get("space") for item in items} == {"alpha", "bravo"}

    status, search = standalone.call(
        "task_memory_catalog",
        {"query": scenario.bravo.marker, "search_records": True},
    )
    assert status == 200, search
    hits = search.get("record_hits")
    assert isinstance(hits, dict)
    assert hits.get("count") == 1
    hit_items = hits.get("items")
    assert isinstance(hit_items, list) and hit_items
    record_key = hit_items[0].get("record_key")
    assert isinstance(record_key, str)

    target = _target_browser(scenario)
    assert target.call(
        "task_memory_record",
        {
            "task_id": scenario.bravo.task_id,
            "space": scenario.bravo.name,
            "record_key": record_key,
        },
    )[0] == 403


def test_targeted_operator_task_memory_requires_live_install(task_memory_scenario):
    scenario = task_memory_scenario
    target = _target_browser(scenario)

    store = LocalTokenStore(str(scenario.home.data_dir / "tokens.db"))
    try:
        store.revoke(scenario.alpha.install.install_id)
    finally:
        store.close()
    assert target.call("task_memory_catalog", {})[0] == 403

    step_token(scenario.home, scenario.alpha.install)
    assert target.call("task_memory_catalog", {})[0] == 200


def test_targeted_operator_task_memory_rejects_disconnected_install(task_memory_scenario):
    scenario = task_memory_scenario
    target = _target_browser(scenario)

    disconnect(scenario.home, scenario.alpha.install.install_id)
    _wait_for_browser_status(target, 403)


def test_operator_connects_dsh_web_added_after_default_cli_install(
    portal_service, tmp_path, capsys,
):
    agent_launcher(tmp_path, "dsh")
    home, discovery = portal_service
    profiles = tmp_path / "JIUWEN_DSH_HOME" / "profiles"
    desktop = profiles / "desktop"
    desktop.mkdir(parents=True)
    (desktop / "cordis.yml").write_text("[]\n", encoding="utf-8")
    assert cli.main(["connect", "dsh", "--yes", "--home", str(home.root)]) == 0
    capsys.readouterr()
    desktop_patch = (desktop / "cordis.patch.yml").read_bytes()

    web = profiles / "web"
    web.mkdir()
    (web / "cordis.yml").write_text("[]\n", encoding="utf-8")
    browser = Browser(f"http://127.0.0.1:{discovery.port}")
    assert cli.main(["portal", "--home", str(home.root)]) == 0
    browser.bootstrap(capsys.readouterr().out.strip())
    # Upgrade a pre-verification installation without reinstalling or rotating its token.
    record_path = next(home.installs_dir.glob("*/install.json"))
    record = json.loads(record_path.read_bytes())
    del record["mcp_check"]
    record_path.write_text(json.dumps(record), encoding="utf-8")
    token_path = record_path.with_name("token")
    token = token_path.read_bytes()
    cards = browser.perform("scan")
    desktop_id = cards["dsh", "desktop"]["target"]
    assert cards["dsh", "desktop"]["status"] == "unverified"
    assert desktop_id.encode() in desktop_patch
    patch_file = desktop / "cordis.patch.yml"
    original = yaml.safe_load(desktop_patch)
    original[0]["insert"][0]["config"]["args"] = ["-m", "other_module"]
    patch_file.write_text(yaml.safe_dump(original), encoding="utf-8")
    cards = browser.perform("verify", target=desktop_id,
                            expected_issues=["connect_failed:dsh:mcp_config_changed"])
    assert cards["dsh", "desktop"]["status"] == "failed"
    assert cards["dsh", "desktop"]["issue"] == "mcp_config_changed"
    patch_file.write_bytes(desktop_patch)
    cards = browser.perform("verify", target=desktop_id)
    assert cards["dsh", "desktop"]["status"] == "connected"
    assert token_path.read_bytes() == token and patch_file.read_bytes() == desktop_patch
    assert cards["dsh", "web"]["status"] == "available"

    cards = browser.perform("connect", target=cards["dsh", "web"]["target"])
    web_id = cards["dsh", "web"]["target"]
    assert cards["dsh", "web"]["status"] == "connected"
    assert web_id != desktop_id and web_id in (web / "cordis.patch.yml").read_text()
    assert (desktop / "cordis.patch.yml").read_bytes() == desktop_patch


@pytest.mark.timeout(180)
def test_portal_replaces_codex_settings_after_local_service_is_redeployed(tmp_path, monkeypatch):
    agent_launcher(tmp_path, "codex")
    codex = tmp_path / "JIUWEN_CODEX_HOME"
    codex.mkdir()
    config = codex / "config.toml"
    config.write_text('model = "keep"\n', encoding="utf-8")
    hooks = codex / "hooks.json"
    key = ("codex", "")

    with _local_service(tmp_path, monkeypatch) as (home, discovery):
        browser = Browser(f"http://127.0.0.1:{discovery.port}")
        browser.bootstrap(operator_url(home))
        target = browser.perform("scan")[key]["target"]
        old = browser.perform("connect", target=target)[key]
        assert old["status"] == "connected"
        assert old["target"] in hooks.read_text(encoding="utf-8")
    # Windows may signal the venv launcher before its child releases the directory.
    deadline = time.monotonic() + 5
    while True:
        try:
            home.root.rename(tmp_path / "retired-memory")
            break
        except PermissionError as exc:
            if getattr(exc, "winerror", None) != 32 or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)

    with _local_service(tmp_path, monkeypatch) as (home, discovery):
        browser = Browser(f"http://127.0.0.1:{discovery.port}")
        browser.bootstrap(operator_url(home))
        target = browser.perform("scan")[key]["target"]
        new = browser.perform("connect", target=target)[key]
        assert new["status"] == "connected" and new["target"] != old["target"]
        actual = tomllib.loads(config.read_text(encoding="utf-8"))
        assert actual["model"] == "keep"
        launch = actual["mcp_servers"]["jiuwen-memory"]
        assert launch["env"]["JIUWEN_MEMORY_INSTALL"] == new["target"]
        assert Path(launch["env"]["JIUWEN_MEMORY_HOME"]) == home.root.resolve()
        assert old["target"] not in hooks.read_text(encoding="utf-8")
        assert new["target"] in hooks.read_text(encoding="utf-8")


@pytest.mark.timeout(180)
def test_dsh_web_becomes_ready_and_reconnects_without_service_restart(
    tmp_path, monkeypatch, capsys
):
    for variable in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(variable, str(tmp_path / variable.casefold()))
    with _local_service(tmp_path, monkeypatch) as (home, discovery):
        web = tmp_path / "JIUWEN_DSH_HOME" / "profiles" / "web"
        web.mkdir(parents=True)
        browser = Browser(f"http://127.0.0.1:{discovery.port}")
        assert cli.main(["portal", "--home", str(home.root)]) == 0
        browser.bootstrap(capsys.readouterr().out.strip())

        cards = browser.perform("scan")
        assert cards["dsh", "web"]["status"] == "not_ready"
        assert cards["dsh", "web"]["issue"] == "installation_unverified"
        assert not cards["dsh", "web"]["target"]

        agent_launcher(tmp_path, "dsh")
        cards = browser.perform("scan")
        assert cards["dsh", "web"]["status"] == "available"
        cards = browser.perform("connect", target=cards["dsh", "web"]["target"])
        assert cards["dsh", "web"]["status"] == "connected"
        install_id = cards["dsh", "web"]["target"]

        cards = browser.perform("disconnect", target=install_id)
        assert cards["dsh", "web"]["status"] == "disconnected"
        # This test runs the background scan itself. Don't schedule a second one during switchback.
        record_scan_start(home)
        save_scan_grant(home, ScanGrant(allowed=True, auto_connect=True))
        assert cli.main(["scan", "run", "--background", "--home", str(home.root)]) == 0
        capsys.readouterr()
        record = _load_install(home, install_id)
        assert record is not None and record.state == "disconnected"

        cards = browser.perform("scan")
        assert cards["dsh", "web"]["status"] == "disconnected"
        cards = browser.perform("connect", target=cards["dsh", "web"]["target"])
        assert cards["dsh", "web"]["status"] == "connected"
        assert cards["dsh", "web"]["target"] == install_id

        with _local_service(tmp_path, monkeypatch, prefix="other-") as other_service:
            other_home, other_discovery = other_service
            other = Browser(f"http://127.0.0.1:{other_discovery.port}")
            assert cli.main(["portal", "--home", str(other_home.root)]) == 0
            other.bootstrap(capsys.readouterr().out.strip())
            key = ("dsh", "web")
            target = other.perform("scan")[key]["target"]
            switched = other.perform(
                "connect", target=target, confirm_replacement=True
            )[key]
            assert switched["status"] == "connected" and switched["target"] != install_id
            patch_path = web / "cordis.patch.yml"
            switch_patch = yaml.safe_load(patch_path.read_text(encoding="utf-8"))
            assert len(switch_patch) == 1 and len(switch_patch[0]["insert"]) == 1
            config = switch_patch[0]["insert"][0]["config"]
            assert Path(config["env"]["JIUWEN_MEMORY_HOME"]) == other_home.root.resolve()

            current = browser.perform("status")[key]
            assert current["status"] == "not_connected" and "verify_target" not in current
            restored = browser.perform(
                "connect", target=current["target"], confirm_replacement=True
            )[key]
            assert restored["status"] == "connected" and restored["target"] == install_id
            switch_patch = yaml.safe_load(patch_path.read_text(encoding="utf-8"))
            assert len(switch_patch) == 1 and len(switch_patch[0]["insert"]) == 1
            config = switch_patch[0]["insert"][0]["config"]
            assert Path(config["env"]["JIUWEN_MEMORY_HOME"]) == home.root.resolve()
            assert other.perform("status")[key]["status"] == "not_connected"


def test_portal_reconnect_reuses_proven_disconnected_residue(workflow_service, tmp_path):
    agent_launcher(tmp_path, "hermes")
    home, discovery = workflow_service
    profile = Path(os.environ["JIUWEN_HERMES_HOME"]) / "profiles" / "work"
    profile.mkdir(parents=True)
    config = profile / "config.yaml"
    config.write_text("model: keep\n", encoding="utf-8")
    browser = Browser(f"http://127.0.0.1:{discovery.port}")
    browser.bootstrap(operator_url(home))

    cards = browser.perform("scan")
    cards = browser.perform("connect", target=cards["hermes", "work"]["target"])
    install_id = cards["hermes", "work"]["target"]
    token_path = home.installs_dir / install_id / "token"
    old_token = token_path.read_bytes()
    previous = _load_install(home, install_id)
    assert previous is not None
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    try:
        store.revoke(install_id)
    finally:
        store.close()
    _update_record(home, previous, state="disconnected")

    cards = browser.perform("scan")
    assert cards["hermes", "work"]["status"] == "disconnected"
    residue = config.read_text(encoding="utf-8")
    cards = browser.perform("connect", target=cards["hermes", "work"]["target"])

    assert cards["hermes", "work"]["status"] == "connected"
    assert cards["hermes", "work"]["target"] == install_id
    assert config.read_text(encoding="utf-8") == residue
    assert token_path.read_bytes() != old_token


@pytest.mark.timeout(120)
def test_dsh_portal_profiles_are_not_reinstalled_by_default_cli_connect(portal_service, tmp_path):
    _exclude_desktop_apps(tmp_path, allow_dsh=True)
    agent_launcher(tmp_path, "dsh")
    home, discovery = portal_service
    root = tmp_path / "JIUWEN_DSH_HOME"
    for profile in ("desktop", "dsh-tui", "web"):
        directory = root / "profiles" / profile
        directory.mkdir(parents=True)
        (directory / "cordis.yml").write_text("[]\n", encoding="utf-8")

    browser = Browser(f"http://127.0.0.1:{discovery.port}")
    browser.bootstrap(operator_url(home))
    cards = browser.perform("enable")
    assert ("dsh", "dsh-tui") not in cards
    assert not (root / "profiles" / "dsh-tui" / "cordis.patch.yml").exists()
    for profile in ("desktop", "web"):
        card = cards["dsh", profile]
        assert card["status"] == "connected"
        assert card["target"] in (root / "profiles" / profile / "cordis.patch.yml").read_text()
    desktop_id = cards["dsh", "desktop"]["target"]
    cards = browser.perform("disconnect", target=desktop_id)
    assert cards["dsh", "desktop"]["status"] == "disconnected"
    cards = browser.perform("connect", target=cards["dsh", "desktop"]["target"])
    assert cards["dsh", "desktop"]["status"] == "connected"
    assert cards["dsh", "desktop"]["target"] == desktop_id

    records = list(home.installs_dir.glob("*/install.json"))
    assert len(records) == 2
    before = {
        record.parent.name: (
            record.read_bytes(),
            record.with_name("token").read_bytes(),
        )
        for record in records
    }
    patches = {
        profile: (root / "profiles" / profile / "cordis.patch.yml").read_bytes()
        for profile in ("desktop", "web")
    }

    assert cli.main(["connect", "dsh", "--yes", "--home", str(home.root)]) == 0

    assert {
        record.parent.name: (
            record.read_bytes(),
            record.with_name("token").read_bytes(),
        )
        for record in home.installs_dir.glob("*/install.json")
    } == before
    assert {
        profile: (root / "profiles" / profile / "cordis.patch.yml").read_bytes()
        for profile in ("desktop", "web")
    } == patches


def test_operator_and_background_scan_use_native_homes(
    workflow_service, tmp_path, monkeypatch, capsys,
):
    agent_launcher(tmp_path, "codex")
    agent_launcher(tmp_path, "hermes")
    agent_launcher(tmp_path, "dsh")
    agent_launcher(tmp_path, "workbuddy")
    home, discovery = workflow_service
    codex, hermes = tmp_path / "native-codex", tmp_path / "native-hermes"
    dsh, workbuddy = tmp_path / "native-dsh", tmp_path / "native-workbuddy"
    for override, native, directory in (
        ("JIUWEN_CODEX_HOME", "CODEX_HOME", codex),
        ("JIUWEN_HERMES_HOME", "HERMES_HOME", hermes),
        ("JIUWEN_DSH_HOME", "DSH_HOME", dsh),
        ("JIUWEN_WORKBUDDY_HOME", "WORKBUDDY_CONFIG_DIR", workbuddy),
    ):
        directory.mkdir()
        monkeypatch.delenv(override)
        monkeypatch.setenv(native, str(directory))
    (codex / "auth.json").write_text("{}", encoding="utf-8")
    (hermes / "config.yaml").write_text("model: offline\n", encoding="utf-8")
    (dsh / "profiles" / "desktop").mkdir(parents=True)
    (workbuddy / "settings.json").write_text("{}", encoding="utf-8")

    browser = Browser(f"http://127.0.0.1:{discovery.port}")
    assert cli.main(["portal", "--home", str(home.root)]) == 0
    browser.bootstrap(capsys.readouterr().out.strip())
    cards = browser.perform("scan")
    expected = {
        ("codex", ""): codex / "config.toml",
        ("hermes", "default"): hermes / "config.yaml",
        ("dsh", "desktop"): dsh / "profiles" / "desktop" / "cordis.patch.yml",
        ("workbuddy", "community"): workbuddy / "mcp.json",
    }
    assert all(cards[key]["status"] == "available" for key in expected)

    cli_home = ["--home", str(home.root)]
    assert cli.main(["scan", "auto-connect", "off", *cli_home]) == 0
    assert cli.main(["scan", "run", "--yes", *cli_home]) == 0
    # With automatic connections disabled, listing must not connect clients.
    # Explicit CLI connections still use the native homes selected by this shell.
    for host, _variant in expected:
        assert cli.main(["connect", host, "--yes", *cli_home]) == 0
    result = subprocess.run(
        [sys.executable, "-m", "jiuwen_memory_entry.local.cli", "scan", "run",
         "--background", *cli_home],
        env=service_env(home), stdin=subprocess.DEVNULL, capture_output=True, timeout=90,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    for path in expected.values():
        assert str(path.parent).encode() in result.stdout
    cards = browser.perform("scan")
    for key, path in expected.items():
        assert cards[key]["status"] == "connected", key
        assert cards[key]["target"] in path.read_text(encoding="utf-8")


def test_codex_oversized_recovery_preserves_imported_turns(service_home, tmp_path, monkeypatch):
    class Model(BaseHTTPRequestHandler):
        def handle_post(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompt = data["messages"][-1]["content"]
            source = re.search(r"(?m)^\[ID: ([^\]\r\n]+)\]", prompt)
            marker = re.search(r"codex-recovery-(first|second)", prompt)
            candidates = []
            if source and marker:
                candidates.append({
                    "source_id": source[1], "target": "fact", "tier": "semantic",
                    "memory_class": "long_term_memory", "confidence": 0.95,
                    "content": f"Verified codex-recovery-{marker[1]}.", "tags": ["test"],
                })
            raw = json.dumps({"choices": [{"message": {"content": json.dumps(candidates)}}]})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw.encode())

    setattr(Model, "do_POST", Model.handle_post)
    agent_launcher(tmp_path, "codex")
    root = tmp_path / "JIUWEN_CODEX_HOME"
    rollout = root / "sessions" / "rollout-recovery.jsonl"
    rollout.parent.mkdir(parents=True)

    def event(role, text):
        return {"type": "response_item", "payload": {"type": "message", "role": role,
                "content": [{"type": "input_text" if role == "user" else "output_text",
                             "text": text}]}}

    def write(oversized):
        events = [event("user", "codex-recovery-first"), event("assistant", "answer one"),
                  event("user", "x" * (16 * 1024 * 1024 + 1) if oversized
                        else "codex-recovery-second"), event("assistant", "answer two")]
        rollout.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")

    write(True)
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as model:
        settings = yaml.safe_load(service_home.service_config.read_text(encoding="utf-8"))
        settings["memory_api"].update({
            "llm": {"default": {"target": "openai", "params": {
                "llm_base_url": f"http://127.0.0.1:{model.server_port}/v1",
                "llm_model": "local-test", "llm_api_key": "local-test",
            }}},
            "extractor": {"default": {"target": "agent_llm", "params": {"llm": "default"}}},
        })
        service_home.service_config.write_text(yaml.safe_dump(settings), encoding="utf-8")
        thread = Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            with _run_workflow(
                service_home, tmp_path / "recovery.log", monkeypatch,
            ) as (home, discovery):
                give_test_clients_membership(home, discovery)
                browser = Browser(f"http://127.0.0.1:{discovery.port}")
                browser.bootstrap(operator_url(home))
                source_key = browser.perform("scan")["codex", ""]["import_target"]

                def request(action, **fields):
                    code, result = browser.call("agent_import", {
                        "action": action, "source_key": source_key, **fields,
                    })
                    assert code == 200, result
                    return result

                def finish(plan_id):
                    job = request("apply", plan_id=plan_id)["job"]
                    deadline = time.monotonic() + 20
                    while job["state"] in {"queued", "running"}:
                        assert time.monotonic() < deadline, job
                        time.sleep(0.05)
                        job = request("status", job_id=job["job_id"])["job"]
                    return job

                options = request("options")
                first = request("preview", source_id=options["source_id"], types=["session_turn"])
                assert (first["added"], first["truncated"]) == (1, 1), first
                job = finish(first["plan_id"])
                assert (job["state"], job["truncated"], job["created_memories"]) == (
                    "complete", 1, 1,
                ), job
                status, before = browser.call("list", personal_list(source="codex"))
                assert status == 200 and before["count"] == 1, before
                old_id = before["items"][0]["id"]
                repeated = request(
                    "preview", source_id=options["source_id"], types=["session_turn"],
                )
                assert (repeated["added"], repeated["already_imported"], repeated["truncated"]) == (
                    0, 1, 1,
                ), repeated
                write(False)
                second = request("preview", source_id=options["source_id"], types=["session_turn"])
                assert (second["added"], second["updated"], second["already_imported"],
                        second["truncated"]) == (1, 0, 1, 0), second
                job = finish(second["plan_id"])
                assert (job["state"], job["created_memories"]) == ("complete", 1), job
                status, after = browser.call("list", personal_list(source="codex"))
                assert status == 200 and after["count"] == 2, after
                assert old_id in [item["id"] for item in after["items"]]
        finally:
            model.shutdown()
            thread.join(timeout=5)


def test_operator_import_requires_an_initialized_default_space(workflow_service, tmp_path):
    home, discovery = workflow_service
    agent_launcher(tmp_path, "codex")
    root = tmp_path / "JIUWEN_CODEX_HOME"
    source = root / "memories" / "facts.md"
    source.parent.mkdir(parents=True)
    source.write_text("# Facts\n\n- Requires an existing shared space.\n", encoding="utf-8")

    browser = Browser(f"http://127.0.0.1:{discovery.port}")
    browser.bootstrap(operator_url(home))
    cards = browser.perform("scan")
    source_key = cards["codex", ""]["import_target"]

    def request(action, **fields):
        return browser.call("agent_import", {
            "action": action, "source_key": source_key, **fields,
        })

    code, options = request("options")
    assert code == 200, options
    code, preview = request(
        "preview", source_id=options["source_id"], types=["fact"],
    )
    assert code == 200 and preview["plan_id"], preview
    code, rejected = request("apply", plan_id=preview["plan_id"])
    assert code == 400, rejected
    assert rejected["error"] == "SpaceUnavailableError"
    assert not (home.data_dir / "local_sync.db").exists()

    token = issue_token()
    with closing(LocalTokenStore(str(home.data_dir / "tokens.db"))) as store:
        store.register(
            "space-absence-check",
            token_digest(token),
            Scope(org="local", user="space-absence-check"),
            Role.ADMIN,
        )
    status, _ = ServiceClient(discovery, token).post(
        "/v1/get_space", {"org": "local", "space": "default"},
    )
    assert status in {403, 404}
    owner = Scope(org="local", user="space-absence-check")
    status, created = ServiceClient(discovery, token).post(
        "/v1/create_space", {"spec": {"org": "local", "space": "default", "owner": asdict(owner)}},
    )
    assert status == 200, created
    code, accepted = request("apply", plan_id=preview["plan_id"])
    assert code == 200, accepted
    assert accepted["job"]["job_id"] == preview["plan_id"]


@pytest.mark.parametrize("host, edition, existing_space", [
    ("codex", "", False), ("workbuddy", "community", True),
])
def test_operator_portal_imports_history_into_the_default_space(
    workflow_service, tmp_path, host, edition, existing_space,
):
    home, discovery = workflow_service
    target = Installation(
        "jiuwenswarm-import-target",
        "jiuwenswarm",
        "jiuwenswarm-import-target",
        Scope(org="local", user="workswarm-import-owner"),
        "default",
        state=STATE_CONNECTED,
    )
    if host == "workbuddy":
        agent_launcher(tmp_path, "workbuddy")
        root = tmp_path / "JIUWEN_WORKBUDDY_HOME"
        root.mkdir()
        (root / "MEMORY.md").write_text("- Unselected user fact", encoding="utf-8")
        source = tmp_path / "workbuddy-project" / ".workbuddy" / "memory" / "MEMORY.md"
        source.parent.mkdir(parents=True)
    else:
        agent_launcher(tmp_path, "codex")
        root = tmp_path / "JIUWEN_CODEX_HOME"
        (root / "memories").mkdir(parents=True)
        (root / "config.toml").write_text('model = "keep"\n', encoding="utf-8")
        source = root / "memories" / "facts.md"
        rollout = root / "sessions" / "rollout-large.jsonl"
        rollout.parent.mkdir(parents=True)
        answer = "x" * 9000
        with rollout.open("w", encoding="utf-8") as stream:
            for index in range(240):
                for role, part, text in (
                    ("user", "input_text", f"question {index}"),
                    ("assistant", "output_text", answer),
                ):
                    event = {
                        "type": "response_item",
                        "payload": {
                            "type": "message", "role": role,
                            "content": [{"type": part, "text": text}],
                        },
                    }
                    stream.write(json.dumps(event) + "\n")
                    if index == 0 and role == "user":
                        for step in (
                            {"type": "function_call", "call_id": "a", "name": "check"},
                            {"type": "function_call_output", "call_id": "a", "output": "ok"},
                        ):
                            event = {"type": "response_item", "payload": step}
                            stream.write(json.dumps(event) + "\n")
                if index == 0:
                    stream.write('{"type":"event_msg","payload":{"type":"task_complete"}}\n')
        assert rollout.stat().st_size > 2 * 1024 * 1024
    marker = f"local operator import {uuid4()}"
    source.write_text(f"# Facts\n\n- shared {marker}\n", encoding="utf-8")
    space_admin = None
    if existing_space:
        give_test_clients_membership(home, discovery, reader=target.actor)
    else:
        admin_token = issue_token()
        admin_scope = Scope(org="local", user="default-space-owner")
        with closing(LocalTokenStore(str(home.data_dir / "tokens.db"))) as store:
            store.register(
                "default-space-owner", token_digest(admin_token), admin_scope, Role.ADMIN,
            )
        space_admin = ServiceClient(discovery, admin_token)
        status, body = space_admin.post("/v1/create_space", {
            "spec": {"org": "local", "space": "default", "owner": asdict(admin_scope)},
        })
        assert status == 200, body

    browser = Browser(f"http://127.0.0.1:{discovery.port}")
    browser.bootstrap(operator_url(home))
    state = browser.agents()
    assert state["availability"] == "ready"
    assert state["history_import"] is True

    cards = browser.perform("scan")
    assert cards[host, edition]["status"] == "available"
    source_key = cards[host, edition]["import_target"]

    def import_request(action, **fields):
        status, result = browser.call(
            "agent_import", {"action": action, "source_key": source_key, **fields}
        )
        assert status == 200, result
        return result

    options = import_request("options")
    assert options["roots"] == [str(root)]
    assert "fact" in options["types"]
    selection = {}
    if host == "workbuddy":
        project, = [choice for choice in options["root_choices"] if choice["project"]]
        assert project["path"] == str(source.parent)
        selection["root_ids"] = [project["id"]]
    assert options["target"] == {"org": "local", "space": "default"}
    assert "readers" not in options
    if host == "codex":
        combined = import_request(
            "preview", source_id=options["source_id"], types=["session_turn", "trajectory"],
        )
        assert combined["added"] == 241 and combined["contains_trajectory"]
        session_preview = import_request(
            "preview", source_id=options["source_id"], types=["session_turn"],
        )
        assert session_preview["plan_id"], session_preview
        assert session_preview["added"] == 240
        assert session_preview["truncated"] == 0
        with rollout.open("a", encoding="utf-8") as stream:
            for role, text in (
                ("user", "orphan question"),
                ("user", "x" * (16 * 1024 * 1024 + 1)),
                ("assistant", "answer to oversized question"),
                ("user", "complete question"),
                ("assistant", "complete answer"),
            ):
                event = {
                    "type": "response_item",
                    "payload": {
                        "type": "message", "role": role,
                        "content": [{"type": "input_text" if role == "user" else "output_text",
                                     "text": text}],
                    },
                }
                stream.write(json.dumps(event) + "\n")
        code, incomplete = browser.call("agent_import", {
            "action": "preview", "source_key": source_key,
            "source_id": options["source_id"], "types": ["session_turn"],
        })
        assert code == 200, incomplete
        assert incomplete["added"] == 240 and incomplete["truncated"] == 1, incomplete
    preview = import_request(
        "preview", source_id=options["source_id"], types=["fact"], **selection,
    )
    assert preview["added"] == 1, preview
    assert "readers" not in preview
    if existing_space:
        give_test_clients_membership(
            home, discovery, reader=Scope(org="local", user="added-during-import"),
        )
    else:
        assert not list(home.installs_dir.glob("*/install.json"))
        assert not (home.data_dir / "portal-import" / "local_sync.db").exists()
    job = import_request("apply", plan_id=preview["plan_id"])["job"]
    deadline = time.monotonic() + 20
    while job["state"] in {"queued", "running"}:
        assert time.monotonic() < deadline, job
        time.sleep(0.05)
        job = import_request("status", job_id=job["job_id"])["job"]
    assert (job["state"], job["added"], job["unprocessed"]) == ("complete", 1, 0), job
    assert "readers" not in job

    status, page = browser.call("list", personal_list(source=host))
    assert status == 200, page
    assert page["count"] == 1, page
    item = page["items"][0]
    assert marker in memory_content(item)
    assert item["scope"] == {
        "org": "local",
        "space": "default",
        "user": "",
        "agent": "",
        "session": "",
    }
    assert item["system_metadata"]["source_app"] == host
    assert item["system_metadata"]["author_principal"] == "user:portal-operator"
    assert marker in source.read_text(encoding="utf-8")
    assert browser.perform("scan")[host, edition]["status"] == "available"
    if space_admin is not None:
        status, body = space_admin.post(
            "/v1/list_space_members", {"org": "local", "space": "default"},
        )
        assert status == 200, body
        members = body["members"] if isinstance(body, dict) else body
        member = next(
            item for item in members
            if item["scope"].get("user") == "portal-operator"
        )
        assert (member["content_role"], member["governance_role"]) == ("contributor", "none")

    status, detail = browser.call(
        "get", {"scope": item["scope"], "unit_id": item["id"]},
    )
    assert status == 200, detail
    assert marker in memory_content(detail)
    assert detail["system_metadata"]["source_app"] == host
    assert detail["temporal"]["t_ingest"]

    if not existing_space:
        assert not list(home.installs_dir.glob("*/install.json"))
        assert not (home.run_dir / "portal-import").exists()
        card = browser.perform("connect", target=cards[host, edition]["target"])[host, edition]
        assert card["status"] == "connected"
        install_id = card["target"]
        launch = tomllib.loads((root / "config.toml").read_text(encoding="utf-8"))
        launch = launch["mcp_servers"]["jiuwen-memory"]

        async def mcp_search(stderr):
            async with _verified_codex_session(launch, stderr) as mcp:
                result = await mcp.call_tool("agent_memory_search", {"query": marker})
                assert not result.isError, result.content
                assert f"shared {marker}" in result.content[0].text

        with (tmp_path / "codex-mcp.log").open("w", encoding="utf-8") as stderr:
            asyncio.run(mcp_search(stderr))
        token = (home.installs_dir / install_id / "token").read_text().strip()
        status, recall = ServiceClient(discovery, token).post("/local/hook/recall", {
            "host_session_id": "portal-import", "turn_id": "first",
            "prompt": marker,
        })
        assert status == 200 and f"shared {marker}" in str(recall.get("view")), recall
        return

    give_test_clients_membership(home, discovery, reader=target.actor)
    _write_record(home, target)
    step_token(home, target)
    target_token = (home.installs_dir / target.install_id / "token").read_text(
        encoding="utf-8"
    ).strip()
    private_scope = {
        "org": "local",
        "space": "default",
        "user": target.actor.user,
        "agent": "jiuwenswarm",
        "session": "",
    }
    status, private_write = ServiceClient(discovery, target_token).post(
        "/v1/add",
        {
            "content": f"private {marker}",
            "scope": private_scope,
            "system_metadata": {"project": "work-project"},
        },
    )
    assert status == 200, private_write

    def swarm_search(shared: bool):
        headers = {
            "Authorization": f"Bearer {target_token}",
            "Content-Type": "application/json",
        }
        if shared:
            headers[SHARED_PROJECT_SEARCH_HEADER] = "1"
        request = Request(
            f"http://127.0.0.1:{discovery.port}/v1/search",
            data=json.dumps({
                "query": marker,
                "context": {"scope": private_scope},
                "filters": {"system_metadata.project": {"eq": "work-project"}},
                "top_k": 5,
                "disclosure": "l2",
            }).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with build_opener(ProxyHandler({})).open(request, timeout=10) as response:
            return json.load(response)

    private_hits = swarm_search(shared=False)["items"]
    assert any(f"private {marker}" in str(item.get("content", "")) for item in private_hits)
    assert all(f"shared {marker}" not in str(item.get("content", "")) for item in private_hits)
    shared_hits = swarm_search(shared=True)["items"]
    assert any(f"private {marker}" in str(item.get("content", "")) for item in shared_hits)
    assert any(f"shared {marker}" in str(item.get("content", "")) for item in shared_hits)

    standalone = Browser(f"http://127.0.0.1:{discovery.port}")
    standalone.bootstrap(
        operator_url(home, target_install_id=target.install_id, agent="jiuwenswarm")
    )
    assert standalone.agents()["history_import"]
    status, shared_result = standalone.call(
        "agent_import", {"action": "status", "source_key": source_key, "job_id": job["job_id"]}
    )
    assert status == 200 and shared_result["job"]["state"] == "complete", shared_result

    _write_record(home, dataclasses.replace(target, state="disconnected"))
    state = browser.agents()
    assert state["availability"] == "ready"
    assert state["history_import"] is True
    options = import_request("options")
    assert options["target"] == {"org": "local", "space": "default"}
    preview = import_request(
        "preview", source_id=options["source_id"], types=["fact"], **selection,
    )
    assert "plan_id" in preview
    finished = import_request("status", job_id=job["job_id"])
    assert finished["job"]["state"] == "complete"


def test_operator_import_preserves_cli_sync_policy(workflow_service, tmp_path):
    agent_launcher(tmp_path, "codex")
    home, discovery = workflow_service
    target = Installation(
        "jiuwenswarm-policy-target", "jiuwenswarm", "jiuwenswarm-policy-target",
        Scope(org="local", user="policy-owner"), "default", state=STATE_CONNECTED,
    )
    codex = tmp_path / "JIUWEN_CODEX_HOME"
    (codex / "memories").mkdir(parents=True)
    (codex / "config.toml").write_text('model = "keep"\n', encoding="utf-8")
    (codex / "memories" / "facts.md").write_text("# Facts\n\n- policy test\n", encoding="utf-8")
    _write_record(home, target)
    step_token(home, target)
    give_test_clients_membership(home, discovery, reader=target.actor)

    browser = Browser(f"http://127.0.0.1:{discovery.port}")
    browser.bootstrap(
        operator_url(home, target_install_id=target.install_id, agent="jiuwenswarm")
    )
    cards = browser.perform("scan")
    cards = browser.perform("connect", target=cards["codex", ""]["target"])
    source_id = cards["codex", ""]["target"]
    source_key = cards["codex", ""]["import_target"]
    cli_grant = dataclasses.replace(
        new_grant([str(codex)], types={"fact"}, target_space="default"),
        interval=3600, mirror_deletes=True,
    )
    source = _load_install(home, source_id)
    _update_record(home, source, sync=cli_grant.as_dict())
    options = browser.call(
        "agent_import", {"action": "options", "source_key": source_key},
    )[1]
    preview = browser.call("agent_import", {
        "action": "preview", "source_key": source_key,
        "source_id": options["source_id"], "types": ["fact"],
    })[1]
    job = browser.call("agent_import", {
        "action": "apply", "source_key": source_key, "plan_id": preview["plan_id"],
    })[1]["job"]
    deadline = time.monotonic() + 20
    while job["state"] in {"queued", "running"}:
        assert time.monotonic() < deadline
        time.sleep(0.05)
        job = browser.call("agent_import", {
            "action": "status", "source_key": source_key, "job_id": job["job_id"],
        })[1]["job"]
    assert (job["state"], job["added"], job["unprocessed"]) == ("complete", 1, 0), job
    assert _load_install(home, source_id).sync == cli_grant.as_dict()


def _wait_for_deferred_reload(client, generation):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            status = client.status()
        except ServiceUnavailable:
            time.sleep(0.1)
            continue
        if (status["reload_generation"] > generation and not status["reloading"]
                and not status["reload_deferred"]):
            return
        time.sleep(0.1)
    pytest.fail("deferred reload did not run after the import completed")


@pytest.mark.timeout(120)
@pytest.mark.parametrize("is_destination", [False, True], ids=["source", "destination"])
def test_local_portal_disconnect_does_not_stop_history_import(
    tmp_path, monkeypatch, is_destination,
):
    entered, release = Event(), Event()

    class Model(BaseHTTPRequestHandler):
        def handle_post(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompt = data["messages"][-1]["content"]
            source = re.search(r"(?m)^\[ID: ([^\]\r\n]+)\]", prompt)
            marker = re.search(r"history-import-case-(\d+)", prompt)
            candidates = []
            if source and marker:
                entered.set()
                if not release.wait(30):
                    self.send_error(504)
                    return
                candidates.append({
                    "source_id": source[1], "target": "fact", "tier": "semantic",
                    "memory_class": "long_term_memory", "confidence": 0.95,
                    "content": f"Verified import item {marker[1]}.", "tags": ["test"],
                })
            raw = json.dumps({"choices": [{"message": {"content": json.dumps(candidates)}}]})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw.encode())

    setattr(Model, "do_POST", Model.handle_post)

    for name in HOST_HOME_VARIABLES:
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv("PATH", str(tmp_path))
    agent_launcher(tmp_path, "dsh")
    codex_home, _ = _create_codex_and_hermes(tmp_path)
    summary = codex_home / "memories_v2" / "memory_summary.md"
    summary.parent.mkdir(parents=True)
    summary.write_text(
        "# preferences\n\n- Keep history reload checks explicit.\n", encoding="utf-8",
    )
    dsh = tmp_path / "JIUWEN_DSH_HOME"
    for variant in ("desktop", "web"):
        (dsh / "profiles" / variant).mkdir(parents=True)
    for index in range(4):
        source = dsh / "sessions" / "project" / f"session-{index}" / "session.v4.jsonl.zstd"
        source.parent.mkdir(parents=True)
        events = [
            {"type": "user/message", "time": 1735689600000, "data": {
                "text": f"history-import-case-{index} prefers tea.", "source": "user",
            }},
            {"type": "assistant/message", "time": 1735689605000, "data": {"text": "Got it."}},
            {"type": "turn/end"},
        ]
        raw = "\n".join(map(json.dumps, events))
        source.write_bytes(zstandard.ZstdCompressor().compress(raw.encode()))
    home = MemoryHome(tmp_path / "memory")
    owner = Scope(org="local", user="import-owner")
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as model:
        model_url = f"http://127.0.0.1:{model.server_port}/v1"
        init_home(home, document_root=tmp_path / "documents", model=ModelSettings(
            llm_base_url=model_url, llm_model="local-test",
            embedder_base_url="http://127.0.0.1:1/v1", embedder_model="offline",
        ))
        _local_only(home.service_config)
        settings = yaml.safe_load(home.service_config.read_text(encoding="utf-8"))
        settings["memory_api"].update({
            "llm": {"default": {"target": "openai", "params": {
                "llm_base_url": model_url, "llm_model": "local-test", "llm_api_key": "local-test",
            }}},
            "extractor": {"default": {"target": "agent_llm", "params": {"llm": "default"}}},
        })
        settings["memory_api"]["globals"].update(
            watch_document=False, memory_consolidation={"enabled": False},
        )
        home.service_config.write_text(yaml.safe_dump(settings), encoding="utf-8")
        thread = Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            command = [*_WORKFLOW_SERVER, "local", str(home.root)]
            with running_service(home, tmp_path / "resident.log", command=command) as discovery:
                give_test_clients_membership(home, discovery, reader=owner)
                base = f"http://127.0.0.1:{discovery.port}"
                operator = Browser(base)
                operator.bootstrap(operator_url(home))
                cards = operator.perform("scan")
                # Import only needs a discovered source. Install the DSH profiles
                # when the test will actually disconnect them.
                connections = [("codex", ""), ("dsh", "desktop")]
                if not is_destination:
                    connections.append(("dsh", "web"))
                for key in connections:
                    cards = operator.perform("connect", target=cards[key]["target"])
                    assert cards[key]["status"] == "connected"
                destination_key = ("dsh", "desktop") if is_destination else ("codex", "")
                destination = cards[destination_key]["target"]
                source_key = cards["dsh", "desktop"]["import_target"]
                assert cards["dsh", "web"]["import_target"] == source_key
                reader = Browser(base)
                reader.bootstrap(operator_url(home))
                if not is_destination:
                    token = (home.installs_dir / destination / "token").read_text().strip()
                    reload_generation = ServiceClient(discovery, token).status()[
                        "reload_generation"
                    ]

                def request(action, **fields):
                    return reader.call("agent_import", {
                        "action": action, "source_key": source_key, **fields,
                    })

                second_key = cards["codex", ""]["import_target"]

                def request_second(action, **fields):
                    return reader.call("agent_import", {
                        "action": action, "source_key": second_key, **fields,
                    })

                def assert_import_running(expected_id):
                    active = reader.agents()["import_jobs"][source_key]
                    assert (active["job_id"], active["state"], active["unprocessed"]) == (
                        expected_id, "running", 4,
                    )

                def wait_for_agents(browser, matches):
                    deadline = time.monotonic() + 20
                    while time.monotonic() < deadline:
                        try:
                            status, state = browser.call("agent_connections", {"action": "status"})
                        except (OSError, URLError):
                            status, state = 503, {}
                        if status == 200 and matches(state):
                            return state
                        assert status in (200, 503), state
                        time.sleep(0.1)
                    raise AssertionError("Portal did not report the completed operation")

                try:
                    code, second_options = request_second("options")
                    assert code == 200, second_options
                    code, second_preview = request_second(
                        "preview", source_id=second_options["source_id"], types=["fact"],
                    )
                    assert code == 200 and second_preview["plan_id"], second_preview
                    code, options = request("options")
                    assert code == 200, options
                    selection = {"source_id": options["source_id"], "types": ["session_turn"]}
                    code, preview = request("preview", **selection)
                    assert code == 200 and preview["added"] == 4, preview
                    code, duplicate_preview = request("preview", **selection)
                    assert code == 200 and duplicate_preview["added"] == 4, duplicate_preview
                    code, result = request("apply", plan_id=preview["plan_id"])
                    assert code == 200, result
                    assert entered.wait(10)
                    job_id = result["job"]["job_id"]
                    if is_destination:
                        assert reader.agents("disconnect", target=destination)["busy"]
                        wait_for_agents(reader, lambda state: not state["busy"] and any(
                            client["host"] == "dsh" and client["variant"] == "desktop"
                            and client["status"] == "disconnected"
                            for client in state["clients"]
                        ))
                    else:
                        # Both profiles share this job. Check it after each disconnect,
                        # including removal of the last connection to the source.
                        for profile in ("desktop", "web"):
                            key = ("dsh", profile)
                            cards = reader.perform("disconnect", target=cards[key]["target"])
                            assert cards[key]["status"] == "disconnected"
                            assert_import_running(job_id)
                        cards = reader.perform("connect", target=cards["hermes", "work"]["target"])
                        assert cards["hermes", "work"]["status"] == "connected"
                        hermes_target = cards["hermes", "work"]["target"]
                        assert not release.is_set()
                        code, replay = request("apply", plan_id=preview["plan_id"])
                        assert code == 200, replay
                        assert replay["job"]["job_id"] == job_id
                        code, busy = request(
                            "apply", plan_id=duplicate_preview["plan_id"],
                        )
                        assert (code, busy.get("error")) == (
                            409, "AgentImportBusyError",
                        )
                        code, rejected = request_second(
                            "apply", plan_id=second_preview["plan_id"],
                        )
                        assert (code, rejected.get("error")) == (
                            409, "AgentImportReloadingError",
                        )
                        assert second_key not in reader.agents()["import_jobs"]
                    assert_import_running(job_id)
                finally:
                    release.set()

                def call_after_reload(browser, action, payload):
                    deadline = time.monotonic() + 20
                    while time.monotonic() < deadline:
                        try:
                            status, body = browser.call(action, payload)
                        except (OSError, URLError):
                            time.sleep(0.1)
                            continue
                        if status != 503 or body.get("error") != "Reloading":
                            return status, body
                        time.sleep(0.1)
                    raise AssertionError("Portal could not list imported memories after reload")

                if is_destination:
                    deadline = time.monotonic() + 20
                    while True:
                        try:
                            status, result = request("status", job_id=job_id)
                        except (OSError, URLError):
                            assert time.monotonic() < deadline, (
                                "Portal status request did not recover"
                            )
                            time.sleep(0.1)
                            continue
                        if status == 503 and result.get("error") == "Reloading":
                            assert time.monotonic() < deadline, result
                            time.sleep(0.1)
                            continue
                        assert status == 200, result
                        if result["job"]["state"] not in {"queued", "running"}:
                            break
                        assert time.monotonic() < deadline, result
                        time.sleep(0.05)
                    assert result["job"]["state"] == "complete", result
                    ledger = home.data_dir / "portal-import" / "local_sync.db"
                    with closing(sqlite3.connect(ledger)) as db:
                        state, summary = db.execute(
                            "SELECT state, summary FROM portal_import_job WHERE id=?", (job_id,),
                        ).fetchone()
                    assert state == "complete"
                    assert json.loads(summary)["created_memories"] == 4
                else:
                    final = wait_for_agents(reader, lambda state: (
                        state["import_jobs"][source_key]["state"] != "running"
                    ))["import_jobs"][source_key]
                    assert (final["state"], final["unprocessed"], final["created_memories"]) == (
                        "complete", 0, 4,
                    ), final
                    token = (home.installs_dir / hermes_target / "token").read_text().strip()
                    _wait_for_deferred_reload(ServiceClient(discovery, token), reload_generation)
                    code, rows = call_after_reload(
                        reader, "list", personal_list(source="dsh"),
                    )
                    assert code == 200 and rows["count"] == 4, rows
                    for row in rows["items"]:
                        assert row["system_metadata"]["source_app"] == "dsh"
        finally:
            model.shutdown()
            thread.join()


def test_operator_import_uses_saved_host_directory_after_service_start(
    workflow_service, tmp_path, monkeypatch,
):
    agent_launcher(tmp_path, "codex")
    agent_launcher(tmp_path, "dsh")
    home, discovery = workflow_service
    target = Installation(
        "jiuwenswarm-late-target", "jiuwenswarm", "jiuwenswarm-late-target",
        Scope(org="local", user="late-owner"), "default", state=STATE_CONNECTED,
    )
    _write_record(home, target)
    step_token(home, target)
    codex = tmp_path / "late-codex"
    (codex / "memories").mkdir(parents=True)
    (codex / "config.toml").write_text('model = "keep"\n', encoding="utf-8")
    (codex / "memories" / "facts.md").write_text("# Facts\n\n- late root\n", encoding="utf-8")
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(codex))
    dsh = tmp_path / "late-dsh"
    for profile in ("desktop", "web"):
        (dsh / "profiles" / profile).mkdir(parents=True)
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(dsh))
    give_test_clients_membership(home, discovery, reader=target.actor)

    browser = Browser(f"http://127.0.0.1:{discovery.port}")
    browser.bootstrap(
        operator_url(home, target_install_id=target.install_id, agent="jiuwenswarm")
    )
    cards = browser.perform("scan")
    source_key = cards["codex", ""]["import_target"]
    status, options = browser.call(
        "agent_import", {"action": "options", "source_key": source_key},
    )
    assert status == 200
    assert options["roots"] == [str(codex)]
    assert "fact" in options["types"]

    cards = browser.perform("connect", target=cards["dsh", "web"]["target"])
    web_id = cards["dsh", "web"]["target"]
    dsh_key = cards["dsh", "web"]["import_target"]
    status, options = browser.call("agent_import", {"action": "options", "source_key": dsh_key})
    assert status == 200, options
    assert [os.path.normcase(root) for root in options["roots"]] == [
        os.path.normcase(str(dsh))
    ]
    assert options["types"] == ["session_turn", "trajectory"]

    desktop = cards["dsh", "desktop"]
    cards = browser.perform("connect", target=desktop["target"])
    desk_id = cards["dsh", "desktop"]["target"]
    assert desk_id != web_id
    assert cards["dsh", "desktop"]["import_target"] == dsh_key
    assert cards["dsh", "web"]["import_target"] == dsh_key
    cards = browser.perform("disconnect", target=web_id)
    assert cards["dsh", "web"]["status"] == "disconnected"
    assert cards["dsh", "web"]["import_target"] == dsh_key
    status, current = browser.call("agent_import", {"action": "options", "source_key": dsh_key})
    assert status == 200 and current == options, current


def test_operator_import_reuses_shared_project_progress_across_targets(workflow_service, tmp_path):
    agent_launcher(tmp_path, "codex")
    home, discovery = workflow_service
    targets = (
        Installation(
            "jiuwenswarm-import-a", "jiuwenswarm", "jiuwenswarm-import-a",
            Scope(org="local", user="import-a"), "default", state=STATE_CONNECTED,
        ),
        Installation(
            "jiuwenswarm-import-b", "jiuwenswarm", "jiuwenswarm-import-b",
            Scope(org="local", user="import-b"), "default", state=STATE_CONNECTED,
        ),
    )
    codex = tmp_path / "JIUWEN_CODEX_HOME"
    (codex / "memories").mkdir(parents=True)
    (codex / "config.toml").write_text('model = "keep"\n', encoding="utf-8")
    (codex / "memories" / "facts.md").write_text("# Facts\n\n- partitioned\n", encoding="utf-8")
    for target in targets:
        _write_record(home, target)
        step_token(home, target)
        give_test_clients_membership(home, discovery, reader=target.actor)

    def portal(target):
        browser = Browser(f"http://127.0.0.1:{discovery.port}")
        browser.bootstrap(
            operator_url(home, target_install_id=target.install_id, agent=target.actor.user)
        )
        return browser

    first = portal(targets[0])
    cards = first.perform("scan")
    source_key = cards["codex", ""]["import_target"]
    options = first.call(
        "agent_import", {"action": "options", "source_key": source_key},
    )[1]
    preview = first.call("agent_import", {
        "action": "preview", "source_key": source_key,
        "source_id": options["source_id"], "types": ["fact"],
    })[1]
    job = first.call("agent_import", {
        "action": "apply", "source_key": source_key, "plan_id": preview["plan_id"],
    })[1]["job"]
    deadline = time.monotonic() + 20
    while job["state"] in {"queued", "running"}:
        assert time.monotonic() < deadline
        time.sleep(0.05)
        job = first.call("agent_import", {
            "action": "status", "source_key": source_key, "job_id": job["job_id"],
        })[1]["job"]
    assert job["state"] == "complete"

    second = portal(targets[1])
    second_preview = second.call("agent_import", {
        "action": "preview", "source_key": source_key,
        "source_id": options["source_id"], "types": ["fact"],
    })[1]
    assert (second_preview["added"], second_preview["already_imported"]) == (0, 1)
    first_again = first.call("agent_import", {
        "action": "preview", "source_key": source_key,
        "source_id": options["source_id"], "types": ["fact"],
    })[1]
    assert first_again["already_imported"] == 1
