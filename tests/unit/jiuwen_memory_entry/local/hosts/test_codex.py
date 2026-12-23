"""Codex hook merge keeps other tools' entries and rolls back only ours."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import replace
from tomllib import loads as load_toml

import pytest

from jiuwen_memory_entry.local.hosts import HostInstall, codex
from jiuwen_memory_entry.local.hosts.codex import CodexHookWriter, CodexWriter

pytestmark = pytest.mark.unit

INSTALL = HostInstall(
    install_id="codex-1234567890ab",
    host="codex",
    connector_id="codex-1234567890ab",
    project="default",
)


def test_existing_hooks_preserved(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    path = tmp_path / "codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    events = (
        "UserPromptSubmit", "Stop", "PostToolUse", "SessionStart",
        "SessionEnd", "PreToolUse", "Notification", "SubagentStop",
    )
    existing = {
        "hooks": {
            event: [{"type": "command", "command": f"cc-status {index}"}]
            for index, event in enumerate(events)
        },
        "other": {"kept": True},
    }
    path.write_text(json.dumps(existing), encoding="utf-8")
    writer = CodexWriter()
    entries = writer.merge(INSTALL)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["other"] == {"kept": True}
    assert len(data["hooks"]["UserPromptSubmit"]) == 2
    for index, event in enumerate(data["hooks"]):
        if event in {"UserPromptSubmit", "Stop", "PostToolUse"}:
            continue
        assert data["hooks"][event][0]["command"].startswith("cc-status"), "entry lost"
    assert writer.verify(INSTALL)
    kept = writer.rollback(INSTALL, entries)
    assert kept == []
    after = json.loads(path.read_text(encoding="utf-8"))
    assert len(after["hooks"]["UserPromptSubmit"]) == 1
    assert after["hooks"]["UserPromptSubmit"][0]["command"].startswith("cc-status")
    assert not writer.verify(INSTALL)


def test_rollback_reports_user_modified_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    writer = CodexWriter()
    entries = writer.merge(INSTALL)
    path = tmp_path / "codex" / "hooks.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["hooks"]["Stop"][0]["command"] = "user edited this"
    path.write_text(json.dumps(data), encoding="utf-8")
    kept = writer.rollback(INSTALL, entries)
    assert kept, "edited entries must be reported as kept"
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after["hooks"]["Stop"][0]["command"] == "user edited this"


def test_no_empty_post_tool_use_hook_is_registered(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    CodexWriter().merge(INSTALL)
    data = json.loads((tmp_path / "codex" / "hooks.json").read_text(encoding="utf-8"))
    assert "PostToolUse" not in data["hooks"], "empty hook entries must not start a process"


def test_jiuwenswarm_verify_reads_the_written_config(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts.jiuwenswarm import JiuwenSwarmWriter

    config = tmp_path / "swarm.yaml"
    monkeypatch.setenv("JIUWEN_SWARM_CONFIG", str(config))
    writer = JiuwenSwarmWriter()
    install = HostInstall("swarm-1", "jiuwenswarm", "swarm-1", "default")
    writer.merge(install)
    assert writer.verify(install) is True
    config.write_text("memory: {}\n", encoding="utf-8")
    assert writer.verify(install) is False


def test_mcp_server_is_written_to_config_toml(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    writer = CodexWriter()
    writer.merge(INSTALL)
    config = tmp_path / "codex" / "config.toml"
    data = load_toml(config.read_text(encoding="utf-8"))
    server = data["mcp_servers"]["jiuwen-memory"]
    assert server["env"]["JIUWEN_MEMORY_INSTALL"] == INSTALL.install_id
    assert server["args"][:1] == ["-m"]
    assert writer.verify(INSTALL)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_mcp_config_merge_is_idempotent_and_preserves_other_servers(
    tmp_path, monkeypatch, encoding,
):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    config = tmp_path / "codex" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        '# existing server\n[mcp_servers.other]\ncommand = "other"\n', encoding=encoding,
    )
    writer = CodexWriter()
    writer.merge(INSTALL)
    writer.merge(INSTALL)
    text = config.read_text(encoding="utf-8")
    assert "# existing server" in text
    assert text.count("[mcp_servers.jiuwen-memory]") == 1
    data = load_toml(text)
    assert data["mcp_servers"]["other"]["command"] == "other"
    config.write_text(text, encoding=encoding)
    assert writer.verify(INSTALL)


def test_mcp_config_rollback_removes_only_our_section(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    config = tmp_path / "codex" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[mcp_servers.other]\ncommand = "other"\n', encoding="utf-8")
    writer = CodexWriter()
    entries = writer.merge(INSTALL)
    with config.open("a", encoding="utf-8") as handle:
        handle.write('\n[mcp_servers.later]\ncommand = "keep"\n')
    kept = writer.rollback(INSTALL, entries)
    assert kept == []
    data = load_toml(config.read_text(encoding="utf-8"))
    assert "jiuwen-memory" not in data.get("mcp_servers", {})
    assert data["mcp_servers"]["other"]["command"] == "other"
    assert data["mcp_servers"]["later"]["command"] == "keep"
    assert not writer.verify(INSTALL)


def test_removed_mcp_file_is_already_clean(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path))
    entry = CodexWriter.merge_mcp(INSTALL)
    entry.path.unlink()
    assert CodexWriter.rollback_mcp(INSTALL, [entry]) == []
    assert not entry.path.exists()


def test_mcp_config_escapes_windows_paths_and_install_ids(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    install = HostInstall(
        install_id='swarm-"quoted"',
        host="codex",
        connector_id="swarm-1",
        project="default",
        interpreter=r"C:\Users\a b\python.exe",
    )
    CodexWriter().merge(install)
    data = load_toml((tmp_path / "codex" / "config.toml").read_text(encoding="utf-8"))
    server = data["mcp_servers"]["jiuwen-memory"]
    assert server["command"] == r"C:\Users\a b\python.exe"
    assert server["env"]["JIUWEN_MEMORY_INSTALL"] == 'swarm-"quoted"'
    assert CodexWriter().verify(install)


def test_crlf_config_is_not_duplicated(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    config = tmp_path / "codex" / "config.toml"
    config.parent.mkdir(parents=True)
    writer = CodexWriter()
    legacy = writer.merge_mcp(INSTALL)
    original = (
        config.read_text(encoding="utf-8")
        .replace("[mcp_servers.jiuwen-memory]", '[mcp_servers."jiuwen-memory"]   # client tools')
        .replace("\n", "\r\n")
    )
    config.write_bytes(original.encode())
    updated = replace(INSTALL, memory_home=str(tmp_path / "service"))
    writer.merge_mcp(updated)
    writer.merge_mcp(updated)
    assert legacy.created_file
    text = config.read_text(encoding="utf-8")
    assert "# client tools" in text
    assert load_toml(text)["mcp_servers"]["jiuwen-memory"] == updated.mcp_server()
    data = load_toml(text)
    assert data["mcp_servers"]["jiuwen-memory"]["env"]["JIUWEN_MEMORY_INSTALL"] == (
        INSTALL.install_id
    )


def test_unparsable_hooks_file_is_never_overwritten(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    path = tmp_path / "codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    broken = '{"hooks": {"Stop": [{"command": "other-tool"}]}'
    path.write_text(broken, encoding="utf-8")
    writer = CodexWriter()
    with pytest.raises(ValueError, match="refusing to overwrite"):
        writer.merge(INSTALL)
    assert path.read_text(encoding="utf-8") == broken, "user hooks must stay untouched"
    assert not writer.verify(INSTALL)
    assert [entry.section for entry in writer.rollback(INSTALL, [])] == []


def test_hook_writer_verify_reports_false_on_a_broken_file(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    path = tmp_path / "codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"hooks":', encoding="utf-8")
    assert CodexHookWriter.verify(INSTALL) is False


def test_hook_refresh_runs_the_existing_commands_with_a_noop_payload(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    CodexHookWriter.merge(INSTALL)
    calls = []
    monkeypatch.setattr(codex.shutil, "which", lambda _name: None)

    def run(command, **kwargs):
        calls.append((command, kwargs["input"]))
        return SimpleNamespace(returncode=2)

    monkeypatch.setattr(codex.subprocess, "run", run)

    assert CodexHookWriter.verify_execution(INSTALL)
    assert [command[3] for command, _payload in calls] == ["UserPromptSubmit", "Stop"]
    assert {payload for _command, payload in calls} == {"{}"}


def test_hook_refresh_reports_false_when_the_existing_command_cannot_start(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    CodexHookWriter.merge(INSTALL)

    def missing(*_args, **_kwargs):
        raise FileNotFoundError("missing")

    monkeypatch.setattr(codex.subprocess, "run", missing)

    assert CodexHookWriter.verify_execution(INSTALL) is False


def test_hook_refresh_executes_the_command_as_argv(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    CodexHookWriter.merge(INSTALL)
    calls = []
    monkeypatch.setattr(codex.shutil, "which", lambda _name: None)

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(codex.subprocess, "run", run)

    assert CodexHookWriter.verify_execution(INSTALL)
    assert calls == [
        ["jiuwen-memory", "hook", "codex", event, "--install", INSTALL.install_id]
        for event in ("UserPromptSubmit", "Stop")
    ]


def test_hook_refresh_preserves_launcher_path_with_spaces(tmp_path, monkeypatch):
    launcher = tmp_path / "Program Files" / "jiuwen-memory"
    monkeypatch.setattr(codex.shutil, "which", lambda _name: str(launcher))

    args = codex._execution_args(INSTALL, "Stop")

    assert args[0] == str(launcher)
    assert args[-5:] == ["hook", "codex", "Stop", "--install", INSTALL.install_id]


def test_hook_refresh_wraps_windows_command_shim(monkeypatch):
    launcher = r"C:\Program Files\jiuwen-memory.cmd"
    monkeypatch.setattr(codex.os, "name", "nt")
    monkeypatch.setattr(codex.shutil, "which", lambda _name: launcher)
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")

    assert codex._execution_args(INSTALL, "Stop") == [
        r"C:\Windows\System32\cmd.exe",
        "/d",
        "/c",
        launcher,
        "hook",
        "codex",
        "Stop",
        "--install",
        INSTALL.install_id,
    ]


@pytest.mark.parametrize(
    "config_text",
    [
        '[mcp_servers."jiuwen-memory"]   # custom\ncommand = "custom"\n',
        'mcp_servers = {"jiuwen-memory" = {command = "my-tool"}}\n',
    ],
)
def test_foreign_named_server_is_preserved(tmp_path, monkeypatch, config_text):
    from jiuwen_memory_entry.local.hosts import HostConfigConflict

    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path))
    path = tmp_path / "config.toml"
    path.write_bytes(config_text.encode())
    with pytest.raises(HostConfigConflict):
        CodexWriter.merge_mcp(INSTALL)
    assert path.read_bytes() == config_text.encode()


def test_inline_server_table_keeps_other_entries(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path))
    path = tmp_path / "config.toml"
    path.write_text('mcp_servers = {other = {command = "keep"}} # note\n', encoding="utf-8")
    writer = CodexWriter()
    entry = writer.merge_mcp(INSTALL)
    assert writer.verify_mcp(INSTALL)
    assert writer.rollback_mcp(INSTALL, [entry]) == []
    assert load_toml(path.read_text()) == {"mcp_servers": {"other": {"command": "keep"}}}
    assert "# note" in path.read_text()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file mode bits")
def test_writes_keep_host_file_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path))
    path = tmp_path / "config.toml"
    path.write_text('model = "keep"\n', encoding="utf-8")
    path.chmod(0o600)
    writer = CodexWriter()
    entries = writer.merge(INSTALL)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "hooks.json").stat().st_mode) == 0o600
    writer.rollback(INSTALL, entries)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "nt", reason="Windows read-only file attribute")
def test_merge_read_only_config_leaves_no_temporary_file(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path))
    path = tmp_path / "config.toml"
    original = b'model = "keep"\n'
    path.write_bytes(original)
    path.chmod(stat.S_IREAD)
    try:
        with pytest.raises(PermissionError) as denied:
            CodexWriter().merge_mcp(INSTALL)
        assert denied.value.filename2 == str(path)
        assert path.read_bytes() == original
        assert set(tmp_path.iterdir()) <= {path, path.with_name("config.toml.lock")}
    finally:
        path.chmod(stat.S_IREAD | stat.S_IWRITE)
