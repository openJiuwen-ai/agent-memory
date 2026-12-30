"""The browser catalog, scan consent and per-instance selection."""

import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import ConflictError, PermissionDeniedError, Scope, ValidationError
from jiuwen_memory_entry.local import cli, http_agents, install, portal_agents
from jiuwen_memory_entry.local.home import MemoryHome, resolve_home
from jiuwen_memory_entry.local.hosts import registry
from jiuwen_memory_entry.local.hosts.codex import CodexMcpWriter
from jiuwen_memory_entry.local.hosts.dsh import DshMcpWriter
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    HostWriteResult,
    Installation,
    InstanceRef,
    _entry_record,
    _host_install,
    _load_install,
    _write_record,
    select_installation,
)
from jiuwen_memory_entry.local.portal_catalog import (
    client_cards,
    probe_target,
    read_snapshot,
    save_snapshot,
)
from jiuwen_memory_entry.local.scan import (
    HOST_HOME_VARIABLES,
    SCAN_IGNORE_RESTORE_FAILED,
    SCAN_RUNTIME_SAVE_FAILED,
    ProbeResult,
    ScanGrant,
    ScanIgnoreSnapshot,
    ScanReport,
    candidates,
    dismiss_instance,
    instance_key,
    load_scan_grant,
    save_scan_grant,
)
from tests.unit.jiuwen_memory_entry.local.fixtures import connect_double, probe_programs

pytestmark = pytest.mark.unit


@pytest.fixture(name="home")
def _home_fixture(tmp_path, monkeypatch):
    probe_programs(tmp_path, monkeypatch)
    for name in HOST_HOME_VARIABLES:
        monkeypatch.setenv(name, str(tmp_path / name))
    memory = MemoryHome(tmp_path / "service")
    memory.run_dir.mkdir(parents=True)
    memory.service_config.write_text("{}", encoding="utf-8")
    return memory


def _card_for(cards, host, variant=None):
    for card in cards:
        if card["host"] != host:
            continue
        if variant is not None and card["variant"] != variant:
            continue
        return card
    raise AssertionError(f"missing card: {host}/{variant}")


def test_catalog_before_and_after_scan(home, tmp_path, monkeypatch):
    initial = portal_agents.public_status()
    base = [(c["host"], c["variant"]) for c in initial["clients"]]
    assert base == [
        ("codex", ""),
        ("dsh", "desktop"),
        ("dsh", "web"),
        ("hermes", "default"),
        ("workbuddy", "community"),
        ("workbuddy", "enterprise"),
    ]
    assert all(c["status"] == "unscanned" and not c["target"] for c in initial["clients"])
    (tmp_path / "JIUWEN_CODEX_HOME").mkdir()  # no markers
    monkeypatch.setattr("shutil.which", lambda _name: None)
    snapshot = portal_agents.run_action(home, "scan", "")["snapshot"]
    assert len(client_cards(snapshot, [])) == len(base)
    assert all(c["status"] == "missing" and not c["target"] for c in client_cards(snapshot, []))
    (tmp_path / "JIUWEN_DSH_HOME" / "profiles" / "desktop").mkdir(parents=True)
    monkeypatch.setattr(
        "shutil.which",
        lambda name: str(tmp_path / "programs" / "dsh.exe") if name == "dsh" else None,
    )
    snapshot = portal_agents.run_action(home, "scan", "")["snapshot"]
    desktop, web = [c for c in client_cards(snapshot, []) if c["host"] == "dsh"]
    assert desktop["status"] == "available" and desktop["target"] and not desktop["hooks"]
    assert web["status"] == "not_ready" and web["issue"] == "client_not_initialized"
    assert not web["target"]
    assert not read_snapshot(home) and not (home.root / "scan.json").exists()
    assert not list(home.installs_dir.glob("*/install.json"))


def test_rescan_refreshes_saved_client_status_after_restart(home, tmp_path, monkeypatch):
    results = [
        ProbeResult("codex", {"config_root": str(tmp_path / "codex")}, (), (), (), "found"),
        ProbeResult(
            "workbuddy", {"config_root": str(tmp_path / "workbuddy"), "edition": "community"},
            (), (), (), "found",
        ),
    ]
    stale = [
        replace(result, state="suspected", evidence=("config",), blocker="client_not_installed")
        for result in results
    ]
    previous = portal_agents.scan_snapshot(ScanReport(stale, [], []))
    save_snapshot(home, {**previous, "at": 1})
    monkeypatch.setattr(portal_agents, "probe_all", lambda _: ScanReport(results, [], []))

    def restart():
        manager = portal_agents.PortalAgentConnections(home, lambda *_: True)
        cards = manager.request({}, None)["clients"]
        return _card_for(cards, "codex"), _card_for(cards, "workbuddy", "community")

    assert all(card["issue"] == "client_not_installed" for card in restart())
    response = portal_agents.run_action(home, "scan", "")
    assert not response["issues"]
    assert all(card["status"] == "available" for card in restart())
    assert read_snapshot(home) == response["snapshot"]
    assert not (home.root / "scan.json").exists()
    assert not list(home.installs_dir.glob("*/install.json"))


@pytest.mark.parametrize("incomplete", [False, True])
def test_empty_rescan_only_clears_stale_clients_when_complete(home, monkeypatch, incomplete):
    previous = {"at": 1, "instances": [{"host": "codex", "instance": {"config_root": "/a"}}]}
    save_snapshot(home, previous)
    report = ScanReport([], [], [], read_failed=incomplete)
    monkeypatch.setattr(portal_agents, "probe_all", lambda _: report)
    response = portal_agents.run_action(home, "scan", "")
    assert response["snapshot"]["instances"] == []
    assert read_snapshot(home) == (previous if incomplete else response["snapshot"])


@pytest.mark.parametrize("first", ["background", "portal"])
@pytest.mark.parametrize("same_timestamp", [False, True])
def test_slow_scan_cannot_replace_later_discovery(home, monkeypatch, first, same_timestamp):
    save_scan_grant(home, ScanGrant(allowed=True, auto_connect=True))
    save_snapshot(home, {"at": 1, "instances": []})
    sampled = threading.Event()
    release = threading.Event()
    found = ProbeResult(
        "codex", {"config_root": str(home.root / "codex")}, (), (), (), "found",
        auto_connect_eligible=False,
    )

    def probe(_view):
        if sampled.is_set():
            return [found]
        sampled.set()
        assert release.wait(5)
        return []

    def scan(source):
        if source == "background":
            assert cli.main(["scan", "run", "--background", "--home", str(home.root)]) == 0
            return None
        response = portal_agents.run_action(home, "scan", "")
        assert not response["issues"]
        return response["snapshot"]

    monkeypatch.setattr(registry, "HOSTS", {"codex": replace(registry.HOSTS["codex"], probe=probe)})
    clock = 100
    monkeypatch.setattr(time, "time_ns", lambda: clock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        slow = pool.submit(scan, first)
        try:
            assert sampled.wait(5)
            if not same_timestamp:
                clock = 200
            scan("portal" if first == "background" else "background")
            latest = read_snapshot(home)
            assert [item["host"] for item in latest["instances"]] == ["codex"]
            if not same_timestamp:
                clock = 300
        finally:
            release.set()
        earlier = slow.result(timeout=5)

    assert read_snapshot(home) == latest
    if first == "portal":
        manager = _scanning_manager(home, earlier, monkeypatch)
        assert _card_for(manager.request({}, None)["clients"], "codex")["status"] == "available"
    restarted = portal_agents.PortalAgentConnections(home, lambda *_: True)
    assert _card_for(restarted.request({}, None)["clients"], "codex")["status"] == "available"


def test_rescan_preserves_newer_snapshot(home, monkeypatch):
    newer = {"at": 200, "instances": []}
    save_snapshot(home, newer)
    monkeypatch.setattr(portal_agents, "probe_all", lambda _: ScanReport([], [], []))
    monkeypatch.setattr(portal_agents, "scan_snapshot", lambda _: {"at": 100, "instances": []})
    portal_agents.run_action(home, "scan", "")
    assert read_snapshot(home) == newer


def test_rescan_returns_current_results_if_refresh_fails(home, monkeypatch):
    def deny_write(*_args):
        raise PermissionError

    previous = {"at": 1, "instances": []}
    save_snapshot(home, previous)
    monkeypatch.setattr(portal_agents, "probe_all", lambda _: ScanReport([], [], []))
    monkeypatch.setattr("jiuwen_memory_entry.local.portal_catalog._write_private", deny_write)
    response = portal_agents.run_action(home, "scan", "")
    assert response["issues"] == ["worker_failed"]
    assert response["snapshot"]["at"] > previous["at"]
    assert read_snapshot(home) == previous


def test_not_ready_card_keeps_the_same_instance_target_without_an_action(tmp_path):
    root = str(tmp_path / "dsh")
    instance = {"config_root": root, "profile": "web"}
    snapshot = {"at": 1, "instances": [{
        "host": "dsh",
        "instance": instance,
        "state": "suspected",
        "blocker": "client_not_installed",
    }]}

    web = _card_for(client_cards(snapshot, []), "dsh", "web")
    assert web["status"] == "not_ready" and not web.get("target")
    assert web["instance_target"] == probe_target("dsh", instance)
    assert web["instance_target"] != probe_target(
        "dsh", {"config_root": str(tmp_path / "other"), "profile": "web"}
    )
    assert web["instance_target"] != probe_target(
        "dsh", {"config_root": root, "profile": "desktop"}
    )
    historical = _card_for(
        client_cards(
            snapshot, [], scan_current=False, current_snapshot={},
        ),
        "dsh",
        "web",
    )
    assert historical["status"] == "not_ready"
    assert "instance_target" not in historical

    snapshot["instances"][0].update(state="found", blocker="")
    ready = _card_for(client_cards(snapshot, []), "dsh", "web")
    assert ready["status"] == "available"
    assert ready["target"] == web["instance_target"]
    assert web["launcher_supported"] is True


def test_launcher_target_uses_only_the_current_snapshot():
    instance = {"config_root": "/codex"}
    display = {"at": 2, "instances": [{
        "host": "codex",
        "instance": instance,
        "state": "suspected",
        "blocker": "installation_unverified",
    }]}
    current = {"at": 1, "instances": [{
        "host": "codex",
        "instance": instance,
        "state": "found",
        "blocker": "",
    }]}

    card = _card_for(
        client_cards(
            display, [], scan_current=True, current_snapshot=current,
        ),
        "codex",
    )

    assert card["status"] == "not_ready"
    assert "instance_target" not in card


@pytest.mark.parametrize(
    ("host", "instance"),
    [
        ("codex", {"config_root": "/codex"}),
        ("hermes", {"config_root": "/hermes", "profile": "default"}),
        ("dsh", {"config_root": "/dsh", "profile": "web"}),
    ],
)
def test_installed_card_keeps_current_target_when_launcher_is_unverified(
    home, host, instance,
):
    installation = Installation(
        f"{host}-install",
        host,
        f"{host}-install",
        Scope(org="local", agent=host),
        "default",
        instance=InstanceRef(host, **instance),
        state=STATE_CONNECTED,
        mcp_check="verified",
    )
    _write_record(home, installation)
    snapshot = {"at": 1, "instances": [{
        "host": host,
        "instance": instance,
        "state": "suspected",
        "blocker": "installation_unverified",
    }]}

    variant = instance.get("profile", "")
    card = _card_for(
        client_cards(snapshot, [installation]),
        host,
        variant,
    )

    assert card["status"] == "unverified"
    assert card["instance_target"] == probe_target(host, instance)
    assert card["launcher_supported"] is True

    without_current_result = _card_for(
        client_cards(
            snapshot,
            [installation],
            scan_current=False,
            current_snapshot={},
        ),
        host,
        variant,
    )
    assert without_current_result["status"] == "unverified"
    assert "instance_target" not in without_current_result


@pytest.mark.parametrize(
    ("edition", "evidence"),
    [
        ("community", "USER.md"), ("community", "workbuddy.db"), ("enterprise", "SOUL.md"),
    ],
)
def test_workbuddy_user_data_enables_only_its_edition(home, tmp_path, edition, evidence):
    community = tmp_path / "JIUWEN_WORKBUDDY_HOME"
    enterprise = tmp_path / "JIUWEN_CODEBUDDY_HOME"
    # Community 5.11.3 also leaves these directories in the enterprise location.
    (enterprise / "diagnostics").mkdir(parents=True)
    (enterprise / "logs").mkdir()
    (community / "memory").mkdir(parents=True)
    marker = (community if edition == "community" else enterprise) / evidence
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    result = portal_agents.run_action(home, "scan", "")
    cards = {
        c["variant"]: c
        for c in client_cards(result["snapshot"], [])
        if c["host"] == "workbuddy"
    }
    assert cards[edition]["status"] == "available" and cards[edition]["target"]
    other = "enterprise" if edition == "community" else "community"
    assert cards[other]["status"] == "missing" and not cards[other]["target"]
    assert not (community / "mcp.json").exists() and not (enterprise / "mcp.json").exists()


def test_single_scan_can_save_launcher_and_rescan_without_authorizing_background(
    home, tmp_path, monkeypatch,
):
    root = tmp_path / "JIUWEN_CODEX_HOME"
    root.mkdir()
    (root / "config.toml").touch()
    ref = InstanceRef("codex", str(root.resolve()))
    target = probe_target("codex", asdict(ref))
    save_snapshot(home, {"at": 1, "instances": [{
        "host": "codex",
        "instance": asdict(ref),
        "state": "suspected",
        "blocker": "installation_unverified",
    }]})
    launcher = tmp_path / "bin" / "codex"
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o755)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    starts = []

    def run(args, *, stdout, **_kwargs):
        starts.append((args[4], args[5]))
        stdout.write(json.dumps(portal_agents.run_action(home, args[4], args[5])).encode())

    manager = portal_agents.PortalAgentConnections(
        home, lambda *_: True, child_runner=run,
    )
    monkeypatch.setattr("threading.Thread.start", lambda worker: worker.run())
    assert not manager.request({"action": "scan"}, None)["busy"]
    starts.clear()
    status = manager.request({
        "action": "set_launcher",
        "target": target,
        "path": str(launcher),
    }, None)

    grant = load_scan_grant(home)
    assert grant.allowed is False
    assert grant.launcher_overrides == {
        instance_key("codex", asdict(ref)): str(launcher)
    }
    assert starts == [("scan", "")]
    codex = next(card for card in status["clients"] if card["host"] == "codex")
    assert codex["status"] == "available" and codex["target"]


def test_disconnection_reconnects_only_the_selected_profile(home, monkeypatch, tmp_path):
    root = tmp_path / "JIUWEN_HERMES_HOME"
    for name in ("one", "two"):
        directory = root / "profiles" / name
        directory.mkdir(parents=True)
        (directory / "config.yaml").touch()
    old = Installation(
        "old-one",
        "hermes",
        "old-one",
        Scope(org="local", agent="one"),
        "default",
        profile="one",
        state="disconnected",
        instance=InstanceRef("hermes", str(root), profile="one"),
    )
    _write_record(home, old)
    dismiss_instance(home, "hermes", {"config_root": str(root), "profile": "one"})
    snapshot = portal_agents.run_action(home, "scan", "")["snapshot"]
    cards = {c["variant"]: c for c in client_cards(snapshot, [old]) if c["host"] == "hermes"}
    assert cards["one"]["status"] == "disconnected" and cards["two"]["status"] == "available"

    def instance_for(_host, options):
        profile = options.get("profile")
        assert isinstance(profile, str)
        return {"config_root": str(root), "profile": profile}

    fake_connect, calls = connect_double(
        home, instance=instance_for, install_id="new-one", require_snapshot=True
    )
    monkeypatch.setattr(install, "connect", fake_connect)
    assert not portal_agents.run_action(home, "connect", cards["one"]["target"])["issues"]
    ((host, options),) = calls
    assert host == "hermes" and options.get("profile") == "one"
    assert options.get("hooks") is None
    assert options.get("restore_scan") is True
    grant = portal_agents.load_scan_grant(home)
    assert not grant.allowed
    assert grant.dismissed == ()
    assert grant.included == (
        instance_key("hermes", {"config_root": str(root), "profile": "one"}),
    )
    (root / "profiles" / "two" / "config.yaml").unlink()
    assert portal_agents.run_action(home, "connect", cards["two"]["target"])["issues"] == [
        "target_changed"
    ]
    assert len(calls) == 1


def test_disconnected_dsh_waits_for_installation_evidence_before_reconnect(
    home, monkeypatch, tmp_path
):
    root = tmp_path / "JIUWEN_DSH_HOME"
    (root / "profiles" / "web").mkdir(parents=True)
    ref = InstanceRef("dsh", str(root.resolve()), profile="web")
    old = Installation(
        "old-web", "dsh", "old-web", Scope(org="local", agent="old-web"),
        "default", profile="web", state="disconnected", instance=ref,
    )
    _write_record(home, old)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    first = portal_agents.run_action(home, "scan", "")
    before = next(
        card for card in client_cards(first["snapshot"], [old])
        if card["host"] == "dsh" and card["variant"] == "web"
    )
    assert before["status"] == "not_ready"
    assert before["issue"] == "installation_unverified"
    assert not before["target"]

    stale = probe_target("dsh", {"config_root": str(root.resolve()), "profile": "web"})
    assert portal_agents.run_action(home, "connect", stale)["issues"] == [
        "host_not_ready:dsh:installation_unverified",
    ]

    launcher = tmp_path / "programs" / "dsh.cmd"
    launcher.parent.mkdir(exist_ok=True)
    launcher.touch()
    monkeypatch.setattr(
        "shutil.which", lambda command: str(launcher) if command == "dsh" else None
    )
    installed = portal_agents.run_action(home, "scan", "")
    report = ScanReport(
        [
            ProbeResult(
                "dsh",
                {"config_root": str(root.resolve()), "profile": "web"},
                (str(launcher),),
                (),
                (),
                "found",
            )
        ],
        [],
        [],
    )
    assert not candidates(home, report, load_scan_grant(home))
    after = next(
        card for card in client_cards(installed["snapshot"], [old])
        if card["host"] == "dsh" and card["variant"] == "web"
    )
    assert after["status"] == "disconnected" and after["target"]

    fake_connect, calls = connect_double(
        home,
        instance={
            "config_root": str(root.resolve()),
            "profile": "web",
        },
        install_id="old-web",
        require_snapshot=True,
    )
    monkeypatch.setattr(install, "connect", fake_connect)
    assert not portal_agents.run_action(home, "connect", after["target"])["issues"]
    assert calls[0][1]["reconnect_id"] == "old-web"


@pytest.mark.parametrize("state", ["incomplete", "aborted"])
def test_failed_portal_connect_keeps_the_dismissal(home, monkeypatch, tmp_path, state):
    root = tmp_path / "JIUWEN_HERMES_HOME"
    profile = root / "profiles" / "one"
    profile.mkdir(parents=True)
    (profile / "config.yaml").touch()
    instance = {"config_root": str(root.resolve()), "profile": "one"}
    dismiss_instance(home, "hermes", instance)
    before = load_scan_grant(home)
    monkeypatch.setattr(
        install, "connect", lambda *_args, **_kwargs: install.ConnectResult("hermes-1", state)
    )

    result = portal_agents.run_action(home, "connect", probe_target("hermes", instance))

    assert result["issues"] == ["connect_failed:hermes"]
    assert load_scan_grant(home) == before, (
        "a failed or cancelled Portal connect changes no scan state"
    )


@pytest.mark.parametrize("reason", [SCAN_IGNORE_RESTORE_FAILED, SCAN_RUNTIME_SAVE_FAILED])
def test_partial_portal_connect_reports_the_scan_state_failure(
    home, monkeypatch, tmp_path, reason
):
    root = tmp_path / "JIUWEN_HERMES_HOME"
    profile = root / "profiles" / "one"
    profile.mkdir(parents=True)
    (profile / "config.yaml").touch()
    instance = {"config_root": str(root.resolve()), "profile": "one"}
    monkeypatch.setattr(
        install,
        "connect",
        lambda *_args, **_kwargs: install.ConnectResult(
            "hermes-1", "partial", issue=reason, message="scan state failed"
        ),
    )

    result = portal_agents.run_action(home, "connect", probe_target("hermes", instance))

    assert result["issues"] == [f"scan_state_failed:hermes:{reason}"]


def test_install_in_another_root_cannot_capture_a_new_connection(home, tmp_path, monkeypatch):
    a = str(tmp_path / "first")
    second = tmp_path / "JIUWEN_CODEX_HOME"
    second.mkdir()
    (second / "config.toml").touch()
    b = str(second)
    old = Installation(
        "old",
        "codex",
        "old",
        Scope(org="local", agent="old"),
        "default",
        state=STATE_CONNECTED,
        instance=InstanceRef("codex", a),
    )
    with monkeypatch.context() as original:
        original.setenv("JIUWEN_CODEX_HOME", a)
        entry, = CodexMcpWriter.merge(_host_install(home, old))
    old = replace(old, entries=[_entry_record(entry)])
    _write_record(home, old)
    snapshot = {"at": 1, "instances": [{"host": "codex", "instance": {"config_root": b}}]}
    cards = [c for c in client_cards(snapshot, [old]) if c["host"] == "codex"]
    assert {(c["status"], c["target"], c["label"]) for c in cards} == {
        ("unverified", "old", "first"),
        ("available", probe_target("codex", {"config_root": b}), second.name),
    }
    assert a not in json.dumps(cards) and b not in json.dumps(cards)

    def disconnected(*_args):
        raise RuntimeError("lost the service after selecting the installation")

    monkeypatch.setattr(install.discovery_module, "ensure_service", lambda _home: object())
    monkeypatch.setattr(install, "_egress_rows", disconnected)
    result = portal_agents.run_action(home, "connect", probe_target("codex", {"config_root": b}))
    assert result["issues"] == ["connect_failed:codex"]
    assert not (home.installs_dir / "old" / "token").exists()
    new_install = select_installation(home, "codex", instance=InstanceRef("codex", b))
    assert new_install is not None and new_install.install_id != "old"

    home.data_dir.mkdir(exist_ok=True)
    selected = next(c for c in cards if c["label"] == "first")
    assert not portal_agents.run_action(home, "disconnect", selected["target"])["issues"]
    assert not entry.path.exists() and (second / "config.toml").read_bytes() == b""
    stored = _load_install(home, "old")
    assert stored.state == "disconnected" and stored.entries == []


def test_snapshot_accepts_new_fields_and_skips_only_unusable_instances(home):
    instances = [
        {"host": "codex", "instance": {"config_root": "/a", "future": {"value": 1}}},
        None, {"host": "hermes", "instance": {"config_root": []}},
        {"host": "dsh", "instance": {"config_root": "/b", "profile": []}},
    ]
    snapshot = {"at": 1, "instances": instances}
    save_snapshot(home, snapshot)
    cards = client_cards(read_snapshot(home), [])
    (available,) = [c for c in cards if c["status"] == "available"]
    assert available["target"] == probe_target("codex", {"config_root": "/a"})
    path = home.run_dir / "agent-discovery.json"
    path.write_text(json.dumps({"at": True, "instances": []}), encoding="utf-8")
    assert read_snapshot(home) == {}


def _http_hermes_connect_case(tmp_path, monkeypatch):
    state_home = MemoryHome(tmp_path / "http-state")
    http = http_agents.HttpAgentTarget(8137, Scope(org="local", user="tester"))
    http.prepare_home(state_home)
    root = tmp_path / "JIUWEN_HERMES_HOME"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(root))
    monkeypatch.setattr(
        http_agents, "step_hosts", lambda *_args, **_kwargs: HostWriteResult([])
    )
    instance = {"config_root": str(root.resolve()), "profile": "default"}
    key = instance_key("hermes", instance)
    save_scan_grant(state_home, ScanGrant(dismissed=(key,)))
    result = ProbeResult(
        host="hermes",
        instance=instance,
        evidence=(str(root),),
        memory_roots=(str(root),),
        importable=("fact",),
        state="found",
    )
    return state_home, http, key, result


def test_http_explicit_connect_restores_the_scan_state(tmp_path, monkeypatch):
    state_home, http, key, result = _http_hermes_connect_case(tmp_path, monkeypatch)

    connected = http.connect(state_home, result, restore_scan=True)

    assert connected.state == "complete"
    stored = _load_install(state_home, connected.install_id)
    assert stored is not None and stored.state == STATE_CONNECTED
    grant = load_scan_grant(state_home)
    assert grant.dismissed == ()
    assert key in grant.included


def test_http_explicit_connect_restore_failure_keeps_the_installation(
    tmp_path, monkeypatch
):
    state_home, http, key, result = _http_hermes_connect_case(tmp_path, monkeypatch)

    def fail(*_args, **_kwargs):
        raise OSError("scan.json is not writable")

    monkeypatch.setattr("jiuwen_memory_entry.local.scan.save_scan_grant", fail)

    connected = http.connect(state_home, result, restore_scan=True)

    assert connected.state == "partial"
    assert connected.issue == SCAN_IGNORE_RESTORE_FAILED
    assert "scan include" in connected.message
    stored = _load_install(state_home, connected.install_id)
    assert stored is not None and stored.state == STATE_CONNECTED
    assert load_scan_grant(state_home).dismissed == (key,)


def test_http_explicit_connect_reuses_the_provided_scan_snapshot(tmp_path, monkeypatch):
    state_home, http, key, result = _http_hermes_connect_case(tmp_path, monkeypatch)

    def fail(*_args, **_kwargs):
        raise AssertionError("HTTP connect must not take a second scan snapshot")

    monkeypatch.setattr(http_agents, "scan_ignore_snapshot", fail)

    connected = http.connect(
        state_home,
        result,
        restore_scan=True,
        ignored_before=ScanIgnoreSnapshot(),
    )

    assert connected.state == "complete"
    assert load_scan_grant(state_home).dismissed == (key,)


def test_portal_http_connect_receives_the_pre_connect_snapshot(home, tmp_path):
    root = tmp_path / "JIUWEN_HERMES_HOME"
    profile = root / "profiles" / "one"
    profile.mkdir(parents=True)
    (profile / "config.yaml").touch()
    instance = {"config_root": str(root.resolve()), "profile": "one"}
    seen = []

    class FakeHttp:
        @staticmethod
        def prepare_home(home):
            pass

        @staticmethod
        def connect(
            home,
            result,
            *,
            restore_scan=False,
            ignored_before=None,
            replacements=(),
            replacement_token="",
            reapply=False,
        ):
            seen.append((
                restore_scan, ignored_before, replacements, replacement_token, reapply,
            ))
            return install.ConnectResult("hermes-1", "complete", message="ok")

    result = portal_agents.run_action(
        home,
        "connect",
        probe_target("hermes", instance),
        FakeHttp(),
    )

    assert result["issues"] == [], result
    (
        (
            restore_scan,
            ignored_before,
            replacements,
            replacement_token,
            reapply,
        ),
    ) = seen
    assert restore_scan is True
    assert isinstance(ignored_before, ScanIgnoreSnapshot)
    assert replacements == ()
    assert replacement_token == ""
    assert reapply is True


def test_portal_replacement_requires_confirmation_of_the_current_config(
    home, tmp_path, monkeypatch
):
    root = tmp_path / "JIUWEN_HERMES_HOME"
    profile = root / "profiles" / "one"
    profile.mkdir(parents=True)
    config = profile / "config.yaml"
    config.write_text(
        "mcp_servers:\n"
        "  jiuwen-memory: {url: 'http://old.example/mcp'}\n"
        "  other: {command: keep-this}\n",
        encoding="utf-8",
    )
    instance = {"config_root": str(root.resolve()), "profile": "one"}
    target = probe_target("hermes", instance)
    fake_connect, calls = connect_double(
        home, instance=instance, install_id="hermes-new", require_snapshot=True
    )
    monkeypatch.setattr(install, "connect", fake_connect)

    first = portal_agents.run_action(home, "connect", target)

    assert first["issues"] == ["replacement_required"]
    confirmation = first["confirmation"]
    assert confirmation["host"] == "hermes" and confirmation["target"] == target
    assert confirmation["items"] == [{
        "layer": "mcp",
        "action": "replace",
        "name": "jiuwen-memory",
        "path": str(config),
    }]
    assert len(confirmation["replacement_token"]) == 64
    assert calls == [] and not list(home.installs_dir.glob("*/install.json"))

    config.write_text(
        "mcp_servers:\n"
        "  jiuwen-memory: {url: 'http://changed.example/mcp'}\n"
        "  other: {command: keep-this}\n",
        encoding="utf-8",
    )
    changed = portal_agents.run_action(
        home,
        "connect",
        target,
        replace_confirmed=True,
        replacement_token=confirmation["replacement_token"],
    )

    assert changed["issues"] == ["replacement_required"]
    assert changed["confirmation"]["replacement_token"] != confirmation["replacement_token"]
    assert calls == [] and not list(home.installs_dir.glob("*/install.json"))

    complete = portal_agents.run_action(
        home,
        "connect",
        target,
        replace_confirmed=True,
        replacement_token=changed["confirmation"]["replacement_token"],
    )

    assert complete["issues"] == [] and "confirmation" not in complete
    ((_host, options),) = calls
    assert [item.name for item in options["replacements"]] == ["jiuwen-memory"]
    assert options["replacements"][0].value == {"url": "http://changed.example/mcp"}


def test_portal_confirmation_contains_mcp_skill_and_hook_items(
    home, tmp_path, monkeypatch
):
    root = tmp_path / "JIUWEN_HERMES_HOME"
    profile = root / "profiles" / "one"
    profile.mkdir(parents=True)
    config = profile / "config.yaml"
    config.write_text(
        "mcp_servers:\n"
        "  jiuwen-memory: {url: 'http://old.example/mcp'}\n"
        "memory:\n"
        "  provider: jiuwen_memory\n"
        "  install_id: hermes-old\n",
        encoding="utf-8",
    )
    skill = profile / "skills" / "jiuwen-memory" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("user-owned skill\n", encoding="utf-8")
    plugin = root / "plugins" / "jiuwen_memory"
    plugin.mkdir(parents=True)
    (plugin / ".jiuwen-memory-managed").write_text("digest", encoding="ascii")
    instance = {"config_root": str(root.resolve()), "profile": "one"}
    target = probe_target("hermes", instance)
    fake_connect, calls = connect_double(
        home,
        instance=instance,
        install_id="hermes-new",
        require_snapshot=True,
    )
    monkeypatch.setattr(install, "connect", fake_connect)

    first = portal_agents.run_action(home, "connect", target)

    assert first["issues"] == ["replacement_required"]
    confirmation = first["confirmation"]
    assert {item["layer"] for item in confirmation["items"]} == {
        "mcp", "skill", "hook",
    }
    assert calls == []

    completed = portal_agents.run_action(
        home,
        "connect",
        target,
        replace_confirmed=True,
        replacement_token=confirmation["replacement_token"],
    )

    assert completed["issues"] == []
    ((_host, options),) = calls
    assert {item.layer for item in options["replacements"]} == {
        "mcp", "skill", "hook",
    }
    assert options["replacement_token"] == confirmation["replacement_token"]


def test_portal_reuses_provable_disconnected_residue_without_asking(
    home, tmp_path, monkeypatch
):
    root = tmp_path / "JIUWEN_HERMES_HOME"
    profile = root / "profiles" / "one"
    profile.mkdir(parents=True)
    config = profile / "config.yaml"
    value = {"url": "http://old.example/mcp"}
    config.write_text(
        "mcp_servers:\n"
        "  jiuwen-memory: {url: 'http://old.example/mcp'}\n",
        encoding="utf-8",
    )
    instance = {"config_root": str(root.resolve()), "profile": "one"}
    previous = Installation(
        "hermes-old",
        "hermes",
        "hermes-old",
        Scope(org="local", agent="hermes-old"),
        "default",
        state="disconnected",
        instance=InstanceRef("hermes", **instance),
        entries=[{
            "path": str(config),
            "section": "mcp_servers.jiuwen-memory",
            "layer": "mcp",
            "value": {
                "install_id": "hermes-old",
                "entry": value,
            },
        }],
    )
    _write_record(home, previous)
    fake_connect, calls = connect_double(
        home,
        instance=instance,
        install_id="hermes-old",
        require_snapshot=True,
    )
    monkeypatch.setattr(install, "connect", fake_connect)

    result = portal_agents.run_action(
        home, "connect", probe_target("hermes", instance)
    )

    assert result["issues"] == [] and "confirmation" not in result
    ((_host, options),) = calls
    assert options["reconnect_id"] == "hermes-old"
    assert [item.value for item in options["replacements"]] == [value]


def test_failed_http_reconnect_persists_mcp_only_policy(tmp_path, monkeypatch):
    probe_programs(tmp_path, monkeypatch)
    home = MemoryHome(tmp_path / "http-state")
    http = http_agents.HttpAgentTarget(8137, Scope(org="local", user="tester"))
    http.prepare_home(home)
    codex = tmp_path / "JIUWEN_CODEX_HOME"
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(codex))
    codex.mkdir()
    (codex / "config.toml").touch()
    ref = InstanceRef("codex", str(codex.resolve()))
    previous = Installation(
        "old-codex", "codex", "old-codex", Scope(org="local", agent="old-codex"),
        "default", state="disconnected", instance=ref, hooks=True,
    )
    _write_record(home, previous)

    def fail_bridge(*_args, **_kwargs):
        raise install.BridgeCheckError("mcp_missing")

    monkeypatch.setattr(http_agents, "step_hosts", fail_bridge)
    target = probe_target("codex", {"config_root": ref.config_root})
    assert portal_agents.run_action(home, "connect", target, http)["issues"] == [
        "connect_failed:codex:mcp_missing",
    ]
    stored = _load_install(home, previous.install_id)
    assert stored is not None and stored.mcp_check == "mcp_missing"
    assert stored.hooks is False and stored.capture == "off"


@pytest.mark.parametrize("pending", ["paused", "restore_failed"])
@pytest.mark.parametrize(("host", "options"), [
    ("codex", {}),
    ("hermes", {"profile": "default"}),
    ("hermes", {"profile": "work"}),
    ("workbuddy", {"edition": "community", "scope": "user"}),
    ("workbuddy", {"edition": "enterprise", "scope": "user"}),
    ("dsh", {"profile": "desktop"}),
    ("dsh", {"profile": "web"}),
])
def test_included_swarm_client_needs_explicit_reconnect(home, tmp_path, host, options, pending):
    instance = {"config_root": str(tmp_path / host), **options}
    record = Installation(
        "test-client", host, "test-client", Scope(org="local"), "default",
        state="disconnected", instance=install.canonical_instance(host, instance),
        swarm_pending=pending, swarm_restore=pending == "restore_failed",
    )
    _write_record(home, record)
    grant = ScanGrant(allowed=True, included=(instance_key(host, instance),))
    found = ProbeResult(host, instance, (), (), (), "found")
    report = ScanReport([found], [], [])
    snapshot = {"instances": [{"host": host, "instance": instance}]}
    assert not candidates(home, report, grant, persist=False)
    target = probe_target(host, instance)
    card = next(c for c in client_cards(snapshot, [record], grant) if c["target"] == target)
    assert card["found"] and card["status"] == "disconnected"
    assert "verify_target" not in card


def test_suspended_hermes_profile_does_not_block_included_sibling(home, tmp_path):
    instance = {"config_root": str(tmp_path), "profile": "work"}
    default = {**instance, "profile": "default"}
    previous = Installation(
        "previous", "hermes", "previous", Scope(org="local"), "default",
        state="disconnected", instance=InstanceRef("hermes", **instance),
    )
    paused = Installation(
        "paused", "hermes", "paused", Scope(org="local"), "default",
        state="disconnected", instance=InstanceRef("hermes", **default), swarm_pending="paused",
    )
    for record in (previous, paused):
        _write_record(home, record)
    profiles = [default, instance]
    grant = ScanGrant(allowed=True, included=tuple(instance_key("hermes", p) for p in profiles))
    results = [ProbeResult("hermes", p, (), (), (), "found") for p in profiles]
    assert candidates(home, ScanReport(results, [], []), grant, persist=False) == [results[1]]
    snapshot = {"instances": [{"host": "hermes", "instance": p} for p in profiles]}
    cards = client_cards(snapshot, [previous, paused], grant)
    states = {c["variant"]: c["status"] for c in cards if c["host"] == "hermes"}
    assert states == {"default": "disconnected", "work": "available"}


def test_catalog_selects_newest_failed_install(tmp_path):
    root = str(tmp_path)
    old = Installation(
        "old", "codex", "old", Scope(org="local", agent="old"), "default",
        instance=InstanceRef("codex", root), created_at=1, mcp_check="mcp_missing",
    )
    newer = replace(old, install_id="new", created_at=2, mcp_check="mcp_timeout")
    snapshot = {"at": 1, "instances": [{"host": "codex", "instance": {"config_root": root}}]}
    card = next(card for card in client_cards(snapshot, [old, newer]) if card["host"] == "codex")
    assert (card["status"], card["issue"]) == ("failed", "mcp_timeout")


def test_connect_reports_project_space_access_denied(home, tmp_path, monkeypatch):
    root = tmp_path / "JIUWEN_CODEX_HOME"
    root.mkdir()
    (root / "config.toml").touch()
    target = probe_target("codex", {"config_root": str(root.resolve())})
    failure = install.ConnectResult(
        "codex-test",
        "incomplete",
        message="Service refused membership", issue="project_space_denied",
    )
    monkeypatch.setattr(install, "connect", lambda *_args, **_kwargs: failure)

    result = portal_agents.run_action(home, "connect", target)
    assert result["issues"] == ["connect_failed:codex:project_space_denied"]


def test_status_checks_access_before_reading_local_state(home, tmp_path):
    manager = portal_agents.PortalAgentConnections(home, lambda *_: False)
    assert manager.request({}, None) == portal_agents.public_status()
    with pytest.raises(PermissionDeniedError):
        manager.request({"action": "enable"}, None)
    with pytest.raises(PermissionDeniedError):
        manager.request({"action": "verify", "target": "old"}, None)
    assert not (home.root / "scan.json").exists()
    manager = portal_agents.PortalAgentConnections(MemoryHome(tmp_path / "absent"), lambda *_: True)
    status = manager.request({}, None)
    assert status["availability"] == "uninitialized" and status["document_root"]
    with pytest.raises(ConflictError):
        manager.request({"action": "enable"}, None)
    manager.request({"action": "disable"}, None)
    assert not manager.home.root.exists()
    invalid = ({"action": "scan", "initialize": True}, {"action": "enable", "initialize": "yes"})
    for payload in invalid:
        with pytest.raises(ValidationError):
            manager.request(payload, None)
    with pytest.raises(ValidationError):
        portal_agents.portal_action({"action": "connect", "target": "anything", "path": "override"})
    for replacement in (
        {"replace": True},
        {"replace": True, "replacement_token": "invalid"},
        {"replace": False, "replacement_token": "a" * 64},
    ):
        with pytest.raises(ValidationError):
            portal_agents.portal_action(
                {"action": "connect", "target": "anything", **replacement}
            )
    with pytest.raises(ValidationError, match="unknown Agent connections action"):
        portal_agents.portal_action({
            "action": "cleanup",
            "target": "dsh-current",
        })


def test_disable_auto_connect_preserves_incompatible_grant(home):
    path = home.root / "scan.json"
    text = '{"allowed": true, "extra_dirs": ["/legacy/project"]}\n'
    path.write_text(text, encoding="utf-8")
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)

    status = manager.request({"action": "disable"}, None)

    assert status["auto_connect"] is False
    assert path.read_text(encoding="utf-8") == text


def _launcher_target(home, tmp_path, monkeypatch):
    root = tmp_path / "JIUWEN_CODEX_HOME"
    root.mkdir()
    (root / "config.toml").write_text("", encoding="utf-8")
    snapshot = {
        "at": 1,
        "instances": [{
            "host": "codex",
            "instance": {"config_root": str(root.resolve())},
            "state": "suspected",
            "blocker": "installation_unverified",
        }],
    }
    save_snapshot(home, snapshot)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    target = probe_target("codex", {"config_root": str(root.resolve())})
    launcher = tmp_path / "bin" / "codex"
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o755)
    return target, launcher, snapshot


def _scanning_manager(home, snapshot, monkeypatch, *, runner=None, **kwargs):
    def result_runner(_args, *, stdout, **_ignored):
        stdout.write(json.dumps({"snapshot": snapshot, "issues": []}).encode())

    manager = portal_agents.PortalAgentConnections(
        home, lambda *_: True, child_runner=runner or result_runner, **kwargs,
    )
    monkeypatch.setattr("threading.Thread.start", lambda worker: worker.run())
    assert not manager.request({"action": "scan"}, None)["busy"]
    return manager


def test_set_launcher_rejects_disk_only_snapshot_without_writing(
    home, tmp_path, monkeypatch,
):
    target, launcher, _snapshot = _launcher_target(home, tmp_path, monkeypatch)
    save_scan_grant(home, ScanGrant(allowed=True))
    state_path = home.root / "scan.json"
    before = state_path.read_bytes()
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)

    with pytest.raises(ValidationError, match="client selection changed"):
        manager.request({
            "action": "set_launcher",
            "target": target,
            "path": str(launcher),
        }, None)

    assert state_path.read_bytes() == before


def test_set_launcher_rejects_target_after_current_scan_drops_instance(
    home, tmp_path, monkeypatch,
):
    target, launcher, snapshot = _launcher_target(home, tmp_path, monkeypatch)
    save_scan_grant(home, ScanGrant(allowed=True))
    state_path = home.root / "scan.json"
    before = state_path.read_bytes()
    results = iter((snapshot, {"at": 2, "instances": []}))

    def run(_args, *, stdout, **_kwargs):
        stdout.write(json.dumps({
            "snapshot": next(results),
            "issues": [],
        }).encode())

    manager = portal_agents.PortalAgentConnections(
        home, lambda *_: True, child_runner=run,
    )
    monkeypatch.setattr("threading.Thread.start", lambda worker: worker.run())
    assert not manager.request({"action": "scan"}, None)["busy"]
    assert not manager.request({"action": "scan"}, None)["busy"]

    with pytest.raises(ValidationError, match="client selection changed"):
        manager.request({
            "action": "set_launcher",
            "target": target,
            "path": str(launcher),
        }, None)

    assert state_path.read_bytes() == before


def test_status_does_not_use_newer_disk_snapshot_for_launcher_target(
    home, tmp_path, monkeypatch,
):
    _target, _launcher, snapshot = _launcher_target(home, tmp_path, monkeypatch)
    manager = _scanning_manager(home, snapshot, monkeypatch)
    save_snapshot(home, {
        "at": 2,
        "instances": [{
            "host": "codex",
            "instance": {"config_root": "/disk-only-codex"},
            "state": "suspected",
            "blocker": "installation_unverified",
        }],
    })

    status = manager.request({}, None)

    card = next(item for item in status["clients"] if item["host"] == "codex")
    assert card["status"] == "not_ready"
    assert "instance_target" not in card


def test_set_launcher_updates_only_the_scanned_instance(home, tmp_path, monkeypatch):
    target, launcher, _snapshot = _launcher_target(home, tmp_path, monkeypatch)
    root = Path(os.environ["JIUWEN_CODEX_HOME"])
    save_scan_grant(home, ScanGrant(allowed=True))
    rescans = []

    def run(args, *, stdout, **_kwargs):
        rescans.append((args[4], args[5]))
        stdout.write(json.dumps(portal_agents.run_action(home, args[4], args[5])).encode())

    manager = portal_agents.PortalAgentConnections(
        home, lambda *_: True, child_runner=run,
    )
    monkeypatch.setattr("threading.Thread.start", lambda worker: worker.run())
    assert not manager.request({"action": "scan"}, None)["busy"]
    rescans.clear()

    status = manager.request({
        "action": "set_launcher",
        "target": target,
        "path": str(launcher),
    }, None)

    key = instance_key("codex", {"config_root": str(root.resolve())})
    assert load_scan_grant(home).launcher_overrides == {key: str(launcher.absolute())}
    assert rescans == [("scan", "")]
    card = next(
        client for client in status["clients"]
        if client["host"] == "codex"
    )
    assert card["status"] == "available"
    assert card["target"] == target
    with pytest.raises(ValidationError):
        portal_agents.portal_action({"action": "set_launcher", "target": target})
    with pytest.raises(ValidationError):
        manager.request({
            "action": "set_launcher",
            "target": target,
            "path": str(tmp_path / "not-codex"),
        }, None)


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks are unavailable")
def test_set_launcher_rejects_symlink_loop_without_writing(
    home, tmp_path, monkeypatch,
):
    target, _launcher, snapshot = _launcher_target(home, tmp_path, monkeypatch)
    save_scan_grant(home, ScanGrant(allowed=True))
    state_path = home.root / "scan.json"
    before = state_path.read_bytes()
    directory = tmp_path / "launcher-loop"
    directory.mkdir()
    first = directory / "codex"
    second = directory / "codex-other"
    first.symlink_to(second)
    second.symlink_to(first)
    manager = _scanning_manager(home, snapshot, monkeypatch)

    with pytest.raises(ValidationError, match="valid absolute codex executable"):
        manager.request({
            "action": "set_launcher",
            "target": target,
            "path": str(first),
        }, None)

    assert state_path.read_bytes() == before


def test_set_launcher_is_rejected_before_writing_when_slot_is_busy(
    home, tmp_path, monkeypatch,
):
    target, launcher, snapshot = _launcher_target(home, tmp_path, monkeypatch)
    save_scan_grant(home, ScanGrant(allowed=True))
    path = home.root / "scan.json"
    before = path.read_bytes()
    manager = _scanning_manager(home, snapshot, monkeypatch)
    monkeypatch.setattr("threading.Thread.start", lambda _worker: None)
    assert manager.request({"action": "scan"}, None)["busy"]

    with pytest.raises(ConflictError):
        manager.request({
            "action": "set_launcher",
            "target": target,
            "path": str(launcher),
        }, None)

    assert path.read_bytes() == before


def test_set_launcher_is_rejected_before_writing_while_stopping(
    home, tmp_path, monkeypatch,
):
    target, launcher, snapshot = _launcher_target(home, tmp_path, monkeypatch)
    save_scan_grant(home, ScanGrant(allowed=True))
    path = home.root / "scan.json"
    before = path.read_bytes()
    stopping = threading.Event()
    manager = _scanning_manager(
        home, snapshot, monkeypatch, stopping=stopping,
    )
    stopping.set()

    with pytest.raises(ConflictError):
        manager.request({
            "action": "set_launcher",
            "target": target,
            "path": str(launcher),
        }, None)

    assert path.read_bytes() == before


def test_set_launcher_does_not_write_after_worker_generation_is_lost(
    home, tmp_path, monkeypatch,
):
    target, launcher, snapshot = _launcher_target(home, tmp_path, monkeypatch)
    save_scan_grant(home, ScanGrant(allowed=True))
    path = home.root / "scan.json"
    before = path.read_bytes()
    generation = [""]
    manager = _scanning_manager(
        home,
        snapshot,
        monkeypatch,
        stopping=threading.Event(),
        worker_generation=lambda: generation[0],
    )
    generation[0] = "stale-generation"

    def lost(_home, _generation=""):
        raise ConflictError(message="worker stopped")

    monkeypatch.setattr(portal_agents, "_check_connection", lost)
    with pytest.raises(ConflictError, match="worker stopped"):
        manager.request({
            "action": "set_launcher",
            "target": target,
            "path": str(launcher),
        }, None)

    assert path.read_bytes() == before


@pytest.mark.parametrize("existing", [False, True])
def test_set_launcher_rolls_back_when_worker_cannot_start(
    home, tmp_path, monkeypatch, existing,
):
    target, launcher, snapshot = _launcher_target(home, tmp_path, monkeypatch)
    path = home.root / "scan.json"
    if existing:
        save_scan_grant(home, ScanGrant(allowed=True))
    before = path.read_bytes() if existing else None
    manager = _scanning_manager(home, snapshot, monkeypatch)

    def fail(_worker):
        raise RuntimeError("thread unavailable")

    monkeypatch.setattr("threading.Thread.start", fail)

    status = manager.request({
        "action": "set_launcher",
        "target": target,
        "path": str(launcher),
    }, None)

    assert not status["busy"]
    assert status["issues"] == ["worker_failed"]
    assert (path.read_bytes() if path.exists() else None) == before


def test_failed_launcher_start_preserves_a_newer_scan_grant(
    home, tmp_path, monkeypatch,
):
    target, launcher, snapshot = _launcher_target(home, tmp_path, monkeypatch)
    save_scan_grant(home, ScanGrant(allowed=True))
    manager = _scanning_manager(home, snapshot, monkeypatch)

    def fail_after_update(_worker):
        save_scan_grant(home, ScanGrant(allowed=True, dismissed=("newer-decision",)))
        raise RuntimeError("thread unavailable")

    monkeypatch.setattr("threading.Thread.start", fail_after_update)
    status = manager.request({
        "action": "set_launcher",
        "target": target,
        "path": str(launcher),
    }, None)

    assert not status["busy"]
    assert load_scan_grant(home).dismissed == ("newer-decision",)


def test_targeted_restore_replacement_requires_target_replace_and_token():
    assert portal_agents.portal_action({"action": "retry_swarm"}) == (
        "retry_swarm", "", False, "",
    )
    token = "c" * 64
    assert portal_agents.portal_action({
        "action": "retry_swarm",
        "target": "dsh-current",
        "replace": True,
        "replacement_token": token,
    }) == ("retry_swarm", "dsh-current", True, token)

    for payload in (
        {"action": "retry_swarm", "target": "dsh-current"},
        {"action": "retry_swarm", "replace": True, "replacement_token": token},
        {
            "action": "retry_swarm",
            "target": "dsh-current",
            "replace": True,
            "replacement_token": "invalid",
        },
    ):
        with pytest.raises(ValidationError):
            portal_agents.portal_action(payload)


def test_legacy_shared_dsh_install_is_reported_as_conflict():
    both = Installation(
        "old-dsh",
        "dsh",
        "old-dsh",
        Scope(org="local", agent="dsh"),
        "default",
        state=STATE_CONNECTED,
        instance=InstanceRef("dsh", "/dsh"),
    )
    cards = [c for c in client_cards({}, [both]) if c["host"] == "dsh"]
    assert [(c["variant"], c["conflict"], c["target"]) for c in cards] == [
        ("desktop", True, None),
        ("web", True, None),
    ]
    assert all(c["install_ids"] == ["old-dsh"] for c in cards)
    assert all("verify_target" not in c for c in cards)


def test_dsh_conflict_is_one_card_without_an_action_target():
    root = "/dsh"
    records = [
        Installation(
            install_id=install_id,
            host="dsh",
            connector_id=install_id,
            actor=Scope(org="local", agent=install_id),
            project="default",
            state=STATE_CONNECTED,
            instance=InstanceRef("dsh", root, profile="desktop"),
        )
        for install_id in ("dsh-one", "dsh-two")
    ]
    snapshot = {
        "at": 1,
        "instances": [{
            "host": "dsh",
            "instance": {"config_root": root, "profile": "desktop"},
            "importable": True,
        }],
    }

    cards = [card for card in client_cards(snapshot, records) if card["host"] == "dsh"]

    desktop = [card for card in cards if card["variant"] == "desktop"]
    assert len(desktop) == 1
    assert desktop[0]["conflict"] is True
    assert desktop[0]["target"] is None and "verify_target" not in desktop[0]
    assert set(desktop[0]["install_ids"]) == {"dsh-one", "dsh-two"}
    assert desktop[0]["history_importable"]


def test_multiple_disconnected_dsh_records_remain_reconnectable(tmp_path):
    root = str(tmp_path / "dsh")
    ref = InstanceRef("dsh", root, profile="web")
    records = [
        Installation(
            install_id,
            "dsh",
            install_id,
            Scope(org="local", agent="dsh"),
            "default",
            state="disconnected",
            instance=ref,
            created_at=created_at,
        )
        for install_id, created_at in (("dsh-old", 1.0), ("dsh-current", 2.0))
    ]

    ownership = install.dsh_profile_ownership(records, ref)
    assert ownership.state == "disconnected"
    assert ownership.install_ids == ("dsh-current",)

    snapshot = {
        "at": 1,
        "instances": [{
            "host": "dsh",
            "instance": {"config_root": root, "profile": "web"},
        }],
    }
    web = next(
        card for card in client_cards(snapshot, records)
        if card["host"] == "dsh" and card["variant"] == "web"
    )
    assert web["status"] == "disconnected"
    assert web["target"]
    assert not web.get("conflict")


def test_dsh_cards_keep_different_config_roots_separate():
    roots = ("/dsh-a", "/dsh-b")
    snapshot = {
        "at": 1,
        "instances": [
            {
                "host": "dsh",
                "instance": {"config_root": root, "profile": "desktop"},
            }
            for root in roots
        ],
    }

    desktop = [
        card for card in client_cards(snapshot, [])
        if card["host"] == "dsh" and card["variant"] == "desktop"
    ]

    assert len(desktop) == 2
    assert {card["label"] for card in desktop} == {"dsh-a", "dsh-b"}
    assert len({card["target"] for card in desktop}) == 2


def test_portal_reports_conflict_when_a_dsh_card_becomes_stale(home, monkeypatch):
    instance = {"config_root": "/dsh", "profile": "desktop"}
    for install_id in ("dsh-one", "dsh-two"):
        _write_record(
            home,
            Installation(
                install_id=install_id,
                host="dsh",
                connector_id=install_id,
                actor=Scope(org="local", agent=install_id),
                project="default",
                state=STATE_CONNECTED,
                instance=InstanceRef("dsh", **instance),
            ),
        )
    result = ProbeResult(
        host="dsh",
        instance=instance,
        evidence=(),
        memory_roots=(),
        importable=(),
        state="found",
    )
    monkeypatch.setattr(portal_agents, "probe_all", lambda _grant: ScanReport([result], [], []))

    response = portal_agents.run_action(home, "connect", probe_target("dsh", instance))

    assert response["issues"] == ["connect_failed:dsh:host_config_conflict"]


def test_catalog_reports_active_legacy_shared_as_conflict():
    old = Installation(
        "old-dsh", "dsh", "old-dsh", Scope(org="local", agent="dsh"), "default",
        state=STATE_CONNECTED, instance=InstanceRef("dsh", "/dsh"),
        entries=[{"value": {"profile": "desktop"}}, {"value": {"profile": "dsh-tui"}}],
    )
    terminal = replace(
        old, install_id="old-terminal", instance=InstanceRef("dsh", "/other", profile="dsh-tui"),
    )
    snapshot = {"instances": [
        {"host": "dsh", "instance": {"config_root": "/dsh", "profile": "dsh-tui"}},
    ]}

    cards = [c for c in client_cards(snapshot, [old, terminal]) if c["host"] == "dsh"]

    assert [(c["variant"], c["status"], c["target"]) for c in cards] == [
        ("desktop", "failed", None),
        ("web", "missing", None),
    ]
    assert cards[0]["conflict"] is True
    assert cards[0]["install_ids"] == ["old-dsh"]
    assert "verify_target" not in cards[0]
    assert "import_target" not in cards[0]
    assert "import_target" not in cards[1]


@pytest.mark.parametrize("custom_home", [False, True])
def test_old_desktop_retries_with_original_settings(tmp_path, monkeypatch, custom_home):
    probe_programs(tmp_path, monkeypatch)
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(tmp_path))
    if custom_home:
        monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(tmp_path / "custom-home"))
    else:
        monkeypatch.delenv("JIUWEN_MEMORY_HOME", raising=False)
    home = resolve_home()
    home.run_dir.mkdir(parents=True)
    home.service_config.write_text("{}", encoding="utf-8")
    root = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(root))
    desktop = root / "profiles" / "desktop"
    desktop.mkdir(parents=True)
    record = Installation(
        "dsh-old", "dsh", "dsh-old", Scope(org="local", agent="dsh-old"), "default",
        profile="desktop", state=STATE_CONNECTED, hooks=False,
        instance=InstanceRef("dsh", str(root), profile="desktop"),
    )
    _write_record(home, record)
    original = replace(_host_install(home, record), memory_home="")
    DshMcpWriter().merge(original)
    config = desktop / "cordis.patch.yml"
    before = config.read_bytes()
    monkeypatch.setattr(install.discovery_module, "ensure_service", lambda _: None)
    has_sdk = False

    def check(launch, directory):
        assert launch == original and directory == home.run_dir
        if not has_sdk:
            raise install.BridgeCheckError("mcp_missing")

    monkeypatch.setattr(install, "check_bridge", check)

    def card():
        status = portal_agents.PortalAgentConnections(home, lambda *_: True).request({}, None)
        return next(c for c in status["clients"] if c["variant"] == "desktop")

    assert card()["status"] == "unverified"
    assert portal_agents.run_action(home, "verify", record.install_id)["issues"] == [
        "connect_failed:dsh:mcp_missing"
    ]
    assert (card()["status"], card()["issue"]) == ("failed", "mcp_missing")
    has_sdk = True
    result = portal_agents.run_action(home, "verify", record.install_id)
    assert not result["issues"]
    verified = client_cards(result["snapshot"], [_load_install(home, record.install_id)])
    assert next(c for c in verified if c["variant"] == "desktop")["status"] == "connected"
    assert config.read_bytes() == before
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path / "moved"))
    assert portal_agents.run_action(home, "verify", record.install_id)["issues"] == [
        "host_not_found:dsh-old"
    ]
    assert card()["status"] == "unverified"


@pytest.mark.parametrize(
    ("initial", "present", "failure"),
    [(None, True, ""), (False, True, ""), (True, False, ""),
     (None, True, "mcp_timeout")],
)
def test_verify_refreshes_catalog_without_a_separate_scan(
    home, tmp_path, monkeypatch, initial, present, failure
):
    root = tmp_path / "JIUWEN_CODEX_HOME"
    root.mkdir()
    record = Installation(
        "codex-test", "codex", "codex-test", Scope(org="local", agent="codex-test"),
        "default", state=STATE_CONNECTED, hooks=False, mcp_check="verified",
        instance=InstanceRef("codex", str(root)),
    )
    _write_record(home, record)
    CodexMcpWriter.merge(_host_install(home, record))
    config = root / "config.toml"
    before = config.read_bytes()
    installed = present
    bridge_calls = []
    monkeypatch.setattr(
        "shutil.which", lambda name: str(tmp_path / "programs/codex.exe")
        if name == "codex" and installed else None,
    )
    monkeypatch.setattr(install.discovery_module, "ensure_service", lambda _: None)

    def check(launch, directory):
        bridge_calls.append(launch)
        if failure:
            raise install.BridgeCheckError(failure)

    def run(args, *, stdout, **kwargs):
        result = portal_agents.run_action(home, args[4], args[5])
        stdout.write(json.dumps(result).encode())

    monkeypatch.setattr(install, "check_bridge", check)
    monkeypatch.setattr(portal_agents.subprocess, "run", run)
    monkeypatch.setattr("threading.Thread.start", lambda worker: worker.run())
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)
    if initial is not None:
        installed = initial
        manager.request({"action": "scan"}, None)
        installed = present
    else:
        save_snapshot(home, {"at": 1, "instances": [
            {"host": "codex", "instance": {"config_root": str(root)}},
        ]})
        assert next(c for c in manager.request({}, None)["clients"]
                    if c["host"] == "codex")["status"] == "unverified"

    status = manager.request({"action": "verify", "target": record.install_id}, None)
    card = next(c for c in status["clients"] if c["host"] == "codex")

    assert not status["busy"] and status["scanned"]
    assert card["found"] == present
    assert card["status"] == ("unverified" if not present else "failed" if failure else "connected")
    expected = [f"host_not_found:{record.install_id}"] if not present else (
        [f"connect_failed:codex:{failure}"] if failure else []
    )
    assert status["issues"] == expected
    assert len(bridge_calls) == int(present)
    assert config.read_bytes() == before
    assert _load_install(home, record.install_id).state == STATE_CONNECTED
    assert not load_scan_grant(home).allowed


def test_enable_on_empty_machine_starts_service_and_records_scan(home, monkeypatch):
    starts = []
    monkeypatch.setattr("jiuwen_memory_entry.local.discovery.ensure_service", starts.append)
    save_scan_grant(home, ScanGrant(allowed=True, auto_connect=True))
    result = portal_agents.run_action(home, "enable", "")
    assert starts == [home] and result["snapshot"]["instances"] == []
    assert read_snapshot(home) == result["snapshot"]


def test_enable_requests_confirmation_before_replacing_old_configuration(
    home, tmp_path, monkeypatch
):
    root = tmp_path / "JIUWEN_CODEX_HOME"
    root.mkdir()
    config = root / "config.toml"
    config.write_text(
        '[mcp_servers.jiuwen-memory]\nurl = "http://old.example/mcp"\n',
        encoding="utf-8",
    )
    instance = {"config_root": str(root.resolve())}
    target = probe_target("codex", instance)
    report = ScanReport([
        ProbeResult(
            "codex", instance, (str(config),), (str(root),), ("fact",), "found",
        ),
    ], [], [])
    monkeypatch.setattr(portal_agents, "probe_all", lambda _grant: report)
    monkeypatch.setattr(
        "jiuwen_memory_entry.local.discovery.ensure_service", lambda _home: None,
    )
    save_scan_grant(home, ScanGrant(allowed=True, auto_connect=True))
    fake_connect, calls = connect_double(
        home, instance=instance, install_id="codex-new", require_snapshot=True,
    )
    monkeypatch.setattr(install, "connect", fake_connect)

    first = portal_agents.run_action(home, "enable", "")

    assert first["issues"] == ["replacement_required"]
    confirmation = first["confirmation"]
    assert confirmation["host"] == "codex"
    assert confirmation["target"] == target
    assert [item["name"] for item in confirmation["items"]] == ["jiuwen-memory"]
    assert calls == [] and not list(home.installs_dir.glob("*/install.json"))
    grant = load_scan_grant(home)
    assert grant.auto_connect and not grant.failures and not grant.manual

    completed = portal_agents.run_action(
        home,
        "connect",
        target,
        replace_confirmed=True,
        replacement_token=confirmation["replacement_token"],
    )

    assert completed["issues"] == [] and "confirmation" not in completed
    ((_host, options),) = calls
    assert [item.name for item in options["replacements"]] == ["jiuwen-memory"]


def test_saved_auto_scan_surfaces_replacement_confirmation(home):
    root = home.root.parent / "JIUWEN_CODEX_HOME"
    root.mkdir()
    config = root / "config.toml"
    config.write_text(
        '[mcp_servers.jiuwen-memory]\nurl = "http://old.example/mcp"\n',
        encoding="utf-8",
    )
    before = config.read_bytes()
    instance = {"config_root": str(root.resolve())}
    save_snapshot(home, {
        "at": 1,
        "instances": [{
            "host": "codex",
            "instance": instance,
            "state": "found",
            "auto_connect_eligible": True,
        }],
    })
    save_scan_grant(home, ScanGrant(allowed=True, auto_connect=True))
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)

    status = manager.request({}, None)

    confirmation = status["confirmation"]
    assert confirmation["host"] == "codex"
    assert confirmation["target"] == probe_target("codex", instance)
    assert [item["name"] for item in confirmation["items"]] == ["jiuwen-memory"]
    assert len(confirmation["replacement_token"]) == 64
    assert config.read_bytes() == before
    assert not list(home.installs_dir.glob("*/install.json"))


@pytest.mark.parametrize("eligible", [False, None])
def test_saved_auto_scan_ignores_snapshot_without_background_eligibility(
    home, eligible, monkeypatch,
):
    root = home.root.parent / "JIUWEN_CODEX_HOME"
    root.mkdir()
    (root / "config.toml").write_text(
        '[mcp_servers.jiuwen-memory]\nurl = "http://old.example/mcp"\n',
        encoding="utf-8",
    )
    instance = {"config_root": str(root.resolve())}
    entry = {"host": "codex", "instance": instance, "state": "found"}
    if eligible is not None:
        entry["auto_connect_eligible"] = eligible
    save_snapshot(home, {"at": 1, "instances": [entry]})
    save_scan_grant(home, ScanGrant(allowed=True, auto_connect=True))
    monkeypatch.setattr(
        install,
        "replacement_check",
        lambda *_args, **_kwargs: pytest.fail(
            "foreground-only snapshot must not enter background replacement preflight"
        ),
    )
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)

    status = manager.request({}, None)

    assert status["confirmation"] is None
    assert "replacement_required" not in status["issues"]


def test_auto_worker_confirmation_is_derived_and_clears_when_disabled(
    home, tmp_path, monkeypatch
):
    for name in ("JIUWEN_CODEX_HOME", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "codex"
    root.mkdir()
    config = root / "config.toml"
    config.write_text(
        '[mcp_servers.jiuwen-memory]\nurl = "http://old.example/mcp"\n',
        encoding="utf-8",
    )
    instance = {"config_root": str(root.resolve())}
    snapshot = {
        "at": 1,
        "instances": [{
            "host": "codex",
            "instance": instance,
            "state": "found",
            "auto_connect_eligible": True,
        }],
    }
    save_snapshot(home, snapshot)
    save_scan_grant(home, ScanGrant(
        allowed=True,
        auto_connect=True,
        host_homes={"JIUWEN_CODEX_HOME": str(root)},
    ))
    confirmation = {
        "host": "codex",
        "target": probe_target("codex", instance),
        "items": [],
        "replacement_token": "a" * 64,
    }
    result = {
        "snapshot": snapshot,
        "issues": [
            "replacement_required",
            "connect_failed:workbuddy:mcp_timeout",
        ],
        "confirmation": confirmation,
    }

    def run(_args, *, stdout, **_kwargs):
        stdout.write(json.dumps(result).encode())

    monkeypatch.setattr(portal_agents.subprocess, "run", run)
    monkeypatch.setattr("threading.Thread.start", lambda worker: worker.run())
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)

    status = manager.request({"action": "enable"}, None)

    assert status["confirmation"]["host"] == "codex"
    assert "replacement_required" in status["issues"]
    assert "connect_failed:workbuddy:mcp_timeout" in status["issues"]
    disabled = manager.request({"action": "disable"}, None)
    assert not disabled["auto_connect"]
    assert disabled["confirmation"] is None
    assert "replacement_required" not in disabled["issues"]
    assert "connect_failed:workbuddy:mcp_timeout" in disabled["issues"]


def test_manual_worker_confirmation_survives_auto_connect_disable(home, monkeypatch):
    root = home.root.parent / "JIUWEN_CODEX_HOME"
    instance = {"config_root": str(root.resolve())}
    save_snapshot(home, {
        "at": 1,
        "instances": [{
            "host": "codex",
            "instance": instance,
            "state": "found",
            "auto_connect_eligible": True,
        }],
    })
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)
    card = next(
        client for client in manager.request({}, None)["clients"] if client["host"] == "codex"
    )
    target = card.get("connect_target") or card.get("target")
    assert target
    confirmation = {
        "host": "codex",
        "target": target,
        "items": [],
        "replacement_token": "b" * 64,
    }
    result = {
        "snapshot": {},
        "issues": ["replacement_required"],
        "confirmation": confirmation,
    }

    def run(_args, *, stdout, **_kwargs):
        stdout.write(json.dumps(result).encode())

    monkeypatch.setattr(portal_agents.subprocess, "run", run)
    monkeypatch.setattr("threading.Thread.start", lambda worker: worker.run())

    status = manager.request({"action": "connect", "target": target}, None)

    assert status["confirmation"] == confirmation
    disabled = manager.request({"action": "disable"}, None)

    assert disabled["confirmation"] == confirmation
    assert "replacement_required" in disabled["issues"]


def test_saved_auto_scan_uses_grant_host_home_without_process_environment(
    home, tmp_path, monkeypatch
):
    for name in ("JIUWEN_CODEX_HOME", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "custom-codex"
    root.mkdir()
    config = root / "config.toml"
    config.write_text(
        '[mcp_servers.jiuwen-memory]\nurl = "http://old.example/mcp"\n',
        encoding="utf-8",
    )
    instance = {"config_root": str(root.resolve())}
    save_snapshot(home, {
        "at": 1,
        "instances": [{
            "host": "codex",
            "instance": instance,
            "state": "found",
            "auto_connect_eligible": True,
        }],
    })
    save_scan_grant(home, ScanGrant(
        allowed=True,
        auto_connect=True,
        host_homes={"JIUWEN_CODEX_HOME": str(root)},
    ))
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)

    status = manager.request({}, None)

    assert status["confirmation"]["host"] == "codex"
    assert status["confirmation"]["target"] == probe_target("codex", instance)
    assert status["confirmation"]["items"][0]["name"] == "jiuwen-memory"
    assert "JIUWEN_CODEX_HOME" not in os.environ
    assert "CODEX_HOME" not in os.environ
    assert config.read_text(encoding="utf-8").endswith('http://old.example/mcp"\n')


def test_saved_auto_scan_skips_invalid_candidate_and_checks_next(
    home, tmp_path, monkeypatch
):
    from jiuwen_memory_entry.local.hosts import ReplacementItem

    codex = tmp_path / "stale-codex"
    hermes = tmp_path / "hermes"
    save_snapshot(home, {
        "at": 1,
        "instances": [
            {
                "host": "codex",
                "instance": {"config_root": str(codex)},
                "state": "found",
                "auto_connect_eligible": True,
            },
            {
                "host": "hermes",
                "instance": {"config_root": str(hermes), "profile": ""},
                "state": "found",
                "auto_connect_eligible": True,
            },
        ],
    })
    save_scan_grant(home, ScanGrant(
        allowed=True,
        auto_connect=True,
        host_homes={
            "JIUWEN_CODEX_HOME": str(codex),
            "JIUWEN_HERMES_HOME": str(hermes),
        },
    ))
    checked = install.ReplacementCheck(
        (
            ReplacementItem(
                "mcp",
                str(hermes / "config.yaml"),
                "jiuwen-memory",
                {"url": "http://old.example/mcp"},
            ),
        ),
        token="d" * 64,
    )

    def replacement_check(_home, host, _ref, **_kwargs):
        if host == "codex":
            raise ValidationError("host configuration directory changed; scan again")
        return checked

    monkeypatch.setattr(install, "replacement_check", replacement_check)
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)

    status = manager.request({}, None)

    assert status["clients"]
    assert status["confirmation"]["host"] == "hermes"
    assert status["confirmation"]["items"] == [{
        "layer": "mcp",
        "path": str(hermes / "config.yaml"),
        "name": "jiuwen-memory",
        "action": "replace",
    }]


def test_saved_auto_scan_prompts_for_known_residual(
    home, tmp_path, monkeypatch
):
    from jiuwen_memory_entry.local.hosts import ReplacementItem

    root = tmp_path / "codex"
    instance = {"config_root": str(root)}
    save_snapshot(home, {
        "at": 1,
        "instances": [{
            "host": "codex",
            "instance": instance,
            "state": "found",
            "auto_connect_eligible": True,
        }],
    })
    save_scan_grant(home, ScanGrant(
        allowed=True,
        auto_connect=True,
        host_homes={"JIUWEN_CODEX_HOME": str(root)},
    ))
    checked = install.ReplacementCheck(
        (
            ReplacementItem(
                "mcp",
                str(root / "config.toml"),
                "jiuwen-memory",
                {"url": "http://old.example/mcp"},
            ),
        ),
        known_residual=True,
        token="f" * 64,
    )
    monkeypatch.setattr(install, "replacement_check", lambda *a, **k: checked)
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)

    status = manager.request({}, None)

    assert status["confirmation"]["host"] == "codex"
    assert status["confirmation"]["replacement_token"] == "f" * 64


def test_saved_auto_scan_reports_replacement_conflict_issue(
    home, tmp_path, monkeypatch
):
    from jiuwen_memory_entry.local.hosts import HostConfigConflict

    root = tmp_path / "codex"
    save_snapshot(home, {
        "at": 1,
        "instances": [{
            "host": "codex",
            "instance": {"config_root": str(root)},
            "state": "found",
            "auto_connect_eligible": True,
        }],
    })
    save_scan_grant(home, ScanGrant(
        allowed=True,
        auto_connect=True,
        host_homes={"JIUWEN_CODEX_HOME": str(root)},
    ))

    def replacement_check(*_args, **_kwargs):
        raise HostConfigConflict("multiple active installations")

    monkeypatch.setattr(install, "replacement_check", replacement_check)
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)

    status = manager.request({}, None)

    assert status["clients"] and status["confirmation"] is None
    assert status["issues"] == ["connect_failed:codex:host_config_conflict"]


def test_saved_auto_scan_ignores_not_ready_candidates(
    home, tmp_path, monkeypatch
):
    root = tmp_path / "codex"
    save_snapshot(home, {
        "at": 1,
        "instances": [{
            "host": "codex",
            "instance": {"config_root": str(root)},
            "state": "suspected",
            "blocker": "client_not_initialized",
        }],
    })
    save_scan_grant(home, ScanGrant(
        allowed=True,
        auto_connect=True,
        host_homes={"JIUWEN_CODEX_HOME": str(root)},
    ))
    monkeypatch.setattr(
        install,
        "replacement_check",
        lambda *_args, **_kwargs: pytest.fail("not-ready candidate must not be checked"),
    )
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)

    status = manager.request({}, None)

    assert status["confirmation"] is None and not status["issues"]


def test_saved_auto_scan_uses_http_url_for_pending_confirmation(
    home, tmp_path, monkeypatch
):
    from jiuwen_memory_entry.local.hosts import ReplacementItem

    root = tmp_path / "codex"
    instance = {"config_root": str(root)}
    snapshot = {
        "at": 1,
        "instances": [{
            "host": "codex",
            "instance": instance,
            "state": "found",
            "auto_connect_eligible": True,
        }],
    }
    grant = ScanGrant(
        allowed=True,
        auto_connect=True,
        host_homes={"JIUWEN_CODEX_HOME": str(root)},
    )
    save_snapshot(home, snapshot)
    save_scan_grant(home, grant)
    checked = install.ReplacementCheck(
        (
            ReplacementItem(
                "mcp",
                str(root / "config.toml"),
                "jiuwen-memory",
                {"url": "http://old.example/mcp"},
            ),
        ),
        token="1" * 64,
    )
    seen = []

    def replacement_check(_home, _host, _ref, *, http_url=""):
        seen.append(http_url)
        return checked

    monkeypatch.setattr(install, "replacement_check", replacement_check)
    http = SimpleNamespace(
        url="http://127.0.0.1:8123/portal/agent-mcp",
        origin="http://127.0.0.1:8123",
    )
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True, http=http)

    status = manager.request({}, None)

    assert status["confirmation"]["host"] == "codex"
    assert "replacement_required" in status["issues"]
    assert seen == ["http://127.0.0.1:8123/portal/agent-mcp"]


def test_saved_auto_scan_confirms_candidates_one_at_a_time(
    home, tmp_path, monkeypatch
):
    from jiuwen_memory_entry.local.hosts import ReplacementItem

    root = tmp_path / "dsh"
    web = {"config_root": str(root), "profile": "web"}
    desktop = {"config_root": str(root), "profile": "desktop"}
    snapshot = {
        "at": 1,
        "instances": [
            {
                "host": "dsh",
                "instance": web,
                "state": "found",
                "auto_connect_eligible": True,
            },
            {
                "host": "dsh",
                "instance": desktop,
                "state": "found",
                "auto_connect_eligible": True,
            },
        ],
    }
    grant = ScanGrant(
        allowed=True,
        auto_connect=True,
        host_homes={"JIUWEN_DSH_HOME": str(root)},
    )
    save_snapshot(home, snapshot)
    save_scan_grant(home, grant)

    def replacement_check(_home, _host, ref, **_kwargs):
        return install.ReplacementCheck(
            (
                ReplacementItem(
                    "mcp",
                    str(root / "profiles" / ref.profile / "cordis.patch.yml"),
                    "jiuwen-memory",
                    {"url": "http://old.example/mcp"},
                ),
            ),
            token=("2" if ref.profile == "web" else "3") * 64,
        )

    monkeypatch.setattr(install, "replacement_check", replacement_check)
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)

    first = manager.request({}, None)
    assert first["confirmation"]["target"] == probe_target("dsh", web)
    _write_record(home, Installation(
        "dsh-connected",
        "dsh",
        "dsh-connected",
        Scope(org="local", agent="dsh-connected"),
        "default",
        state=STATE_CONNECTED,
        profile="web",
        instance=InstanceRef("dsh", str(root), profile="web"),
    ))

    second = manager.request({}, None)

    assert second["confirmation"]["target"] == probe_target("dsh", desktop)


def test_worker_failure_releases_busy_and_disable_wins(home, monkeypatch):
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)
    workers = []
    monkeypatch.setattr("threading.Thread.start", lambda worker: workers.append(worker))
    assert manager.request({"action": "enable"}, None)["busy"]
    assert manager.request({}, None)["auto_connect"]
    with pytest.raises(ConflictError):
        manager.request({"action": "scan"}, None)
    assert not manager.request({"action": "disable"}, None)["auto_connect"]
    assert not portal_agents.run_action(home, "enable", "")["issues"]
    monkeypatch.setattr("subprocess.run", lambda *args, **kw: SimpleNamespace(stdout=b"{}"))
    (worker,) = workers
    worker.run()
    result = manager.request({}, None)
    assert result["issues"] == ["worker_failed"] and not result["busy"]
    with pytest.raises(ConflictError):
        manager.request({"action": "disconnect", "target": "../other"}, None)
    assert manager.request({}, None)["issues"] == ["worker_failed"]


def test_stale_page_connect_reaches_worker_for_a_not_ready_instance(home, monkeypatch):
    target = "dsh-web-instance"
    status = {
        "availability": "ready",
        "auto_connect": False,
        "clients": [{
            "host": "dsh",
            "variant": "web",
            "status": "not_ready",
            "issue": "client_not_installed",
            "instance_target": target,
        }],
        "issues": [],
    }
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)
    monkeypatch.setattr(manager, "_status", lambda: status)
    seen = []

    def work(*args):
        seen.append(args)

    monkeypatch.setattr(manager, "_work", work)
    monkeypatch.setattr("threading.Thread.start", lambda worker: worker.run())
    token = "a" * 64
    manager.request({
        "action": "connect",
        "target": target,
        "replace": True,
        "replacement_token": token,
    }, None)

    assert seen == [("connect", target, home.worker_env(), True, token)]

    def denied_manager():
        denied = portal_agents.PortalAgentConnections(home, lambda *_: True)
        monkeypatch.setattr(denied, "_status", lambda: status)
        return denied

    for action in ("verify", "disconnect"):
        with pytest.raises(ConflictError):
            denied_manager().request({"action": action, "target": target}, None)
    with pytest.raises(ConflictError):
        denied_manager().request(
            {"action": "connect", "target": "another-instance"}, None
        )


@pytest.mark.parametrize("failure", ["exit", "json", "issue"])
def test_worker_logs_bounded_stderr_without_returning_it(home, monkeypatch, caplog, failure):
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)

    def run(args, *, stdout, stderr, **kwargs):
        stderr.write(b"ValueError: prior error\n" + b"x" * 3000)
        stderr.write(b"\nOSError: [WinError 5] private-path-or-token\n")
        if failure == "exit":
            raise subprocess.CalledProcessError(3, args)
        stdout.write(b"?" if failure == "json" else b'{"issues":["connect_failed:codex"]}')

    monkeypatch.setattr(portal_agents.subprocess, "run", run)
    monkeypatch.setattr("threading.Thread.start", lambda worker: worker.run())
    expected = "connect_failed:codex" if failure == "issue" else "worker_failed"
    assert manager.request({"action": "scan"}, None)["issues"] == [expected]
    assert "OSError [WinError 5]" in caplog.text
    assert "prior error" not in caplog.text and "private-path-or-token" not in caplog.text


def test_unavailable_worker_thread_returns_an_issue_and_releases_busy(home, monkeypatch):
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)

    def exhausted(_thread):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr("threading.Thread.start", exhausted)
    status = manager.request({"action": "scan"}, None)
    assert status["issues"] == ["worker_failed"] and not status["busy"]


def test_worker_deadline_releases_slot_for_a_real_rescan(home, monkeypatch):
    import time

    manager = portal_agents.PortalAgentConnections(home, lambda *_: True)

    def scan():
        state = manager.request({"action": "scan"}, None)
        deadline = time.monotonic() + 20
        while state["busy"] and time.monotonic() < deadline:
            time.sleep(0.02)
            state = manager.request({}, None)
        assert not state["busy"]
        return state

    monkeypatch.setattr(portal_agents, "_WORKER_TIMEOUT", 0.001)
    assert scan()["issues"] == ["worker_timeout"]
    monkeypatch.setattr(portal_agents, "_WORKER_TIMEOUT", 15)
    state = scan()
    assert state["scanned"] and state["issues"] == []


@pytest.mark.parametrize("contents", ["broken", '["other"]', '{"JIUWEN_CODEX_HOME": 42}'])
def test_invalid_operator_directories_do_not_fall_back_to_process_home(home, contents):
    path = home.run_dir / "portal-operator/host-homes.json"
    path.parent.mkdir()
    path.write_text(contents, encoding="utf-8")
    manager = portal_agents.PortalAgentConnections(home, lambda *_: True, operator_homes=True)
    result = manager.request({"action": "enable"}, None)
    assert result["issues"] == ["operator_homes_unavailable"]
    assert not result["busy"] and not result["auto_connect"]


def test_legacy_record_uses_recorded_config_path_and_does_not_claim_other_roots(tmp_path):
    roots = [str(tmp_path / "a"), str(tmp_path / "b")]
    old = Installation(
        "old",
        "codex",
        "old",
        Scope(org="local"),
        "default",
        state="disconnected",
        entries=[{"path": str(tmp_path / "a/config.toml")}],
    )
    snapshot = {
        "instances": [{"host": "codex", "instance": {"config_root": root}} for root in roots]
    }
    cards = [c for c in client_cards(snapshot, [old]) if c["host"] == "codex"]
    assert [c["status"] for c in cards] == ["disconnected", "available"]
    unknown = replace(old, entries=[])
    codex = [c for c in client_cards(snapshot, [unknown]) if c["host"] == "codex"]
    assert [c["status"] for c in codex] == ["available", "available"]


def test_disconnected_legacy_dsh_does_not_block_available_profiles(tmp_path):
    path = tmp_path / "profiles/desktop/cordis.patch.yml"
    old = Installation("old", "dsh", "old", Scope(org="local"), "default",
                       state=STATE_CONNECTED, entries=[{"path": str(path)}])
    (desktop,) = install.covered_instances(old)
    assert desktop == InstanceRef("dsh", os.path.normcase(str(tmp_path)), profile="desktop")
    removed = replace(old, state="disconnected", instance=InstanceRef("dsh", str(tmp_path)),
                      entries=[], disconnected_profiles=("desktop",))
    snapshot = {"instances": [
        {"host": "dsh", "instance": {"profile": p, "config_root": str(tmp_path)}}
        for p in ("desktop", "web")
    ]}
    rows = [c for c in client_cards(snapshot, [removed]) if c["host"] == "dsh"]
    assert [row["status"] for row in rows] == ["available", "available"]
    assert all(row["target"] for row in rows)


def test_portal_disconnect_reports_cleanup_incomplete_separately_from_user_edits(
    home, tmp_path, monkeypatch
):
    from jiuwen_memory_entry.local.hosts import EntryRef

    root = str((tmp_path / "dsh").resolve())
    record = Installation(
        "dsh-1111111111111111",
        "dsh",
        "dsh-1111111111111111",
        Scope(org="local", agent="dsh-1111111111111111"),
        "default",
        state=STATE_CONNECTED,
        instance=InstanceRef("dsh", root, profile="desktop"),
    )
    _write_record(home, record)

    incomplete_entry = EntryRef(
        tmp_path / "dsh" / "jiuwen-memory.json", "plugin", {}, layer="hook",
        cleanup_status="incomplete",
    )
    monkeypatch.setattr(portal_agents, "disconnect", lambda _h, _t: [incomplete_entry])
    result = portal_agents.run_action(home, "disconnect", record.install_id)
    assert result.get("issues") == ["cleanup_incomplete"]

    modified_entry = replace(incomplete_entry, cleanup_status="modified")
    monkeypatch.setattr(portal_agents, "disconnect", lambda _h, _t: [modified_entry])
    result_mod = portal_agents.run_action(home, "disconnect", record.install_id)
    assert result_mod.get("issues") == ["kept_changes"]

    pending = replace(
        record, state=install.STATE_DISCONNECTED, entries=[_entry_record(incomplete_entry)]
    )
    assert all("cleanup_command" not in c for c in client_cards({}, [pending]))
    one = client_cards({}, [pending], local_home=home)
    command = next(c for c in one if c.get("host") == "dsh").get("cleanup_command")
    target = f"'{record.install_id}'" if os.name == "nt" else record.install_id
    assert command.startswith(f"jiuwen-memory disconnect {target} --home ")
    other = replace(pending, install_id="dsh-2222222222222222")
    cards = client_cards({}, [pending, other], local_home=home)
    assert all("cleanup_command" not in c for c in cards)
