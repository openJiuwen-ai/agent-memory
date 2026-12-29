# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""First-launch discovery uses installed product metadata and never creates a profile."""

import json
import shutil
import sysconfig
from contextlib import nullcontext
from pathlib import Path, PureWindowsPath

import pytest

from jiuwen_memory_entry.local.hosts import HostInstall, windows_desktop
from jiuwen_memory_entry.local.hosts.dsh import DshMcpWriter
from jiuwen_memory_entry.local.hosts.windows_desktop import _local_path
from jiuwen_memory_entry.local.hosts.workbuddy import WorkBuddyMcpWriter
from jiuwen_memory_entry.local.scan import HOST_HOME_VARIABLES, ScanGrant, probe_all

pytestmark = pytest.mark.unit

WB_MANIFEST = "resources/app.asar.unpacked/cli/product.json"
UNINSTALL_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"


class InstalledApps:
    HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE = 1, 2
    KEY_READ, KEY_WOW64_32KEY, KEY_WOW64_64KEY = 4, 8, 16
    REG_SZ, REG_EXPAND_SZ = 1, 2

    def __init__(self, user, machine):
        self.environment = {}
        self.views = {
            (self.HKEY_CURRENT_USER, self.KEY_READ | self.KEY_WOW64_64KEY): user,
            (self.HKEY_LOCAL_MACHINE, self.KEY_READ | self.KEY_WOW64_32KEY): machine,
        }

    def open_key(self, parent, name, reserved=0, access=0):
        try:
            if name == UNINSTALL_KEY:
                return nullcontext(self.views[parent, access])
            if name == "Environment" and parent == self.HKEY_CURRENT_USER:
                return nullcontext(self.environment)
            if name == r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment":
                raise FileNotFoundError(name)
            assert any(v is parent and flags == access for (_, flags), v in self.views.items())
            return nullcontext(parent[name])
        except KeyError as exc:
            raise FileNotFoundError(name) from exc

    @staticmethod
    def enum_key(parent, index):
        try:
            return list(parent)[index]
        except IndexError as exc:
            raise OSError("no more keys") from exc

    def query_value(self, key, field):
        if field not in key:
            raise FileNotFoundError(field)
        return key[field], self.REG_SZ

    # Match the external winreg API consumed by the scanner.
    OpenKey = open_key
    EnumKey = enum_key
    QueryValueEx = query_value


@pytest.fixture(name="desktop_releases", params=['"{exe}", 0', '"{exe},0"'])
def fixture_desktop_releases(tmp_path, monkeypatch, request):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(sysconfig, "get_path", lambda *args: None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    for variable in ("APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(variable, str(tmp_path / variable))
    for name in HOST_HOME_VARIABLES:
        monkeypatch.setenv(name, str(tmp_path / name))
    directory = tmp_path / "Program Files" / "DeepSeek Harness"
    directory.mkdir(parents=True)
    (directory / "DeepSeek Harness.exe").touch()
    dsh = {"DisplayName": "DeepSeek Harness", "InstallLocation": str(directory)}
    wb = tmp_path / "Program Files" / "WorkBuddy" / "WorkBuddy.exe"
    metadata = wb.parent / WB_MANIFEST
    metadata.parent.mkdir(parents=True)
    metadata.write_text('{"dataFolderName":".workbuddy"}', encoding="utf-8")
    wb.touch()
    # Different installers, versions and registry views, including an icon-only registration.
    workbuddy = {"DisplayName": "WorkBuddy 12.0", "DisplayIcon": request.param.format(exe=wb)}
    user = {"new-dsh-installer": dsh}
    machine = {"new-workbuddy-installer": workbuddy}
    monkeypatch.setattr(windows_desktop, "winreg", InstalledApps(user, machine))
    return user, machine


def test_scan_before_and_after_first_connection(tmp_path, desktop_releases, monkeypatch):
    with monkeypatch.context() as denied:
        denied.setattr(windows_desktop, "_registrations", lambda *_: pytest.fail("scan denied"))
        assert probe_all(ScanGrant()).results == []
    dsh = tmp_path / "JIUWEN_DSH_HOME"
    wb = tmp_path / "JIUWEN_WORKBUDDY_HOME"
    allowed = ScanGrant(allowed=True, auto_connect=False)
    found = probe_all(allowed).results
    assert [(r.host, r.state) for r in found] == [("dsh", "found"), ("workbuddy", "found")]
    assert found[0].instance["profile"] == "desktop"
    assert found[1].instance["edition"] == "community"
    assert all(Path(r.evidence[0]).is_file() and not r.memory_roots for r in found)
    assert not dsh.exists() and not wb.exists()

    dsh_client = HostInstall("desktop", "dsh", "client", "p", profile="desktop")
    dsh_entries = DshMcpWriter().merge(dsh_client)
    assert (dsh / "profiles" / "desktop" / "cordis.patch.yml").is_file()
    assert DshMcpWriter().verify(dsh_client)

    wb_client = HostInstall(
        "community", "workbuddy", "client", "p", edition="community"
    )
    wb_entries = WorkBuddyMcpWriter().merge(wb_client)
    assert WorkBuddyMcpWriter().verify(wb_client)
    assert (wb / "mcp.json").is_file()
    assert dsh_entries
    assert wb_entries
    # Existing configuration still requires live installation evidence after uninstall fixes.
    assert [r.instance for r in probe_all(allowed).results] == [r.instance for r in found]


def test_rescan_detects_new_desktop_installations(desktop_releases):
    user, machine = desktop_releases
    dsh = user.pop("new-dsh-installer")
    workbuddy = machine.pop("new-workbuddy-installer")
    grant = ScanGrant(allowed=True)
    assert probe_all(grant).results == []

    user["new-dsh-installer"] = dsh
    machine["new-workbuddy-installer"] = workbuddy
    assert [(result.host, result.state) for result in probe_all(grant).results] == [
        ("dsh", "found"), ("workbuddy", "found"),
    ]


@pytest.mark.parametrize(
    "invalid", ["removed", "wrong_edition", "wrong_name", "other_app", "missing_manifest", "file"]
)
def test_unusable_registration_cannot_offer_workbuddy(tmp_path, desktop_releases, invalid):
    wb = tmp_path / "JIUWEN_WORKBUDDY_HOME"
    directory = tmp_path / "Program Files" / "WorkBuddy"
    exe = directory / "WorkBuddy.exe"
    _, machine = desktop_releases
    record = machine["new-workbuddy-installer"]
    if invalid == "removed":
        exe.unlink()
    elif invalid == "wrong_edition":
        (directory / WB_MANIFEST).write_text(
            '{"productName":"WorkBuddy","dataFolderName":".codebuddy"}', encoding="utf-8"
        )
    elif invalid == "wrong_name":
        record["DisplayIcon"] = str(exe.rename(directory / "Other.exe"))
    elif invalid == "other_app":
        record["DisplayName"] = "WorkBuddyBackup"
    elif invalid == "missing_manifest":
        (directory / WB_MANIFEST).unlink()
    else:
        wb.touch()
    assert not any(r.host == "workbuddy" for r in probe_all(ScanGrant(allowed=True)).results)


def test_existing_web_and_registered_desktop_are_separate(tmp_path, desktop_releases, monkeypatch):
    # The web profile requires CLI installation evidence in addition to its directory.
    launcher = tmp_path / "dsh.exe"
    launcher.touch()
    monkeypatch.setattr(shutil, "which", lambda name: str(launcher) if name == "dsh" else None)
    root = tmp_path / "JIUWEN_DSH_HOME" / "profiles"
    (root / "web").mkdir(parents=True)
    results = [r for r in probe_all(ScanGrant(allowed=True)).results if r.host == "dsh"]
    assert {r.instance["profile"] for r in results} == {"desktop", "web"}
    assert all(r.state == "found" for r in results)
    assert not (root / "desktop").exists()
    assert [r.instance["profile"] for r in results if r.memory_roots] == ["web"]


def test_upgrade_and_missing_version_do_not_hide_clients(tmp_path, desktop_releases):
    user, machine = desktop_releases
    manifest = tmp_path / "Program Files" / "WorkBuddy" / WB_MANIFEST
    manifest.write_text(json.dumps({
        "unrelatedProductData": "x" * (1024 * 1024), "dataFolderName": ".workbuddy",
    }), encoding="utf-8")
    for version in ("42.1.2", "next-preview", ""):
        for record in (user["new-dsh-installer"], machine["new-workbuddy-installer"]):
            record["DisplayVersion"] = version
        assert {r.host for r in probe_all(ScanGrant(allowed=True)).results} == {"dsh", "workbuddy"}
    # Older registrations can omit a display name. Known product keys still work.
    user["1bf39983-50d0-5fe0-9ef4-cece76f67c5e"] = user.pop("new-dsh-installer")
    del next(iter(user.values()))["DisplayName"]
    assert any(r.host == "dsh" for r in probe_all(ScanGrant(allowed=True)).results)


@pytest.fixture(name="workbuddy_registration")
def fixture_workbuddy_registration(tmp_path, monkeypatch):
    launcher = tmp_path / "WorkBuddy" / "WorkBuddy.exe"
    launcher.parent.mkdir()
    launcher.touch()
    registration = {
        "DisplayName": "WorkBuddy 5.13.2",
        "DisplayIcon": f"{launcher},0",
        "DisplayVersion": "5.12.3",
    }
    user = {"BFD312E9-1019-4F57-9F44-F86246833B50": registration}
    monkeypatch.setattr(windows_desktop, "winreg", InstalledApps(user, {}))
    return launcher, registration


@pytest.mark.parametrize(("registered_version", "with_app", "data_folder", "found"), [
    ("5.13.2", True, ".workbuddy", True),
    ("5.13.2", True, ".codebuddy", False),
    ("5.13.2", False, ".workbuddy", False),
    ("5.12.3", True, ".workbuddy", True),
    ("5.9.9", True, ".workbuddy", True),
    ("5.12.3", True, ".codebuddy", False),
    ("5.12.3", False, ".workbuddy", False),
    ("5.13.3", True, ".workbuddy", False),
    (r"..\versions\5.13.2", True, ".workbuddy", False),
])
def test_workbuddy_versioned_install(
    tmp_path, workbuddy_registration, registered_version, with_app, data_folder, found,
):
    launcher, registration = workbuddy_registration
    registration["DisplayVersion"] = registered_version
    package = launcher.parent / "versions" / "5.13.2"
    manifest = package / WB_MANIFEST
    manifest.parent.mkdir(parents=True)
    if with_app:
        (package / "WorkBuddy-app.exe").touch()
    manifest.write_text(json.dumps({"dataFolderName": data_folder}), encoding="utf-8")

    home = tmp_path / ".workbuddy"
    assert windows_desktop.first_launch_executable("workbuddy", home) == (
        launcher.resolve() if found else None
    )
    assert not home.exists()


def test_workbuddy_rescan_after_auto_update(tmp_path, desktop_releases):
    _, machine = desktop_releases
    record = machine["new-workbuddy-installer"]
    record["DisplayVersion"] = "5.12.3"
    directory = tmp_path / "Program Files" / "WorkBuddy"
    (directory / WB_MANIFEST).unlink()
    home = tmp_path / "JIUWEN_WORKBUDDY_HOME"
    home.mkdir()
    (home / "mcp.json").write_text("{}", encoding="utf-8")
    versions = directory / "versions"
    versions.mkdir()
    for index in range(32):
        (versions / f".5.13.{index}.stub").mkdir()
    (versions / "update.tmp").touch()

    def community():
        results = probe_all(ScanGrant(allowed=True)).results
        (result,) = [r for r in results if r.host == "workbuddy"]
        assert result.instance["edition"] == "community"
        return result.state, result.blocker

    assert community() == ("suspected", "client_not_installed")
    package = versions / "5.13.2"
    manifest = package / WB_MANIFEST
    manifest.parent.mkdir(parents=True)
    (package / "WorkBuddy-app.exe").touch()
    assert community() == ("suspected", "client_not_installed")
    manifest.write_text('{"dataFolderName":".workbuddy"}', encoding="utf-8")
    assert community() == ("found", "")
    assert record["DisplayVersion"] == "5.12.3"
    assert (home / "mcp.json").read_text(encoding="utf-8") == "{}"


def test_workbuddy_upgrade_limit_counts_only_version_directories(tmp_path, workbuddy_registration):
    launcher, _ = workbuddy_registration
    home = tmp_path / ".workbuddy"
    versions = launcher.parent / "versions"
    package = versions / "5.13.2"
    manifest = package / WB_MANIFEST
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"dataFolderName":".workbuddy"}', encoding="utf-8")
    (package / "WorkBuddy-app.exe").touch()
    for index in range(31):
        (versions / f"5.14.{index}").mkdir()

    # A file with a version-like name must not consume the last directory slot.
    (versions / "5.15.0").touch()
    assert windows_desktop.first_launch_executable("workbuddy", home) == launcher.resolve()
    (versions / "5.15.1").mkdir()
    assert windows_desktop.first_launch_executable("workbuddy", home) is None


def test_workbuddy_multiple_upgrades_require_active_release(tmp_path, workbuddy_registration):
    launcher, registration = workbuddy_registration
    home = tmp_path / ".workbuddy"
    for version, folder in [("5.13.2", ".workbuddy"), ("5.14.0", ".codebuddy")]:
        package = launcher.parent / "versions" / version
        manifest = package / WB_MANIFEST
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"dataFolderName": folder}), encoding="utf-8")
        (package / "WorkBuddy-app.exe").touch()

    assert windows_desktop.first_launch_executable("workbuddy", home) is None
    record = launcher.parent / "activation.record"
    for version in ("5.14.0", "5.13.2"):
        record.write_text(f"WB-ACTIVATION-1\n1\nhealthy\n{version}\n-\n0\n", encoding="ascii")
        expected = launcher.resolve() if version == "5.13.2" else None
        assert windows_desktop.first_launch_executable("workbuddy", home) == expected
    # An explicit registration with a conflicting manifest cannot use another edition.
    registration["DisplayVersion"] = "5.14.0"
    assert windows_desktop.first_launch_executable("workbuddy", home) is None


@pytest.mark.parametrize("redirect", ["versions", "versions/5.13.2", "versions/5.13.2/resources"])
def test_workbuddy_upgrade_rejects_redirected_directories(
    tmp_path, workbuddy_registration, link_directory, redirect,
):
    launcher, _ = workbuddy_registration
    home = tmp_path / ".workbuddy"
    package = launcher.parent / "versions" / "5.13.2"
    manifest = package / WB_MANIFEST
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"dataFolderName":".workbuddy"}', encoding="utf-8")
    (package / "WorkBuddy-app.exe").touch()
    assert windows_desktop.first_launch_executable("workbuddy", home) == launcher.resolve()

    alias = launcher.parent / redirect
    target = alias.rename(tmp_path / "outside")
    link_directory(target, alias)
    assert windows_desktop.first_launch_executable("workbuddy", home) is None


@pytest.mark.parametrize(("path", "local"), [
    (r"C:\Apps\WorkBuddy.exe", True), (r"\\?\C:\Apps\WorkBuddy.exe", True),
    (r"\\server\share\WorkBuddy.exe", False), (r"\\?\UNC\server\share\WorkBuddy.exe", False),
])
def test_registry_accepts_local_drive_path_spellings(path, local):
    assert _local_path(PureWindowsPath(path)) is local


def test_directory_in_place_of_config_is_not_connectable(tmp_path, desktop_releases):
    desktop = tmp_path / "JIUWEN_DSH_HOME" / "profiles" / "desktop"
    (desktop / "cordis.patch.yml").mkdir(parents=True)
    (tmp_path / "JIUWEN_WORKBUDDY_HOME" / "mcp.json").mkdir(parents=True)
    assert {
        result.host for result in probe_all(ScanGrant(allowed=True)).results
    } == {"dsh", "workbuddy"}
    assert not DshMcpWriter().verify(
        HostInstall("desktop", "dsh", "client", "p", profile="desktop")
    )
    assert not WorkBuddyMcpWriter().verify(
        HostInstall("community", "workbuddy", "client", "p", edition="community")
    )


def test_merge_creates_a_registered_desktop_profile(tmp_path, desktop_releases):
    directory = tmp_path / "JIUWEN_DSH_HOME" / "profiles" / "desktop"
    writer = DshMcpWriter()
    install = HostInstall("desktop", "dsh", "client", "p", profile="desktop")

    entries = writer.merge(install)

    assert directory.is_dir()
    assert writer.verify(install)
    assert writer.rollback(install, entries) == []
    assert not directory.exists()
