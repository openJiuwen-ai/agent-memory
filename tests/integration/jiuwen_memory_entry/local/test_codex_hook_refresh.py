"""Managed Codex hooks remain verifiable after their original launcher changes."""

from __future__ import annotations

import os
import shlex
import sys
from dataclasses import replace

import pytest

from jiuwen_memory_entry.local.hosts import HostInstall
from jiuwen_memory_entry.local.hosts.codex import CodexHookWriter

pytestmark = pytest.mark.integration
INSTALL_ID = "codex-1234567890abcdef"


@pytest.mark.skipif(os.name == "nt", reason="real launcher wrapper verification")
def test_hook_refresh_executes_a_real_recorded_launcher(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    old_runtime = tmp_path / "old runtime" / "python"
    old_runtime.parent.mkdir()
    old_runtime.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n", encoding="utf-8",
    )
    old_runtime.chmod(0o700)
    original = HostInstall(
        INSTALL_ID, "codex", INSTALL_ID, "default", interpreter=str(old_runtime),
    )
    recorded = tuple(CodexHookWriter.merge(original))

    assert CodexHookWriter.verify_recorded_execution(
        replace(original, interpreter=sys.executable, recorded_hooks=recorded)
    )
