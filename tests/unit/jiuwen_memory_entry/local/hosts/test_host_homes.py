"""Host-home resolution order for scan workers and Portal status preflight."""

from __future__ import annotations

import pytest

from jiuwen_memory_entry.local.hosts import (
    _restore_host_home,
    configured_host_home,
    scoped_host_homes,
)

pytestmark = pytest.mark.unit


def test_scoped_host_home_respects_explicit_environment_and_restores(tmp_path, monkeypatch):
    for name in ("JIUWEN_CODEX_HOME", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    saved = str(tmp_path / "saved")
    explicit = str(tmp_path / "explicit")

    with scoped_host_homes({"JIUWEN_CODEX_HOME": saved}):
        assert configured_host_home("JIUWEN_CODEX_HOME") == saved
        monkeypatch.setenv("JIUWEN_CODEX_HOME", explicit)
        assert configured_host_home("JIUWEN_CODEX_HOME") == explicit
        assert configured_host_home(
            "JIUWEN_CODEX_HOME", {"JIUWEN_CODEX_HOME": explicit}
        ) == explicit
        monkeypatch.delenv("JIUWEN_CODEX_HOME")
        assert configured_host_home("JIUWEN_CODEX_HOME") == saved

    assert configured_host_home("JIUWEN_CODEX_HOME") == ""


def test_restore_scope_takes_precedence_over_saved_host_home(tmp_path, monkeypatch):
    for name in ("JIUWEN_CODEX_HOME", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    saved = str(tmp_path / "saved")
    restored = str(tmp_path / "restored")

    with scoped_host_homes({"JIUWEN_CODEX_HOME": saved}):
        assert configured_host_home("JIUWEN_CODEX_HOME") == saved
        with _restore_host_home("JIUWEN_CODEX_HOME", restored):
            assert configured_host_home("JIUWEN_CODEX_HOME") == restored
        assert configured_host_home("JIUWEN_CODEX_HOME") == saved

    assert configured_host_home("JIUWEN_CODEX_HOME") == ""


def test_scoped_host_home_only_accepts_canonical_grant_keys(tmp_path, monkeypatch):
    for name in ("JIUWEN_CODEX_HOME", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)

    with scoped_host_homes({"CODEX_HOME": str(tmp_path / "native")}):
        assert configured_host_home("JIUWEN_CODEX_HOME") == ""
