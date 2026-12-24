# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A Portal selection replaces only the reserved MCP entries in that instance."""

from dataclasses import replace

import pytest

from jiuwen_memory_entry.local.hosts import HostConfigConflict, HostInstall
from jiuwen_memory_entry.local.hosts.registry import HOSTS
from jiuwen_memory_entry.local.hosts.transaction import restore_snapshots

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("name", "path", "original"),
    [
        (
            "codex", "config.toml",
            '[mcp_servers.jiuwen-memory]\nurl = "http://old.example/mcp"\n'
            '[mcp_servers.other]\ncommand = "keep-this"\n',
        ),
        (
            "hermes", "profiles/work/config.yaml",
            "mcp_servers:\n  jiuwen-memory: {url: 'http://old.example/mcp'}\n"
            "  other: {command: keep-this}\n",
        ),
        (
            "dsh", "profiles/web/cordis.patch.yml",
            "- insert:\n"
            "  - id: old\n    name: '@deepseek-ai/dsh-mcp-client'\n"
            "    config: {serverName: jiuwen-memory, url: 'http://old.example/mcp'}\n"
            "  - id: keep-this\n    name: other-plugin\n",
        ),
        (
            "workbuddy", "mcp.json",
            '{"mcpServers": { "jiuwen-memory": {"url": "http://old.example/mcp"},'
            ' "jiuwen-memory-0011aabb": {"url": "http://old.example/mcp"},'
            ' /* user comment */ "other": {"command": "keep-this"}}}\n',
        ),
    ],
)
def test_switch_replaces_unknown_reserved_entry_and_preserves_other_config(
    tmp_path, monkeypatch, name, path, original
):
    config = tmp_path / path
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(original, encoding="utf-8")
    monkeypatch.setenv(f"JIUWEN_{name.upper()}_HOME", str(tmp_path))
    writer = HOSTS[name].mcp_writer()
    installation = HostInstall(
        f"{name}-fedcba9876543210", name, "new", "default",
        profile={"hermes": "work", "dsh": "web"}.get(name, ""),
        edition="community" if name == "workbuddy" else "",
    )

    with pytest.raises(HostConfigConflict):
        writer.merge(installation)
    assert config.read_text(encoding="utf-8") == original

    selected = replace(
        installation, replacements=writer.replacement_conflicts(installation)
    )
    entries = writer.merge(selected)
    assert writer.verify(selected)
    changed = config.read_text(encoding="utf-8")
    assert "keep-this" in changed and "http://old.example/mcp" not in changed
    if name == "workbuddy":
        assert "/* user comment */" in changed

    assert not restore_snapshots([snapshot for entry in entries for snapshot in entry.snapshots])
    assert config.read_text(encoding="utf-8") == original

    approved = writer.replacement_conflicts(installation)
    changed = original.replace("http://old.example/mcp", "http://changed.example/mcp")
    config.write_text(changed, encoding="utf-8")
    with pytest.raises(HostConfigConflict):
        writer.merge(replace(installation, replacements=approved))
    assert config.read_text(encoding="utf-8") == changed
