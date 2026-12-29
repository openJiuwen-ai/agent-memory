"""Hermes installers place their launcher outside the desktop process PATH."""

import shutil
import sysconfig
from pathlib import Path

import pytest

from jiuwen_memory_entry.local.scan import ScanGrant, probe_all

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("installed", [True, False])
def test_hermes_private_bin_without_path(tmp_path, monkeypatch, installed):
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "config.yaml").touch()
    launcher = home / "bin" / "hermes.exe"
    if installed:
        launcher.parent.mkdir()
        launcher.touch()
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(sysconfig, "get_path", lambda *args: None)
    for variable in ("APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(variable, str(tmp_path / variable))

    report = probe_all(ScanGrant(allowed=True, depth=2, max_entries=100))
    (result,) = [result for result in report.results if result.host == "hermes"]

    assert result.state == ("found" if installed else "suspected")
    if installed:
        assert str(launcher.resolve()) in result.evidence
        assert result.reason == ""
    else:
        assert result.blocker == "installation_unverified"
        assert "has not been verified" in result.reason
