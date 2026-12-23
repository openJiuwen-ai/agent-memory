"""Shared local Agent test helpers."""

from __future__ import annotations

import os
import shutil
import sysconfig
from collections.abc import Callable, Mapping
from pathlib import Path

from jiuwen_memory.api import Scope
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    ConnectResult,
    Installation,
    InstanceRef,
    _write_record,
    complete_connect_result,
)
from jiuwen_memory_entry.local.scan import scan_ignore_snapshot


def probe_programs(tmp_path, monkeypatch):
    """Model installed programs only for fake host homes, without machine discovery."""
    from jiuwen_memory_entry.local.hosts import windows_desktop

    programs = tmp_path / "programs"
    programs.mkdir(exist_ok=True)
    launchers = {}
    for host in ("codex", "hermes", "dsh"):
        launcher = programs / f"{host}.exe"
        launcher.touch()
        launchers[host] = launcher

    def which(command):
        launcher = launchers.get(command)
        root = os.environ.get(f"JIUWEN_{command.upper()}_HOME", "")
        return str(launcher) if launcher and root and Path(root).is_dir() else None

    def desktop(host, directory):
        return launchers["dsh"] if host == "dsh" and directory.is_dir() else None

    monkeypatch.setattr(shutil, "which", which)
    monkeypatch.setattr(sysconfig, "get_path", lambda *args: None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    for variable in ("APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(variable, str(tmp_path / variable))
    monkeypatch.setattr(windows_desktop, "winreg", None)
    monkeypatch.setattr(windows_desktop, "first_launch_executable", desktop)


def connect_double(
    home,
    *,
    instance: dict | Callable[[str, Mapping[str, object]], dict],
    install_id: str = "hermes-1",
    state: str = "complete",
    during: Callable[[str, Mapping[str, object]], None] | None = None,
    require_snapshot: bool = False,
):
    """Return a connect double and its recorded calls.

    The double persists a connected install record and runs the production scan
    restoration against the caller's snapshot. Portal/scan explicit paths must pass
    ``ignored_before``; CLI direct connects let the lower connect take its own
    snapshot, so those callers leave ``require_snapshot`` false.
    """
    calls = []

    def fake_connect(_home, host, **options):
        calls.append((host, options))
        ignored_before = options.get("ignored_before")
        if ignored_before is None:
            if require_snapshot:
                raise AssertionError("explicit connect must reuse the caller's scan snapshot")
            ignored_before = scan_ignore_snapshot(home)
        if during is not None:
            during(host, options)
        if state == "complete":
            chosen = instance(host, options) if callable(instance) else instance
            ref = InstanceRef(host, **chosen)
            install = Installation(
                install_id=install_id,
                host=host,
                connector_id=install_id,
                actor=Scope(org="local", agent=install_id),
                project="default",
                state=STATE_CONNECTED,
                profile=ref.profile,
                edition=ref.edition,
                instance=ref,
            )
            _write_record(home, install)
            return complete_connect_result(
                home,
                install,
                ignored_before=ignored_before if options.get("restore_scan") else None,
                message=state,
            )
        return ConnectResult(install_id, state, message=state)

    return fake_connect, calls
