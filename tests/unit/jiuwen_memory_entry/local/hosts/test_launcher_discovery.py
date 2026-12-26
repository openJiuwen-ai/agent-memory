"""Shared discovery rules for automatic and operator-selected launchers."""

from __future__ import annotations

import pytest

from jiuwen_memory_entry.local.hosts import registry
from jiuwen_memory_entry.local.hosts.discovery import validated_launcher

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("suffix", (".cmd", ".bat"))
def test_manual_and_automatic_launcher_rules_accept_windows_shims(
    tmp_path, monkeypatch, suffix,
):
    launcher = tmp_path / f"codex{suffix}"
    launcher.write_text("@echo off\n", encoding="utf-8")
    launcher.chmod(0o755)
    monkeypatch.setattr(registry.shutil, "which", lambda _name: None)

    assert validated_launcher("codex", launcher) == launcher.absolute()
    assert registry.agent_executable("codex", extra_dirs=(tmp_path,)) == launcher.resolve()
