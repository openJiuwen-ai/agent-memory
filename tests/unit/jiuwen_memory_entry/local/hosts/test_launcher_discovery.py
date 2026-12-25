"""Shared discovery rules for automatic and operator-selected launchers."""

from __future__ import annotations

import os
from pathlib import Path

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


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks are unavailable")
def test_launcher_symlink_loop_is_invalid(tmp_path):
    first = tmp_path / "codex"
    second = tmp_path / "codex-loop"
    first.symlink_to(second)
    second.symlink_to(first)

    assert validated_launcher("codex", first) is None


@pytest.mark.parametrize(
    ("method", "error"),
    [
        ("expanduser", RuntimeError),
        ("resolve", RuntimeError),
        ("resolve", ValueError),
    ],
)
def test_launcher_path_errors_are_invalid(
    tmp_path, monkeypatch, method, error,
):
    def fail(_path, *_args, **_kwargs):
        raise error("unresolvable launcher")

    monkeypatch.setattr(Path, method, fail)

    assert validated_launcher("codex", tmp_path / "codex") is None
