"""Codex hook merge keeps other tools' entries and rolls back only ours."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import venv
from dataclasses import replace
from tomllib import loads as load_toml

import pytest

from jiuwen_memory_entry.local.hosts import HostConfigConflict, HostInstall
from jiuwen_memory_entry.local.hosts.codex import CodexHookWriter, CodexMcpWriter, CodexWriter

pytestmark = pytest.mark.unit

INSTALL = HostInstall(
    install_id="codex-1234567890ab",
    host="codex",
    connector_id="codex-1234567890ab",
    project="default",
)


@pytest.mark.parametrize("writer_type", [CodexWriter, CodexMcpWriter])
def test_rollback_removes_owned_server_while_preserving_copy(tmp_path, monkeypatch, writer_type):
    root = tmp_path / "codex"
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(root))
    writer = writer_type()
    entries = writer.merge(INSTALL)
    path = root / "config.toml"
    original = path.read_text(encoding="utf-8")
    copied = original.replace("mcp_servers.jiuwen-memory", "mcp_servers.custom")
    path.write_text(original + copied, encoding="utf-8")
    copy = load_toml(copied)["mcp_servers"]["custom"]

    kept = writer.rollback(INSTALL, entries)
    assert kept and all(entry.layer == "mcp" for entry in kept)
    assert load_toml(path.read_text(encoding="utf-8"))["mcp_servers"] == {"custom": copy}
    assert writer.rollback(INSTALL, kept) == kept
    assert load_toml(path.read_text(encoding="utf-8"))["mcp_servers"] == {"custom": copy}

    path.write_text('model = "keep"\n', encoding="utf-8")
    assert not writer.rollback(INSTALL, kept)
    assert path.read_text(encoding="utf-8") == 'model = "keep"\n'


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
    data["hooks"]["Stop"][0]["hooks"][0]["command"] = "user edited this"
    path.write_text(json.dumps(data), encoding="utf-8")
    kept = writer.rollback(INSTALL, entries)
    assert kept, "edited entries must be reported as kept"
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after["hooks"]["Stop"][0]["hooks"][0]["command"] == "user edited this"


@pytest.mark.skipif(os.name != "nt", reason="Windows hook execution")
@pytest.mark.parametrize("powershell", [True, False], ids=["powershell", "cmd"])
def test_windows_codex_executes_both_hooks(tmp_path, monkeypatch, powershell):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    if powershell:
        shell = shutil.which("pwsh.exe") or shutil.which("powershell.exe")
        if not shell:
            pytest.skip("PowerShell is unavailable")
    else:
        monkeypatch.setattr(
            "jiuwen_memory_entry.local.hosts.codex._windows_uses_powershell", lambda: False
        )
        shell = os.environ["COMSPEC"]
    runtime = tmp_path / "Alice's $runtime"
    venv.EnvBuilder(with_pip=False).create(runtime)
    # Exercise the generated command and stdin without contacting a running service.
    cli = runtime / "Lib/site-packages/jiuwen_memory_entry/local/cli.py"
    cli.parent.mkdir(parents=True)
    cli.write_text(
        "import json, sys\n"
        "print(json.dumps([sys.argv[1:], json.load(sys.stdin), sys.flags.safe_path]))\n",
        encoding="utf-8",
    )
    install = replace(
        INSTALL, install_id="codex-1234567890abcdef",
        interpreter=str(runtime / "Scripts/python.exe"),
        memory_home=str(tmp_path / "memory & $HOME's data\u2019s"),
    )
    CodexHookWriter.merge(install)
    hooks = json.loads((tmp_path / "codex/hooks.json").read_text(encoding="utf-8"))["hooks"]
    for event in ("UserPromptSubmit", "Stop"):
        command = hooks[event][0]["hooks"][0]["command"]
        invocation = (
            [shell, "-NoProfile", "-NonInteractive", "-Command", command]
            if powershell else f'"{shell}" /d /s /c "{command}"'
        )
        result = subprocess.run(
            invocation,
            input=b'{"session_id":"test"}', capture_output=True, timeout=10, check=False,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == [
            ["hook", "codex", event, "--install", install.install_id, "--non-blocking",
             "--home", install.memory_home],
            {"session_id": "test"}, True,
        ]
    assert len(CodexHookWriter.replacement_conflicts(install)) == 2


def test_packaged_codex_hooks_use_mcp_runtime_and_preserve_user_groups(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(
        "jiuwen_memory_entry.local.hosts.codex._windows_uses_powershell", lambda: True
    )
    install = replace(
        INSTALL, install_id="codex-1234567890abcdef",
        interpreter=str(tmp_path / "Program Files" / "workswarm.exe"),
        memory_home=str(tmp_path / "my memory"),
    )
    path = tmp_path / "hooks.json"
    user = {"hooks": [{"type": "command", "command": "my-tool"}]}
    path.write_text(json.dumps({"hooks": {"Stop": [user]}}), encoding="utf-8")
    entries = CodexHookWriter.merge(install)
    CodexHookWriter.merge(install)
    assert CodexHookWriter.verify(install)
    data = json.loads(path.read_text(encoding="utf-8"))
    other, managed = data["hooks"]["Stop"]
    assert other == user
    (hook,) = managed["hooks"]
    assert hook["type"] == "command"
    command = hook["command"]
    prefix = "& " if os.name == "nt" else ""
    assert command == (
        f"{prefix}'{install.interpreter}' -m jiuwen_memory_entry.local.cli "
        f"hook codex Stop --install {install.install_id} --non-blocking "
        f"--home '{install.memory_home}'"
    )
    assert len(CodexHookWriter.replacement_conflicts(replace(install, install_id=""))) == 2
    managed["hooks"].extend(user["hooks"])
    path.write_text(json.dumps(data), encoding="utf-8")
    current = replace(install, current_install_ids=(install.install_id,))
    assert CodexHookWriter.replacement_conflicts(current) == ()
    with pytest.raises(HostConfigConflict, match="the Stop memory hook was edited"):
        CodexHookWriter.merge(current)
    with pytest.raises(HostConfigConflict):
        CodexHookWriter.merge(install)
    assert not CodexHookWriter.verify(install)
    assert CodexHookWriter.rollback(install, entries) == [entries[1]]
    assert json.loads(path.read_text(encoding="utf-8"))["hooks"]["Stop"] == [user, managed]


@pytest.mark.skipif(os.name != "nt", reason="Windows shell migration")
def test_windows_codex_migrates_recorded_cmd_hooks_to_powershell(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path))
    selector = "jiuwen_memory_entry.local.hosts.codex._windows_uses_powershell"
    install = replace(INSTALL, install_id="codex-1234567890abcdef", memory_home=str(tmp_path))
    monkeypatch.setattr(selector, lambda: False)
    saved = tuple(CodexHookWriter.merge(install))
    assert all(entry.raw.startswith('"') for entry in saved)
    monkeypatch.setattr(selector, lambda: True)
    with pytest.raises(HostConfigConflict, match="was edited"):
        CodexHookWriter.merge(install)
    updated = CodexHookWriter.merge(replace(install, recorded_hooks=saved))
    assert len(updated) == 2 and all(entry.raw.startswith("& '") for entry in updated)
    assert CodexHookWriter.verify(install)


def test_mixed_hook_group_is_excluded_from_preview_and_protected_on_merge(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path))
    current = "codex-1234567890abcdef"
    install = replace(INSTALL, install_id=current, current_install_ids=(current,))
    old = "codex-0000000000000000"
    mixed = {"hooks": [
        {"type": "command", "command": f"jiuwen-memory hook codex Stop --install {current}"},
        {"type": "command", "command": f"jiuwen-memory hook codex Stop --install {old}"},
        {"type": "command", "command": "my-tool"},
    ]}
    separate = {"type": "command", "command": f"jiuwen-memory hook codex Stop --install {old}"}
    path = tmp_path / "hooks.json"
    original = json.dumps({"hooks": {"Stop": [mixed, separate]}}).encode()
    path.write_bytes(original)

    planned = CodexHookWriter.replacement_conflicts(install)
    (item,) = planned
    assert item.value == {"event": "Stop", "entry": separate, "install_id": old}
    assert path.read_bytes() == original
    with pytest.raises(HostConfigConflict, match="mixes memory and other hooks"):
        CodexHookWriter.merge(replace(install, replacements=planned))
    assert path.read_bytes() == original


def test_codex_hook_refuses_invalid_install_id(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path))
    with pytest.raises(HostConfigConflict):
        CodexHookWriter.merge(replace(INSTALL, install_id="bad & command"))
    assert not (tmp_path / "hooks.json").exists()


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


def test_mcp_rollback_keeps_entry_with_explicit_default_field(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    entry = CodexWriter.merge_mcp(INSTALL)
    config = entry.path
    text = config.read_text(encoding="utf-8")
    config.write_text(
        text.replace(
            "[mcp_servers.jiuwen-memory]",
            "[mcp_servers.jiuwen-memory]\nenabled = true",
            1,
        ),
        encoding="utf-8",
    )
    before = config.read_bytes()

    kept = CodexWriter.rollback_mcp(INSTALL, [entry])

    assert kept == [entry]
    assert config.read_bytes() == before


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
    CodexWriter.merge_mcp(install)
    data = load_toml((tmp_path / "codex" / "config.toml").read_text(encoding="utf-8"))
    server = data["mcp_servers"]["jiuwen-memory"]
    assert server["command"] == r"C:\Users\a b\python.exe"
    assert server["env"]["JIUWEN_MEMORY_INSTALL"] == 'swarm-"quoted"'
    assert CodexWriter.verify_mcp(install)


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


def test_hook_writer_verify_accepts_missing_file_only_when_hooks_are_off(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    off = replace(INSTALL, hooks_enabled=False)
    assert CodexHookWriter.verify(off) is True
    assert CodexHookWriter.verify(INSTALL) is False

    path = tmp_path / "codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"hooks":', encoding="utf-8")
    assert CodexHookWriter.verify(off) is False


@pytest.mark.parametrize(
    "config_text",
    [
        '[mcp_servers."jiuwen-memory"]   # custom\ncommand = "custom"\n',
        'mcp_servers = {"jiuwen-memory" = {command = "my-tool"}}\n',
    ],
)
def test_foreign_named_server_is_preserved(tmp_path, monkeypatch, config_text):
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
