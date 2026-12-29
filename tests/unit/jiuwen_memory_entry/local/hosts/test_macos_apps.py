"""Bounded macOS application metadata used by local host probes."""

from __future__ import annotations

import os
import plistlib
import shutil
import sysconfig
from pathlib import Path

import pytest

from jiuwen_memory_entry.local.hosts import macos_apps
from jiuwen_memory_entry.local.hosts.macos_apps import find_applications
from jiuwen_memory_entry.local.scan import PathView, ScanGrant, instance_key, probe_all

pytestmark = pytest.mark.unit


def _application(
    root: Path,
    *,
    bundle_id: str = "com.openai.codex",
    executable_name: str = "Codex",
    executable: bool = True,
    name: str = "ChatGPT.app",
) -> Path:
    bundle = root / name
    contents = bundle / "Contents"
    contents.mkdir(parents=True, exist_ok=True)
    if Path(executable_name).name == executable_name:
        launcher = contents / "MacOS" / executable_name
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        launcher.chmod(0o755 if executable else 0o644)
    (contents / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": bundle_id,
        "CFBundleExecutable": executable_name,
    }))
    return bundle


def test_standard_application_bundle_is_validated(tmp_path):
    root = tmp_path / "Applications"
    bundle = _application(root)
    view = PathView([], depth=0, max_entries=10, metadata_roots=[root])

    found = find_applications(view, ("com.openai.codex",))

    assert len(found) == 1
    assert found[0].bundle == bundle.resolve()
    assert found[0].executable == (bundle / "Contents/MacOS/Codex").resolve()


@pytest.mark.parametrize(
    ("bundle_id", "executable_name", "executable"),
    [
        ("com.example.other", "Codex", True),
        ("com.openai.codex", "../Codex", True),
        ("com.openai.codex", "Codex", False),
    ],
)
def test_invalid_application_bundle_is_not_evidence(
    tmp_path, bundle_id, executable_name, executable,
):
    root = tmp_path / "Applications"
    _application(
        root,
        bundle_id=bundle_id,
        executable_name=executable_name,
        executable=executable,
    )
    view = PathView([], depth=0, max_entries=10, metadata_roots=[root])

    assert find_applications(view, ("com.openai.codex",)) == ()


def test_broken_plist_does_not_hide_a_valid_application(tmp_path):
    root = tmp_path / "Applications"
    valid = _application(root)
    broken = root / "Broken.app" / "Contents"
    broken.mkdir(parents=True)
    info = broken / "Info.plist"
    info.write_text("<plist><dict>", encoding="utf-8")
    view = PathView([], depth=0, max_entries=10, metadata_roots=[root])

    found = find_applications(view, ("com.openai.codex",))

    assert [application.bundle for application in found] == [valid.resolve()]
    assert any(str(info) in note for note in view.skipped)


def test_unexpected_plist_parser_error_does_not_hide_a_valid_application(
    tmp_path, monkeypatch,
):
    root = tmp_path / "Applications"
    valid = _application(root)
    broken = root / "Broken.app" / "Contents"
    broken.mkdir(parents=True)
    info = broken / "Info.plist"
    info.write_bytes(b"malformed")
    loads = plistlib.loads

    def parse(data):
        if data == b"malformed":
            raise OverflowError("malformed binary plist")
        return loads(data)

    monkeypatch.setattr(plistlib, "loads", parse)
    view = PathView([], depth=0, max_entries=10, metadata_roots=[root])

    found = find_applications(view, ("com.openai.codex",))

    assert [application.bundle for application in found] == [valid.resolve()]
    assert any(str(info) in note for note in view.skipped)


def test_oversized_plist_is_bounded_and_does_not_hide_a_valid_application(
    tmp_path, monkeypatch,
):
    root = tmp_path / "Applications"
    valid = _application(root, name="Valid.app")
    oversized = root / "Oversized.app" / "Contents"
    oversized.mkdir(parents=True)
    info = oversized / "Info.plist"
    info.write_bytes(b"x" * (macos_apps.MAX_INFO_PLIST_BYTES + 1))
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda *_args, **_kwargs: pytest.fail("plist must use a bounded read"),
    )
    view = PathView([], depth=0, max_entries=10, metadata_roots=[root])

    found = find_applications(view, ("com.openai.codex",))

    assert [application.bundle for application in found] == [valid.resolve()]
    assert any(
        str(info) in note and "exceeds" in note
        for note in view.skipped
    )


def test_non_string_bundle_id_is_not_evidence(tmp_path):
    root = tmp_path / "Applications"
    valid = _application(root, name="Valid.app")
    _application(root, bundle_id=["com.openai.codex"], name="Invalid.app")
    view = PathView([], depth=0, max_entries=10, metadata_roots=[root])

    found = find_applications(view, ("com.openai.codex",))

    assert [application.bundle for application in found] == [valid.resolve()]


@pytest.mark.skipif(os.name != "posix", reason="file symlink loop behavior")
def test_plist_and_executable_symlink_loops_are_skipped(tmp_path):
    root = tmp_path / "Applications"
    plist_loop = root / "PlistLoop.app" / "Contents"
    plist_loop.mkdir(parents=True)
    (plist_loop / "Info.plist").symlink_to(plist_loop / "Info.plist")

    executable_loop = root / "ExecutableLoop.app" / "Contents"
    (executable_loop / "MacOS").mkdir(parents=True)
    (executable_loop / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": "com.openai.codex",
        "CFBundleExecutable": "Codex",
    }))
    (executable_loop / "MacOS" / "Codex").symlink_to(
        executable_loop / "MacOS" / "Codex"
    )
    view = PathView([], depth=0, max_entries=10, metadata_roots=[root])

    assert find_applications(view, ("com.openai.codex",)) == ()
    assert any("PlistLoop.app" in note for note in view.skipped)


def _probe_environment(tmp_path, monkeypatch, applications: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(sysconfig, "get_path", lambda *_args: None)
    monkeypatch.setattr(macos_apps, "application_roots", lambda: (applications,))


def test_codex_app_and_config_are_found_without_process_path(tmp_path, monkeypatch):
    applications = tmp_path / "Applications"
    _application(applications)
    codex = tmp_path / "codex"
    codex.mkdir()
    (codex / "config.toml").write_text('model = "keep"\n', encoding="utf-8")
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(codex))
    _probe_environment(tmp_path, monkeypatch, applications)

    (result,) = [
        item for item in probe_all(ScanGrant(allowed=True)).results
        if item.host == "codex"
    ]

    assert result.state == "found"
    assert result.blocker == ""
    assert result.auto_connect_eligible is False, "application evidence needs explicit connect"
    assert str(applications / "ChatGPT.app") in result.evidence[0]


def test_codex_application_without_initialization_is_not_ready(tmp_path, monkeypatch):
    applications = tmp_path / "Applications"
    _application(applications)
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "missing-codex"))
    _probe_environment(tmp_path, monkeypatch, applications)

    (result,) = [
        item for item in probe_all(ScanGrant(allowed=True)).results
        if item.host == "codex"
    ]

    assert result.state == "suspected"
    assert result.blocker == "client_not_initialized"
    assert result.auto_connect_eligible is False


def test_config_only_codex_is_unverified_not_missing(tmp_path, monkeypatch):
    codex = tmp_path / "codex"
    codex.mkdir()
    (codex / "config.toml").write_text("", encoding="utf-8")
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(codex))
    _probe_environment(tmp_path, monkeypatch, tmp_path / "empty-apps")

    (result,) = [
        item for item in probe_all(ScanGrant(allowed=True)).results
        if item.host == "codex"
    ]

    assert result.state == "suspected"
    assert result.blocker == "installation_unverified"
    assert result.auto_connect_eligible is False


def test_dsh_application_and_web_profile_do_not_require_cli(tmp_path, monkeypatch):
    applications = tmp_path / "Applications"
    _application(
        applications,
        bundle_id="com.deepseek.dsh",
        name="DeepSeek Harness.app",
    )
    dsh = tmp_path / "dsh"
    (dsh / "profiles" / "web").mkdir(parents=True)
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(dsh))
    _probe_environment(tmp_path, monkeypatch, applications)

    (result,) = [
        item for item in probe_all(ScanGrant(allowed=True)).results
        if item.host == "dsh" and item.instance["profile"] == "web"
    ]

    assert result.state == "found"
    assert result.auto_connect_eligible is False
    assert "dsh command not found" in result.reason
    assert str(applications / "DeepSeek Harness.app") in result.evidence
    assert result.memory_roots == (str(dsh.resolve()),)
    assert result.importable == ("session_turn",)


def test_dsh_launcher_override_suppresses_missing_cli_diagnostic(tmp_path, monkeypatch):
    dsh = tmp_path / "dsh"
    profile = dsh / "profiles" / "web"
    profile.mkdir(parents=True)
    (profile / "cordis.patch.yml").write_text("{}\n", encoding="utf-8")
    launcher = tmp_path / "bin" / "dsh"
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o755)
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(dsh))
    _probe_environment(tmp_path, monkeypatch, tmp_path / "empty-apps")
    key = instance_key(
        "dsh",
        {"config_root": str(dsh.resolve()), "profile": "web"},
    )

    (result,) = probe_all(ScanGrant(
        allowed=True,
        launcher_overrides={key: str(launcher)},
    )).results

    assert result.state == "found"
    assert result.auto_connect_eligible is False
    assert "dsh command not found" not in result.reason


def test_dsh_desktop_application_is_foreground_only(tmp_path, monkeypatch):
    applications = tmp_path / "Applications"
    _application(
        applications,
        bundle_id="com.deepseek.dsh",
        name="DeepSeek Harness.app",
    )
    dsh = tmp_path / "dsh"
    (dsh / "profiles" / "desktop").mkdir(parents=True)
    (dsh / "profiles" / "desktop" / "cordis.patch.yml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(dsh))
    _probe_environment(tmp_path, monkeypatch, applications)

    (result,) = [
        item for item in probe_all(ScanGrant(allowed=True)).results
        if item.host == "dsh" and item.instance["profile"] == "desktop"
    ]

    assert result.state == "found"
    assert result.auto_connect_eligible is False


def test_application_metadata_consumes_the_scan_entry_budget(tmp_path):
    root = tmp_path / "Applications"
    _application(root)
    (root / "Other.app").mkdir()
    view = PathView([], depth=0, max_entries=1, metadata_roots=[root])

    assert view.list_metadata_dir(root)
    assert not view.list_metadata_dir(root)
    assert any("entry limit reached" in item for item in view.truncated)


@pytest.mark.skipif(os.name != "posix", reason="symbolic link behavior")
def test_application_bundle_symlink_is_rejected(tmp_path, link_directory):
    root = tmp_path / "Applications"
    root.mkdir()
    real = _application(tmp_path / "elsewhere")
    link_directory(real, root / "ChatGPT.app")
    view = PathView([], depth=0, max_entries=10, metadata_roots=[root])

    assert find_applications(view, ("com.openai.codex",)) == ()


@pytest.mark.skipif(os.name != "posix", reason="symbolic link behavior")
def test_application_contents_symlink_is_rejected(tmp_path, link_directory):
    external = tmp_path / "external"
    source = _application(external)
    root = tmp_path / "Applications"
    bundle = root / "ChatGPT.app"
    bundle.mkdir(parents=True)
    link_directory(source / "Contents", bundle / "Contents")
    view = PathView([], depth=0, max_entries=10, metadata_roots=[root])

    assert find_applications(view, ("com.openai.codex",)) == ()


@pytest.mark.skipif(os.name != "posix", reason="symbolic link behavior")
def test_standard_application_root_symlink_is_not_authorized(
    tmp_path, monkeypatch, link_directory,
):
    external = tmp_path / "external"
    external.mkdir()
    applications = tmp_path / "Applications"
    link_directory(external, applications)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(macos_apps.sys, "platform", "darwin")
    monkeypatch.delenv("JIUWEN_MACOS_APP_SCAN", raising=False)

    assert applications not in macos_apps.application_roots()
