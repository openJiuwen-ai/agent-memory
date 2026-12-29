"""Host scan (F17 D16): path-only probes behind a bounded view, plus the scan grant."""

from __future__ import annotations

import builtins
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import time
from collections import Counter
from contextlib import nullcontext
from dataclasses import fields, replace
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace

import pytest

from jiuwen_memory_entry.local.home import MemoryHome
from jiuwen_memory_entry.local.hosts.registry import HOSTS, HostSpec
from jiuwen_memory_entry.local.scan import (
    PathView,
    ScanGrant,
    ScanGrantReauthorizationRequired,
    ScanReport,
    change_scan_grant,
    instance_key,
    load_scan_grant,
    probe_all,
    save_scan_grant,
    scan_grant_incompatible,
    scan_grant_lock,
)
from jiuwen_memory_entry.local.sync.access import SourceAccess
from jiuwen_memory_entry.local.sync.grant import new_grant
from jiuwen_memory_entry.local.sync.readers.workbuddy import WorkBuddyReader
from tests.unit.jiuwen_memory_entry.local.fixtures import probe_programs

pytestmark = pytest.mark.unit

_HOST_HOMES = (
    ("JIUWEN_CODEX_HOME", "codex"),
    ("JIUWEN_DSH_HOME", "dsh"),
    ("JIUWEN_HERMES_HOME", "hermes"),
    ("JIUWEN_WORKBUDDY_HOME", "workbuddy"),
    ("JIUWEN_CODEBUDDY_HOME", "codebuddy"),
)
_ALLOWED = ScanGrant(allowed=True)
_HOLD_LOCK = """
import sys
import time
from pathlib import Path
from jiuwen_memory_entry.local.locks import file_lock
with file_lock(Path(sys.argv[1]), timeout=0):
    print("locked", flush=True)
    time.sleep(1.0)
"""


class _Homes:
    """Fake user directory: every host home lives under ``root``."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.codex = root / "codex"
        self.dsh = root / "dsh"
        self.hermes = root / "hermes"
        self.workbuddy = root / "workbuddy"
        self.codebuddy = root / "codebuddy"

    @property
    def projects(self) -> Path:
        return self.root / "projects"


class _UserPathRegistry:
    HKEY_CURRENT_USER = 1
    HKEY_LOCAL_MACHINE = 2
    KEY_READ = 4
    REG_SZ = 1
    REG_EXPAND_SZ = 2

    def __init__(self, value: str):
        self.value = value

    def open_key(self, parent, name, reserved=0, access=0):
        if parent == self.HKEY_CURRENT_USER and name == "Environment" and access == self.KEY_READ:
            return nullcontext({"Path": (self.value, self.REG_SZ)})
        raise FileNotFoundError(name)

    @staticmethod
    def query_value_ex(key, field):
        value = key[field]
        return value

    def __getattr__(self, name):
        if name == "OpenKey":
            return self.open_key
        if name == "QueryValueEx":
            return self.query_value_ex
        raise AttributeError(name)


@pytest.fixture
def homes(tmp_path, monkeypatch) -> _Homes:
    fake = _Homes(tmp_path)
    for variable, attribute in _HOST_HOMES:
        monkeypatch.setenv(variable, str(getattr(fake, attribute)))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    probe_programs(tmp_path, monkeypatch)
    return fake


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("placeholder\n", encoding="utf-8")
    return path


def _project_memory(project: Path, name: str = "2026-01-01.md") -> Path:
    return _touch(project / ".workbuddy" / "memory" / name)


def _installed(homes: _Homes) -> None:
    _touch(homes.codex / "config.toml")
    (homes.codex / "sessions").mkdir(parents=True)
    (homes.dsh / "profiles" / "desktop").mkdir(parents=True)
    (homes.dsh / "profiles" / "dsh-tui").mkdir(parents=True)
    _touch(homes.hermes / "config.yaml")
    (homes.hermes / "memories").mkdir(parents=True)
    _touch(homes.workbuddy / "USER.md")
    _touch(homes.codebuddy / "mcp.json")


def _no_host_programs(monkeypatch) -> None:
    """Make uninstall and leftover-config probes independent of the test machine."""
    from jiuwen_memory_entry.local.hosts import windows_desktop

    monkeypatch.setattr(shutil, "which", lambda command: None)
    monkeypatch.setattr(windows_desktop, "first_launch_executable", lambda host, directory: None)
    monkeypatch.setattr(windows_desktop, "winreg", None)


def _host(report: ScanReport, host: str) -> list:
    return [result for result in report.results if result.host == host]


def _project_roots(result, projects: Path) -> set[Path]:
    base = projects.resolve()
    return {Path(root).resolve() for root in result.memory_roots if Path(root).is_relative_to(base)}


def _tree(root: Path) -> list[str]:
    base = root.resolve()
    entries: list[str] = []
    for directory, names, files in os.walk(root):
        names.sort()
        entries.append(str(Path(directory).resolve().relative_to(base)) + "/")
        entries.extend(
            str(Path(directory, name).resolve().relative_to(base)) for name in sorted(files)
        )
    return entries


def test_probe_opens_no_files(homes, monkeypatch):
    _installed(homes)

    def refuse(*_args, **_kwargs):
        raise AssertionError("scan opened a file")

    monkeypatch.setattr(builtins, "open", refuse)
    monkeypatch.setattr(Path, "open", refuse)
    monkeypatch.setattr(Path, "read_text", refuse)
    monkeypatch.setattr(Path, "read_bytes", refuse)
    report = probe_all(_ALLOWED)
    found = {result.host for result in report.results if result.state == "found"}
    assert found == {"codex", "dsh", "hermes", "workbuddy"}, (
        f"hosts not recognized: {sorted(found)}"
    )
    assert report.skipped == [], f"clean directories were skipped: {report.skipped}"
    assert report.truncated == [], f"scan was truncated with no limit hit: {report.truncated}"


def test_probe_creates_no_files(homes):
    _installed(homes)
    (homes.projects / "svc" / ".workbuddy" / "memory").mkdir(parents=True)
    before = _tree(homes.root)
    probe_all(ScanGrant(allowed=True, extra_dirs=(str(homes.projects),)))
    assert _tree(homes.root) == before, "scan changed files under the fake user directory"


def test_registry_wires_probes_for_four_hosts():
    probed = {name for name, spec in HOSTS.items() if spec.probe is not None}
    assert probed == {"codex", "dsh", "hermes", "workbuddy"}, (
        f"unexpected probe wiring: {sorted(probed)}"
    )
    native = HOSTS.get("jiuwenswarm")
    assert native is not None, "JiuwenSwarm must stay registered"
    assert native.probe is None, "JiuwenSwarm is native and must not be probed"
    assert "takeover_key" not in {field.name for field in fields(HostSpec)}, (
        "takeover_key was dropped; takeover is declared by a callable field instead"
    )


def test_hermes_profiles_are_separate_instances(homes):
    _touch(homes.hermes / "config.yaml")
    profiles = homes.hermes / "profiles"
    (profiles / "work" / "memories").mkdir(parents=True)
    _touch(profiles / "life" / "config.yaml")
    (profiles / "empty").mkdir(parents=True)
    results = _host(probe_all(_ALLOWED), "hermes")
    by_profile = {result.instance["profile"]: result for result in results}
    assert set(by_profile) == {"default", "work", "life"}, (
        f"unexpected profiles: {sorted(by_profile)}"
    )
    assert {result.state for result in results} == {"found"}, (
        "profile directories with markers must be found"
    )
    assert all(
        result.instance["config_root"] == str(homes.hermes.resolve()) for result in results
    ), "config_root must be the resolved Hermes home"
    work, life, default = (by_profile[name] for name in ("work", "life", "default"))
    assert work.memory_roots == (str((profiles / "work" / "memories").resolve()),), (
        "a profile's only source root is its own memories directory"
    )
    assert work.evidence == (str((profiles / "work" / "memories").resolve()),)
    assert life.evidence == (str((profiles / "life" / "config.yaml").resolve()),)
    assert life.memory_roots == (), "an instance without memories/ offers nothing for sync"
    assert default.memory_roots == (), "the Hermes home itself is never a source root"
    assert len({instance_key(result.host, result.instance) for result in results}) == 3, (
        "profiles must map to distinct instance keys"
    )


def test_hermes_memory_roots_do_not_overlap(homes):
    profiles = homes.hermes / "profiles"
    _touch(homes.hermes / "memories" / "MEMORY.md")
    _touch(profiles / "work" / "memories" / "USER.md")
    _touch(profiles / "life" / "memories" / "MEMORY.md")
    _touch(homes.hermes / "state.db")
    _touch(profiles / "work" / "state.db")
    _touch(profiles / "sessions-only" / "state.db")
    _touch(profiles / "default" / "state.db")
    results = _host(probe_all(_ALLOWED), "hermes")
    assert {result.state for result in results} == {"found"}, (
        "every instance holds a memories directory with a marker"
    )
    roots = {result.instance["profile"]: result.memory_roots for result in results}
    assert len(results) == len(roots), "default must point only to the root instance"
    assert roots == {
        "default": (
            str((homes.hermes / "memories").resolve()), str((homes.hermes / "state.db").resolve()),
        ),
        "work": (
            str((profiles / "work" / "memories").resolve()),
            str((profiles / "work" / "state.db").resolve()),
        ),
        "life": (str((profiles / "life" / "memories").resolve()),),
        "sessions-only": (str((profiles / "sessions-only" / "state.db").resolve()),),
    }, f"each instance must offer only its own memory sources: {roots}"
    types = {result.instance["profile"]: set(result.importable) for result in results}
    assert types["default"] == types["work"] == {"fact", "profile", "session_turn"}
    assert types["life"] == {"fact", "profile"}
    assert types["sessions-only"] == {"session_turn"}
    offered = [Path(root) for pair in roots.values() for root in pair]
    for one, two in combinations(offered, 2):
        assert not one.is_relative_to(two) and not two.is_relative_to(one), (
            f"source roots overlap, the same file would be imported twice: {one} and {two}"
        )


def test_dsh_profiles_are_separate_instances(homes):
    (homes.dsh / "profiles" / "desktop").mkdir(parents=True)
    (homes.dsh / "profiles" / "dsh-tui").mkdir(parents=True)
    (homes.dsh / "profiles" / "web").mkdir(parents=True)
    results = _host(probe_all(_ALLOWED), "dsh")
    assert [result.instance["profile"] for result in results] == ["desktop", "web"]
    assert {result.state for result in results} == {"found"}, "profile directories must be found"
    assert all(
        result.instance["config_root"] == str(homes.dsh.resolve()) for result in results
    ), "config_root must be the resolved DSH home"
    assert results[0].evidence == (str((homes.dsh / "profiles" / "desktop").resolve()),)
    assert len({instance_key(result.host, result.instance) for result in results}) == 2, (
        "profiles must map to distinct instance keys"
    )


def test_dsh_sessions_belong_to_one_instance(homes):
    (homes.dsh / "profiles" / "web").mkdir(parents=True)
    (homes.dsh / "profiles" / "desktop").mkdir(parents=True)
    results = _host(probe_all(_ALLOWED), "dsh")
    assert [result.instance["profile"] for result in results] == ["desktop", "web"], (
        "the owning profile follows PROFILES order, not the order directories appear in"
    )
    assert {result.state for result in results} == {"found"}, (
        "sharing sessions changes no state"
    )
    owner, later = results
    assert owner.memory_roots == (str(homes.dsh.resolve()),), (
        "the first profile found carries the shared sessions directory"
    )
    assert owner.importable == ("session_turn",), "the owning profile imports the sessions"
    assert owner.reason == "", "the owning profile needs no explanation"
    assert later.memory_roots == (), "sessions must not be offered through a second instance"
    assert later.importable == (), "a second instance would import the same sessions twice"
    assert later.reason == "sessions are shared with profile desktop"


def test_dsh_web_owns_shared_sessions_when_desktop_is_residual(homes, monkeypatch):
    from jiuwen_memory_entry.local.hosts import windows_desktop
    from jiuwen_memory_entry.local.install import InstanceRef
    from jiuwen_memory_entry.local.portal_catalog import import_sources, import_target

    _no_host_programs(monkeypatch)
    monkeypatch.setattr(windows_desktop, "winreg", object())
    dsh_cli = homes.root / "programs" / "dsh.exe"
    monkeypatch.setattr(
        shutil, "which", lambda command: str(dsh_cli) if command == "dsh" else None,
    )
    desktop_dir = homes.dsh / "profiles" / "desktop"
    web_dir = homes.dsh / "profiles" / "web"
    desktop_dir.mkdir(parents=True)
    web_dir.mkdir(parents=True)

    report = probe_all(_ALLOWED)
    desktop, web = _host(report, "dsh")
    assert desktop.state == "suspected"
    assert desktop.memory_roots == desktop.importable == ()
    assert web.state == "found"
    assert web.memory_roots == (str(homes.dsh.resolve()),)
    assert web.importable == ("session_turn",)
    source_key = import_target(
        InstanceRef("dsh", str(homes.dsh.resolve()), profile="web")
    )
    source = import_sources(source_key, report)
    assert source is not None
    assert len(source.roots) == 1
    expected_root = os.path.normcase(str(homes.dsh.resolve()))
    assert os.path.normcase(source.roots[0]) == expected_root
    assert source.types == ("session_turn",)


def test_scan_rereads_saved_windows_path_and_keeps_instance_identity(homes, monkeypatch):
    from jiuwen_memory_entry.local.hosts import windows_desktop

    (homes.codex / "config.toml").parent.mkdir(parents=True)
    (homes.codex / "config.toml").touch()
    (homes.hermes / "config.yaml").parent.mkdir(parents=True)
    (homes.hermes / "config.yaml").touch()
    (homes.dsh / "profiles" / "web").mkdir(parents=True)
    registry = _UserPathRegistry("")
    monkeypatch.setattr(windows_desktop, "winreg", registry)
    monkeypatch.setattr(windows_desktop, "first_launch_executable", lambda *_: None)
    monkeypatch.setattr(shutil, "which", lambda *_: None)

    def states():
        report = probe_all(_ALLOWED)
        return {
            (result.host, result.instance.get("profile", "")): result
            for result in report.results
            if result.host in {"codex", "dsh", "hermes"}
        }

    before = states()
    assert {result.state for result in before.values()} == {"suspected"}
    keys = {name: instance_key(result.host, result.instance) for name, result in before.items()}

    launchers = homes.root / "user-bin"
    launchers.mkdir()
    for name in ("codex.exe", "hermes.exe", "dsh.cmd"):
        (launchers / name).touch()
    registry.value = str(launchers)
    after_install = states()
    assert {result.state for result in after_install.values()} == {"found"}
    assert {
        name: instance_key(result.host, result.instance)
        for name, result in after_install.items()
    } == keys

    moved = homes.root / "moved-bin"
    moved.mkdir()
    (moved / "codex.exe").touch()
    for launcher in launchers.iterdir():
        launcher.unlink()
    registry.value = str(moved)
    after_upgrade = states()
    assert after_upgrade[("codex", "")].state == "found"
    assert after_upgrade[("dsh", "web")].state == "suspected"
    assert after_upgrade[("hermes", "default")].state == "suspected"


def test_dsh_web_created_after_first_scan_keeps_its_readiness_state(homes):
    homes.dsh.mkdir()

    before = _host(probe_all(_ALLOWED), "dsh")
    assert len(before) == 1
    assert before[0].instance["profile"] == "web"
    assert before[0].state == "suspected"
    assert before[0].blocker == "client_not_initialized"

    (homes.dsh / "profiles" / "web").mkdir(parents=True)
    after = _host(probe_all(_ALLOWED), "dsh")
    assert after[0].state == "found"
    assert instance_key(after[0].host, after[0].instance) == instance_key(
        before[0].host, before[0].instance
    )


def test_dsh_shared_sessions_note_keeps_missing_cli_reason(homes, monkeypatch):
    from jiuwen_memory_entry.local.hosts import windows_desktop

    _no_host_programs(monkeypatch)
    monkeypatch.setattr(windows_desktop, "winreg", object())
    (homes.dsh / "profiles" / "desktop").mkdir(parents=True)
    (homes.dsh / "profiles" / "web").mkdir(parents=True)
    owner, later = _host(probe_all(_ALLOWED), "dsh")
    assert {result.state for result in (owner, later)} == {"suspected"}, (
        "profile config without its desktop program or CLI is not installation evidence"
    )
    assert owner.reason == (
        "DSH desktop executable not found; profile may be left after uninstall; "
        "dsh command not found; hook installation is unavailable"
    )
    assert later.reason == (
        "dsh command not found; hook installation is unavailable; "
        "sessions are shared with profile desktop"
    ), "the sharing note must not hide the hook limitation"


def test_workbuddy_directories_are_independent_instances(homes):
    _touch(homes.workbuddy / "USER.md")
    _touch(homes.codebuddy / ".mcp.json")
    community, enterprise = _host(probe_all(_ALLOWED), "workbuddy")
    assert {community.state, enterprise.state} == {"found"}
    assert {
        community.instance["edition"]: community.instance["config_root"],
        enterprise.instance["edition"]: enterprise.instance["config_root"],
    } == {
        "community": str(homes.workbuddy.resolve()),
        "enterprise": str(homes.codebuddy.resolve()),
    }
    assert community.instance["scope"] == enterprise.instance["scope"] == "user"
    assert community.evidence == (str((homes.workbuddy / "USER.md").resolve()),)
    assert enterprise.evidence == (str((homes.codebuddy / ".mcp.json").resolve()),)


def test_directory_without_markers_is_suspected(homes, monkeypatch):
    _no_host_programs(monkeypatch)
    for _variable, attribute in _HOST_HOMES:
        getattr(homes, attribute).mkdir()
    report = probe_all(_ALLOWED)
    assert Counter(result.host for result in report.results) == {
        "codex": 1,
        "dsh": 1,
        "hermes": 1,
        "workbuddy": 2,
    }, f"one suspected result per existing home expected: {report.results}"
    assert {result.state for result in report.results} == {"suspected"}, (
        "a bare directory is not evidence enough to connect"
    )
    (codex,) = _host(report, "codex")
    assert codex.reason == "Codex configuration exists; installation has not been verified"
    (hermes,) = _host(report, "hermes")
    assert hermes.reason == "Hermes configuration exists; installation has not been verified"
    (dsh,) = _host(report, "dsh")
    assert dsh.reason == (
        "DSH configuration directory exists; installation has not been verified"
    )
    assert all(not result.reason for result in _host(report, "workbuddy"))
    assert codex.evidence == (), "a bare Codex directory is not installation evidence"
    assert dsh.instance["profile"] == "default"


@pytest.mark.parametrize("name", ["Codex.exe", "ChatGPT.exe"])
def test_codex_windows_desktop_without_cli_is_rechecked(homes, monkeypatch, name):
    from jiuwen_memory_entry.local.hosts import codex, windows_desktop

    _no_host_programs(monkeypatch)
    package = homes.root / "WindowsApps" / "OpenAI.Codex"
    executable = _touch(package / "app" / name)
    monkeypatch.setattr(codex, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(windows_desktop, "codex_package_roots", lambda: (package,))
    (result,) = _host(probe_all(_ALLOWED), "codex")
    assert result.state == "found" and result.evidence == (str(executable.resolve()),)
    assert not homes.codex.exists()

    _touch(homes.codex / "config.toml")
    executable.unlink()
    (result,) = _host(probe_all(_ALLOWED), "codex")
    assert result.state == "suspected" and result.blocker == "installation_unverified"


def test_codex_cli_takes_precedence_over_desktop(homes, monkeypatch):
    from jiuwen_memory_entry.local.hosts import codex

    homes.codex.mkdir()
    monkeypatch.setattr(codex, "desktop_executable", lambda: pytest.fail("unnecessary probe"))
    (result,) = _host(probe_all(_ALLOWED), "codex")
    assert result.state == "found"


def test_codex_macos_requires_matching_bundle_and_executable(homes, monkeypatch):
    from jiuwen_memory_entry.local.hosts import macos_apps

    _no_host_programs(monkeypatch)
    applications = homes.root / "Applications"
    contents = applications / "Codex.app" / "Contents"
    executable = _touch(contents / "MacOS" / "Codex")
    executable.chmod(0o755)
    monkeypatch.setattr(macos_apps, "application_roots", lambda: (applications,))
    manifest = contents / "Info.plist"
    manifest.write_bytes(b"<?xml version='1.0'?><plist>")
    assert not _host(probe_all(_ALLOWED), "codex")
    info = {"CFBundleIdentifier": "com.other.app", "CFBundleExecutable": "Codex"}
    manifest.write_bytes(plistlib.dumps(info))
    assert not _host(probe_all(_ALLOWED), "codex")
    info["CFBundleIdentifier"] = "com.openai.codex"
    manifest.write_bytes(plistlib.dumps(info))
    (result,) = _host(probe_all(_ALLOWED), "codex")
    assert result.state == "suspected"
    assert result.blocker == "client_not_initialized"
    assert result.auto_connect_eligible is False

    _touch(homes.codex / "config.toml")
    (result,) = _host(probe_all(_ALLOWED), "codex")
    assert result.state == "found"
    assert result.auto_connect_eligible is False
    assert str((applications / "Codex.app").resolve()) in result.evidence

    executable.unlink()
    (result,) = _host(probe_all(_ALLOWED), "codex")
    assert result.state == "suspected"
    assert result.blocker == "installation_unverified"


def test_dsh_desktop_without_installation_is_suspected(homes, monkeypatch):
    from jiuwen_memory_entry.local.hosts import windows_desktop

    _no_host_programs(monkeypatch)
    monkeypatch.setattr(windows_desktop, "winreg", object())
    (homes.dsh / "profiles" / "desktop").mkdir(parents=True)
    (result,) = _host(probe_all(_ALLOWED), "dsh")
    assert result.state == "suspected"
    assert result.reason == (
        "DSH desktop executable not found; profile may be left after uninstall; "
        "dsh command not found; hook installation is unavailable"
    )
    assert result.instance["profile"] == "desktop"


@pytest.mark.parametrize("windows", [True, False])
@pytest.mark.parametrize("cli_available", [True, False])
@pytest.mark.parametrize("desktop_available", [True, False])
def test_dsh_platform_evidence_controls_candidates_and_connected_cards(
    homes, monkeypatch, windows, cli_available, desktop_available
):
    from jiuwen_memory.api import Scope
    from jiuwen_memory_entry.local.hosts import windows_desktop
    from jiuwen_memory_entry.local.install import STATE_CONNECTED, Installation, InstanceRef
    from jiuwen_memory_entry.local.mcp_check import VERIFIED
    from jiuwen_memory_entry.local.portal_catalog import client_cards, scan_snapshot
    from jiuwen_memory_entry.local.scan import candidates

    _no_host_programs(monkeypatch)
    monkeypatch.setattr(windows_desktop, "winreg", object() if windows else None)
    launcher = homes.root / "programs" / "dsh.exe"
    monkeypatch.setattr(
        shutil, "which", lambda name: str(launcher) if name == "dsh" and cli_available else None,
    )
    monkeypatch.setattr(
        windows_desktop, "first_launch_executable",
        lambda host, directory: launcher if host == "dsh" and desktop_available else None,
    )
    for profile in ("desktop", "web"):
        (homes.dsh / "profiles" / profile).mkdir(parents=True)
    report = probe_all(_ALLOWED)
    desktop, web = _host(report, "dsh")
    found = not windows or desktop_available
    web_found = cli_available or (windows and desktop_available)

    assert desktop.state == ("found" if found else "suspected")
    assert ("DSH desktop executable not found" in desktop.reason) == (not found)
    assert web.state == ("found" if web_found else "suspected")
    selected = candidates(MemoryHome(homes.root / "memory"), report, _ALLOWED)
    expected_profiles = set()
    if found:
        expected_profiles.add("desktop")
    if web_found:
        expected_profiles.add("web")
    assert {result.instance["profile"] for result in selected} == expected_profiles

    install = Installation(
        "dsh-test", "dsh", "dsh-test", Scope(org="local", agent="dsh-test"), "default",
        state=STATE_CONNECTED, mcp_check=VERIFIED,
        instance=InstanceRef("dsh", str(homes.dsh.resolve()), profile="desktop"),
    )
    cards = client_cards(scan_snapshot(report), [install], scan_current=True)
    card = next(card for card in cards if card["host"] == "dsh" and card["variant"] == "desktop")
    assert card["status"] == ("connected" if found else "unverified")


def test_dsh_first_launch_is_connectable_without_creating_the_profile(homes, monkeypatch):
    from jiuwen_memory_entry.local.hosts import windows_desktop

    executable = homes.root / "Program Files" / "DSH" / "DSH.exe"
    monkeypatch.setattr(
        windows_desktop,
        "first_launch_executable",
        lambda host, directory: executable,
    )

    (result,) = _host(probe_all(_ALLOWED), "dsh")

    assert result.state == "found"
    assert result.instance["profile"] == "desktop"
    assert result.evidence == (str(executable),)
    assert not (homes.dsh / "profiles" / "desktop").exists()


def test_symlink_escaping_root_is_not_followed(homes, link_directory):
    _touch(homes.workbuddy / "USER.md")
    homes.projects.mkdir()
    outside = homes.root / "outside"
    (outside / ".workbuddy" / "memory").mkdir(parents=True)
    link_directory(outside, homes.projects / "escape")
    report = probe_all(ScanGrant(allowed=True, extra_dirs=(str(homes.projects),)))
    roots = [Path(root) for result in report.results for root in result.memory_roots]
    assert not any(root.is_relative_to(outside.resolve()) for root in roots), (
        f"symlink target outside the scanned root was followed: {roots}"
    )
    assert any("outside scan roots" in note for note in report.skipped), (
        f"refused symlink was not reported: {report.skipped}"
    )
    assert report.skipped == [f"{homes.projects.resolve() / 'escape'}: outside scan roots"], (
        "the escaping symlink itself must be the refused path"
    )


@pytest.mark.parametrize("eligible", [True, False])
def test_snapshot_preserves_background_eligibility_without_exposing_it(
    tmp_path, eligible,
):
    from jiuwen_memory_entry.local.portal_catalog import client_cards, scan_snapshot
    from jiuwen_memory_entry.local.scan import ProbeResult

    report = ScanReport([
        ProbeResult(
            host="codex",
            instance={"config_root": str(tmp_path)},
            evidence=(),
            memory_roots=(),
            importable=(),
            state="found",
            auto_connect_eligible=eligible,
        ),
    ], [], [])

    snapshot = scan_snapshot(report)
    entry = snapshot["instances"][0]

    assert entry["auto_connect_eligible"] is eligible
    card = next(card for card in client_cards(snapshot, []) if card["host"] == "codex")
    assert "auto_connect_eligible" not in card


def test_walk_skips_excluded_dirs_and_reports_depth(homes):
    _touch(homes.workbuddy / "USER.md")
    for relative in ("node_modules/x", "a/b", "ok"):
        (homes.projects / relative / ".workbuddy" / "memory").mkdir(parents=True)
    _project_memory(homes.projects / "ok")

    shallow = probe_all(ScanGrant(allowed=True, extra_dirs=(str(homes.projects),), depth=1))
    (community,) = _host(shallow, "workbuddy")
    assert _project_roots(community, homes.projects) == {
        (homes.projects / "ok" / ".workbuddy" / "memory").resolve()
    }, (
        "excluded and too-deep project memories must not be reported"
    )
    assert shallow.truncated == [f"{homes.projects.resolve()}: depth limit reached"], (
        f"depth limit must be reported once per root: {shallow.truncated}"
    )

    deep = probe_all(ScanGrant(allowed=True, extra_dirs=(str(homes.projects),), depth=4))
    (community,) = _host(deep, "workbuddy")
    assert _project_roots(community, homes.projects) == {
        (homes.projects / "ok" / ".workbuddy" / "memory").resolve(),
        (homes.projects / "a" / "b" / ".workbuddy" / "memory").resolve(),
    }, "project memories within the depth limit must be found"
    assert deep.truncated == [], f"everything was scanned at depth 4: {deep.truncated}"

    edge = probe_all(ScanGrant(allowed=True, extra_dirs=(str(homes.projects),), depth=3))
    assert edge.truncated == [f"{homes.projects.resolve()}: depth limit reached"], (
        "directories below the depth limit must be reported as unscanned"
    )


def test_workbuddy_project_memory_joins_user_instance(homes):
    _touch(homes.workbuddy / "USER.md")
    project = homes.projects / "svc"
    _project_memory(project)
    before = _tree(homes.projects)
    report = probe_all(ScanGrant(allowed=True, extra_dirs=(str(homes.projects),)))
    assert _tree(homes.projects) == before, "scan wrote files into the project directory"
    results = _host(report, "workbuddy")
    assert len(results) == 1, "project memory must not create an instance"
    assert results[0].memory_roots == (
        str(homes.workbuddy.resolve()),
        str((project / ".workbuddy" / "memory").resolve()),
    ), "project memory must join the user-level instance as a candidate source root"


def test_workbuddy_project_memory_joins_only_its_edition(homes):
    _touch(homes.workbuddy / "USER.md")
    _touch(homes.codebuddy / ".mcp.json")
    project = homes.projects / "svc"
    _project_memory(project)
    grant = ScanGrant(allowed=True, extra_dirs=(str(homes.projects),))
    community, enterprise = _host(probe_all(grant), "workbuddy")
    project_root = str((project / ".workbuddy" / "memory").resolve())
    assert community.memory_roots == (
        str(homes.workbuddy.resolve()),
        project_root,
    )
    assert enterprise.memory_roots == (str(homes.codebuddy.resolve()),)


def test_workbuddy_project_memory_does_not_create_an_enterprise_instance(homes):
    homes.workbuddy.mkdir()
    _touch(homes.codebuddy / "mcp.json")
    project = homes.projects / "svc"
    _project_memory(project)
    grant = ScanGrant(allowed=True, extra_dirs=(str(homes.projects),))

    community, enterprise = _host(probe_all(grant), "workbuddy")
    assert community.state == "suspected"
    assert enterprise.state == "found"
    assert community.memory_roots == (
        str(homes.workbuddy.resolve()),
        str((project / ".workbuddy" / "memory").resolve()),
    )
    assert enterprise.memory_roots == (str(homes.codebuddy.resolve()),)


def test_codex_auth_json_is_valid_installation_evidence(homes):
    _touch(homes.codex / "auth.json")

    (result,) = _host(probe_all(_ALLOWED), "codex")

    assert result.state == "found"


@pytest.mark.parametrize("relative", ["MEMORY.md", "user-demo-personal/MEMORY.md"])
def test_workbuddy_memory_alone_is_valid_evidence(homes, relative):
    _touch(homes.workbuddy / relative)
    (result,) = _host(probe_all(_ALLOWED), "workbuddy")
    assert result.state == "found"
    assert result.memory_roots == (str(homes.workbuddy.resolve()),)
    assert "fact" in result.importable


def test_workbuddy_new_install_files_are_valid_evidence(homes):
    home = homes.workbuddy
    home.mkdir()
    _touch(home / "workbuddy.db")
    _touch(home / "settings.json")
    _touch(home / "models.json")

    (result,) = _host(probe_all(_ALLOWED), "workbuddy")

    assert result.state == "found"


def test_workbuddy_first_launch_is_connectable_without_creating_files(homes, monkeypatch):
    from jiuwen_memory_entry.local.hosts import windows_desktop

    monkeypatch.setattr(windows_desktop, "winreg", object())
    executable = homes.root / "Program Files" / "WorkBuddy" / "WorkBuddy.exe"
    monkeypatch.setattr(
        windows_desktop,
        "first_launch_executable",
        lambda host, home: executable if host == "workbuddy" else None,
    )

    (result,) = _host(probe_all(_ALLOWED), "workbuddy")

    assert result.state == "found"
    assert result.instance["edition"] == "community"
    assert result.instance["config_root"] == str(homes.workbuddy.resolve())
    assert result.evidence == (str(executable),)
    assert not homes.workbuddy.exists(), "scan must not create the first-launch directory"


def test_host_specific_environment_variables_resolve_the_same_config_root(
    homes, monkeypatch
):
    from jiuwen_memory_entry.local.hosts.codex import codex_home
    from jiuwen_memory_entry.local.hosts.dsh import dsh_home
    from jiuwen_memory_entry.local.hosts.hermes import hermes_home
    from jiuwen_memory_entry.local.hosts.workbuddy import workbuddy_home
    from jiuwen_memory_entry.local.scan import capture_host_homes

    for override, native, resolve in (
        ("JIUWEN_CODEX_HOME", "CODEX_HOME", codex_home),
        ("JIUWEN_HERMES_HOME", "HERMES_HOME", hermes_home),
        ("JIUWEN_DSH_HOME", "DSH_HOME", dsh_home),
        ("JIUWEN_WORKBUDDY_HOME", "WORKBUDDY_CONFIG_DIR", lambda: workbuddy_home("community")),
    ):
        directory = homes.root / native
        monkeypatch.setenv(native, str(directory))
        assert resolve() != directory
        monkeypatch.delenv(override)
        assert resolve() == directory
        assert capture_host_homes()[override] == str(directory.resolve())
    assert workbuddy_home("enterprise") == homes.codebuddy


def test_hermes_home_uses_windows_local_appdata(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import hermes as hermes_module

    local = tmp_path / "Local"
    monkeypatch.delenv("JIUWEN_HERMES_HOME", raising=False)
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr(hermes_module.sys, "platform", "win32")

    assert hermes_module.hermes_home() == local / "hermes"


@pytest.mark.parametrize("custom", [False, True])
def test_workbuddy_legacy_single_file_is_not_supported(homes, monkeypatch, custom):
    monkeypatch.delenv("JIUWEN_CODEBUDDY_HOME")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: homes.root))
    config = homes.root / ("my-client.json" if custom else ".codebuddy.json")
    if custom:
        monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(config))
    original = '{"mcpServers": {"other": {"command": "other"}}}'
    config.write_text(original, encoding="utf-8")

    assert not _host(probe_all(_ALLOWED), "workbuddy")
    assert config.read_text(encoding="utf-8") == original


def test_workbuddy_project_root_excludes_project_user_md(homes):
    _touch(homes.workbuddy / "USER.md")
    project = homes.projects / "svc"
    (project / ".workbuddy" / "memory").mkdir(parents=True)
    (project / "USER.md").write_text("project root profile text", encoding="utf-8")
    memory = project / ".workbuddy" / "memory" / "x.md"
    memory.write_text("project log fact", encoding="utf-8")

    report = probe_all(ScanGrant(allowed=True, extra_dirs=(str(homes.projects),)))
    (community,) = _host(report, "workbuddy")
    expected_root = (project / ".workbuddy" / "memory").resolve()
    assert community.memory_roots == (str(homes.workbuddy.resolve()), str(expected_root)), (
        "a project instance's source root is its .workbuddy/memory directory"
    )

    types = {"profile", "daily_log"}
    access = SourceAccess(new_grant([str(expected_root)], types=types, target_space="init"))
    result = WorkBuddyReader().scan(
        access, types=frozenset(types), since=None, limit=None
    )
    texts = [item.text for item in result.items]
    assert texts == ["project log fact"], (
        f"only the project memory directory may be read: {texts}"
    )


def test_project_without_memory_directory_is_not_a_root(homes):
    _touch(homes.workbuddy / "USER.md")
    _touch(homes.projects / "bare" / ".workbuddy" / "settings.json")
    _project_memory(homes.projects / "svc")
    report = probe_all(ScanGrant(allowed=True, extra_dirs=(str(homes.projects),)))
    (community,) = _host(report, "workbuddy")
    assert _project_roots(community, homes.projects) == {
        (homes.projects / "svc" / ".workbuddy" / "memory").resolve()
    }, "only projects holding .workbuddy/memory are candidate source roots"


def test_project_memory_without_user_instance_is_only_listed(homes):
    project = homes.projects / "svc"
    _project_memory(project)
    before = _tree(homes.projects)
    report = probe_all(ScanGrant(allowed=True, extra_dirs=(str(homes.projects),)))
    assert _tree(homes.projects) == before, "scan wrote files into the project directory"
    (result,) = _host(report, "workbuddy")
    assert result.state == "suspected", f"expected suspected, got {result.state}"
    assert result.reason == "project memory found but no user-level WorkBuddy"
    assert result.memory_roots == (str((project / ".workbuddy" / "memory").resolve()),)


def test_importable_types_follow_capabilities(homes):
    _installed(homes)
    _touch(homes.hermes / "state.db")
    report = probe_all(_ALLOWED)
    importable: dict[str, set[str]] = {}
    for result in report.results:
        importable.setdefault(result.host, set(result.importable))
    assert importable.get("dsh") == {"session_turn"}, "DSH has no built-in long-term memory"
    assert importable.get("hermes") == {"fact", "profile", "session_turn"}
    assert importable.get("codex") == {"fact", "session_turn"}
    assert importable.get("workbuddy") == {"fact", "profile", "daily_log"}


def test_scan_skips_unreadable_home_and_reports_other_clients(homes, monkeypatch):
    _touch(homes.codex / "config.toml")
    homes.codebuddy.mkdir()
    real_is_dir = Path.is_dir

    def is_dir(self):
        if self == homes.codebuddy:
            raise PermissionError(13, "Permission denied", str(self))
        return real_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", is_dir)
    report = probe_all(_ALLOWED)
    assert [r.host for r in report.results] == ["codex"]
    assert report.read_failed


def test_missing_host_homes_are_not_reported(homes):
    _touch(homes.hermes / "config.yaml")
    report = probe_all(_ALLOWED)
    assert {result.host for result in report.results} == {"hermes"}, (
        "hosts that are not installed must not appear in the report"
    )
    assert report.skipped == [], f"absent host homes are not access failures: {report.skipped}"
    assert not report.read_failed


def test_probe_without_grant_returns_nothing(homes):
    _installed(homes)
    before = _tree(homes.root)
    assert probe_all(ScanGrant()) == ScanReport([], [], []), "scanning requires the scan grant"
    assert _tree(homes.root) == before


def test_instance_key_follows_fixed_field_order():
    key = instance_key(
        "hermes", {"profile": "work", "config_root": "/homes/hermes", "ignored": "x"}
    )
    assert key == "hermes|/homes/hermes|work|||", f"unexpected instance key: {key}"


def test_launcher_override_is_bound_to_one_exact_instance(homes, monkeypatch):
    _touch(homes.codex / "config.toml")
    _no_host_programs(monkeypatch)
    launcher = homes.root / "bin" / "codex"
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o755)
    key = instance_key("codex", {"config_root": str(homes.codex.resolve())})

    report = probe_all(replace(_ALLOWED, launcher_overrides={key: str(launcher)}))
    (result,) = _host(report, "codex")

    assert result.state == "found"
    assert result.auto_connect_eligible is False
    assert str(launcher.resolve()) in result.evidence


def test_launcher_override_with_wrong_program_name_is_ignored(homes, monkeypatch):
    _touch(homes.codex / "config.toml")
    _no_host_programs(monkeypatch)
    launcher = homes.root / "not-codex"
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o755)
    key = instance_key("codex", {"config_root": str(homes.codex.resolve())})

    (result,) = _host(
        probe_all(replace(_ALLOWED, launcher_overrides={key: str(launcher)})),
        "codex",
    )

    assert result.state == "suspected"
    assert result.blocker == "installation_unverified"


def test_launcher_override_must_be_executable(homes, monkeypatch):
    _touch(homes.codex / "config.toml")
    _no_host_programs(monkeypatch)
    launcher = homes.root / "bin" / "codex"
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr(
        "jiuwen_memory_entry.local.hosts.discovery.os.access",
        lambda _path, mode: False if mode == os.X_OK else True,
    )
    key = instance_key("codex", {"config_root": str(homes.codex.resolve())})

    (result,) = _host(
        probe_all(replace(_ALLOWED, launcher_overrides={key: str(launcher)})),
        "codex",
    )

    assert result.state == "suspected"
    assert result.blocker == "installation_unverified"


def test_hermes_launcher_override_does_not_leak_to_other_profiles(homes, monkeypatch):
    _touch(homes.hermes / "config.yaml")
    (homes.hermes / "profiles" / "work" / "memories").mkdir(parents=True)
    _touch(homes.hermes / "profiles" / "life" / "config.yaml")
    _no_host_programs(monkeypatch)
    launcher = homes.root / "bin" / "hermes"
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o755)
    work_key = instance_key(
        "hermes", {"config_root": str(homes.hermes.resolve()), "profile": "work"}
    )

    results = _host(
        probe_all(replace(_ALLOWED, launcher_overrides={work_key: str(launcher)})),
        "hermes",
    )
    by_profile = {result.instance["profile"]: result for result in results}

    assert by_profile["work"].state == "found"
    assert by_profile["work"].auto_connect_eligible is False
    assert by_profile["life"].state == "suspected"
    assert by_profile["life"].blocker == "installation_unverified"


def test_path_view_refuses_paths_outside_roots(tmp_path):
    root = tmp_path / "root"
    (root / "inside").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    view = PathView([root], depth=2, max_entries=100)
    assert view.is_dir(root / "inside")
    assert not view.is_dir(outside), "a path outside the roots must not be visible"
    assert not view.is_file(outside / "x")
    assert view.list_dir(outside) == []
    assert view.walk_for(outside, ".workbuddy") == []
    assert not view.read_failed
    assert view.skipped == [
        f"{outside}: outside scan roots",
        f"{outside / 'x'}: outside scan roots",
    ], "each refused path is reported once"


def test_path_view_records_resolve_failure_even_for_root_check(tmp_path, monkeypatch):
    view = PathView([tmp_path], depth=0, max_entries=1)
    path = tmp_path / "broken"
    original = Path.resolve

    def resolve(self, *args, **kwargs):
        if self == path:
            raise RuntimeError("symlink loop")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert not view.within_roots(path)
    assert view.read_failed and not view.skipped


def test_walk_finds_marker_in_root_itself(tmp_path):
    root = tmp_path / "project"
    (root / ".workbuddy" / "memory").mkdir(parents=True)
    view = PathView([root], depth=0, max_entries=100)
    assert view.walk_for(root, ".workbuddy") == [root.resolve()]
    assert view.truncated == [f"{root.resolve()}: depth limit reached"], (
        "subdirectories below the depth limit must be reported as unscanned"
    )


def test_extra_roots_are_part_of_the_roots(tmp_path):
    extra = tmp_path / "projects"
    (extra / "svc").mkdir(parents=True)
    view = PathView([], depth=2, max_entries=100, extra_roots=[extra])
    assert view.extra_roots == (extra.resolve(),), "extra roots are kept resolved"
    assert view.is_dir(extra / "svc"), "extra roots are places the view may look at"


def test_walk_reports_entry_limit(tmp_path):
    root = tmp_path / "projects"
    for index in range(6):
        (root / f"p{index}" / ".workbuddy" / "memory").mkdir(parents=True)
    view = PathView([root], depth=4, max_entries=3)
    assert view.walk_for(root, ".workbuddy") == [], "walking must stop at the entry limit"
    assert view.truncated == [f"{root.resolve()}: entry limit reached"], view.truncated


def test_list_dir_consumes_only_the_entry_budget(tmp_path, monkeypatch):
    root = tmp_path / "root"
    for index in range(50):
        (root / f"d{index:02d}").mkdir(parents=True)
    consumed: list[Path] = []
    real_iterdir = Path.iterdir

    def counting_iterdir(self):
        for child in real_iterdir(self):
            consumed.append(child)
            yield child

    monkeypatch.setattr(Path, "iterdir", counting_iterdir)
    view = PathView([root], depth=1, max_entries=4)

    children = view.list_dir(root)

    assert len(children) == 4, "the budget caps what a listing returns"
    assert len(consumed) == 5, (
        "only one entry beyond the budget is read, to know the listing was truncated"
    )
    assert view.truncated == [f"{root}: entry limit reached"]


def test_list_dir_budget_is_shared_by_direct_callers(tmp_path):
    """A host probe calling list_dir directly is bounded by the same view budget."""
    root = tmp_path / "root"
    for index in range(3):
        (root / f"d{index}").mkdir(parents=True)
    view = PathView([root], depth=1, max_entries=1)

    assert len(view.list_dir(root)) == 1
    assert view.list_dir(root) == [], "the budget belongs to the view, not to one call"
    assert view.truncated == [f"{root}: entry limit reached"]


def test_unreadable_directory_is_skipped_not_raised(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    (root / "locked" / ".workbuddy" / "memory").mkdir(parents=True)
    (root / "open" / ".workbuddy" / "memory").mkdir(parents=True)
    real_iterdir = Path.iterdir

    def iterdir(self):
        if self.name == "locked":
            raise PermissionError(13, "Permission denied", str(self))
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    view = PathView([root], depth=2, max_entries=100)
    assert view.walk_for(root, ".workbuddy") == [(root / "open").resolve()], (
        "a denied directory must not abort the walk"
    )
    assert view.read_failed
    assert any(
        "locked" in note and "Permission denied" in note for note in view.skipped
    ), f"denied directory was not reported: {view.skipped}"


def test_scan_grant_roundtrip_and_version(tmp_path, link_directory):
    home = MemoryHome(tmp_path / "memory")
    assert load_scan_grant(home) == ScanGrant(), "a missing grant file yields the default grant"
    assert not home.root.exists(), "reading a missing grant must not create the data directory"
    projects = tmp_path / "projects"
    projects.mkdir()
    link_directory(projects, tmp_path / "alias")
    grant = change_scan_grant(
        ScanGrant(), allowed=True, extra_dirs=(str(tmp_path / "alias"), "", str(projects))
    )
    assert grant.version == 2, "change_scan_grant must bump the version"
    assert grant.allowed is True
    assert grant.extra_dirs == (str(projects.resolve()),), (
        "extra_dirs are stored as resolved real paths, without blanks or duplicates"
    )
    save_scan_grant(home, grant)
    path = home.root / "scan.json"
    if os.name != "nt":
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == 0o600, f"scan grant is not private: {oct(mode)}"
    loaded = load_scan_grant(home)
    assert loaded == grant, "saved grant does not round-trip"
    runtime = replace(loaded, failures={"codex|/c|||": 2}, pending_sync=("abc",), manual=("k",))
    assert runtime.version == loaded.version, "runtime state must not bump the grant version"
    save_scan_grant(home, runtime)
    assert load_scan_grant(home) == runtime, "runtime state does not round-trip"


def test_scan_grant_lock_allows_read_modify_write(tmp_path):
    home = MemoryHome(tmp_path / "memory")
    home.root.mkdir()
    with scan_grant_lock(home):
        grant = load_scan_grant(home)
        save_scan_grant(home, change_scan_grant(grant, allowed=True))
    assert load_scan_grant(home).allowed is True, "nested load/save must not deadlock"


def test_scan_schema_without_version_requires_new_authorization(tmp_path):
    home = MemoryHome(tmp_path / "memory")
    home.root.mkdir()
    (home.root / "scan.json").write_text(
        '{"allowed": true, "host_homes": ["/old/codex"]}', encoding="utf-8"
    )
    before = (home.root / "scan.json").read_bytes()
    grant = load_scan_grant(home)
    assert grant.allowed is False
    assert grant.host_homes == {}, "the old list form must not be reused as a host home mapping"
    assert (home.root / "scan.json").read_bytes() == before, (
        "loading an incompatible grant must not rewrite or discard it"
    )


def test_incompatible_scan_schema_keeps_host_homes_as_directory_hint(tmp_path):
    home = MemoryHome(tmp_path / "memory")
    home.root.mkdir()
    codex_home = tmp_path / "custom-codex"
    path = home.root / "scan.json"
    path.write_text(json.dumps({
        "allowed": True,
        "extra_dirs": [str(tmp_path / "legacy-extra")],
        "host_homes": {"JIUWEN_CODEX_HOME": str(codex_home)},
    }), encoding="utf-8")
    before = path.read_bytes()

    grant = load_scan_grant(home)

    assert grant.allowed is False
    assert grant.extra_dirs == ()
    assert grant.host_homes == {"JIUWEN_CODEX_HOME": str(codex_home.resolve())}
    assert scan_grant_incompatible(home) is True
    assert path.read_bytes() == before

    with pytest.raises(ScanGrantReauthorizationRequired):
        save_scan_grant(home, ScanGrant(allowed=True))
    assert path.read_bytes() == before


def test_save_scan_grant_refuses_incompatible_file_without_reauthorization(tmp_path):
    home = MemoryHome(tmp_path / "memory")
    home.root.mkdir()
    path = home.root / "scan.json"
    path.write_text('{"allowed": true, "extra_dirs": ["/legacy"]}\n', encoding="utf-8")
    before = path.read_bytes()

    with pytest.raises(ScanGrantReauthorizationRequired):
        save_scan_grant(home, ScanGrant(allowed=True))

    assert path.read_bytes() == before


def test_corrupt_grant_is_not_allowed(tmp_path):
    home = MemoryHome(tmp_path / "memory")
    home.root.mkdir()
    path = home.root / "scan.json"
    path.write_text("{not json", encoding="utf-8")
    assert load_scan_grant(home) == ScanGrant(), "a corrupt grant must not grant anything"
    path.write_text('{"allowed": "yes", "auto_connect": 1, "depth": -1}', encoding="utf-8")
    grant = load_scan_grant(home)
    assert grant.allowed is False, "only an explicit true authorizes scanning"
    assert grant.auto_connect is True and grant.depth == 4, "ill-typed fields fall back to defaults"


def test_unreadable_grant_is_not_allowed(tmp_path, monkeypatch):
    home = MemoryHome(tmp_path / "memory")
    home.root.mkdir()
    (home.root / "scan.json").write_text('{"allowed": true}', encoding="utf-8")

    def refuse(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "read_text", refuse)
    assert load_scan_grant(home) == ScanGrant(), "a grant that cannot be read grants nothing"


def test_scan_grant_waits_for_another_process(tmp_path):
    home = MemoryHome(tmp_path / "memory")
    home.root.mkdir()
    helper = subprocess.Popen(
        [sys.executable, "-c", _HOLD_LOCK, str(home.root / "scan.json.lock")],
        cwd=Path(__file__).resolve().parents[4],
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert helper.stdout.readline().strip() == "locked", "helper did not take the lock"
        started = time.monotonic()
        save_scan_grant(home, ScanGrant(allowed=True))
        waited = time.monotonic() - started
    finally:
        helper.kill()
        helper.wait(timeout=30)
    assert waited >= 0.5, f"grant write did not wait for the lock holder: {waited:.2f}s"
    assert load_scan_grant(home).allowed is True
