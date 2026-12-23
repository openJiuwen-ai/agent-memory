"""``jiuwen-memory`` CLI skeleton: init and service lifecycle entry points."""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import argparse
import json
import os
import plistlib
import shlex
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import ConflictError, Scope
from jiuwen_memory_entry.local import cli
from jiuwen_memory_entry.local import discovery as discovery_module
from jiuwen_memory_entry.local import install as install_module
from jiuwen_memory_entry.local import scan as scan_module
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    STATE_INSTALLING,
    Installation,
    InstanceRef,
)
from jiuwen_memory_entry.local.scan import (
    SCAN_IGNORE_RESTORE_FAILED,
    SCAN_RUNTIME_SAVE_FAILED,
    ConnectOutcome,
    ProbeResult,
    ScanGrant,
    ScanReport,
    instance_key,
    load_scan_grant,
    save_scan_grant,
)
from jiuwen_memory_entry.local.sync.grant import SyncGrant, new_grant
from tests.unit.jiuwen_memory_entry.local.fixtures import connect_double, probe_programs

pytestmark = pytest.mark.unit

_HOST_HOMES = (
    ("JIUWEN_CODEX_HOME", "codex"),
    ("JIUWEN_DSH_HOME", "dsh"),
    ("JIUWEN_HERMES_HOME", "hermes"),
    ("JIUWEN_WORKBUDDY_HOME", "workbuddy"),
    ("JIUWEN_CODEBUDDY_HOME", "codebuddy"),
)


def test_service_status_uninitialized_points_to_init(tmp_path, capsys):
    home = MemoryHome(tmp_path / "home")
    home.run_dir.mkdir(parents=True)
    code = cli.main(["service", "status", "--home", str(home.root)])
    assert code == 1
    assert "run `jiuwen-memory init`" in capsys.readouterr().out


def test_init_creates_service_configuration(tmp_path):
    home = MemoryHome(tmp_path / "home")
    args = [
        "init",
        "--home",
        str(home.root),
        "--document-root",
        str(tmp_path / "docs"),
        "--org",
        "acme",
        "--space",
        "default",
    ]
    assert cli.main(args) == 0
    assert home.service_config.is_file()
    assert cli.main(args) == 1, "second init must refuse to overwrite"
    assert cli.main([*args, "--force"]) == 0


def test_parser_registers_future_subcommands():
    parser = cli._build_parser()
    args = parser.parse_args(["service", "stop", "--force"])
    assert args.command == "service" and args.action == "stop" and args.force is True


def test_stop_removes_a_stale_discovery_file_without_killing(tmp_path, monkeypatch):
    home = MemoryHome(tmp_path / "home")
    home.run_dir.mkdir(parents=True)
    home.discovery_file.write_text(
        json.dumps(
            {"pid": 999999, "port": 1, "protocol": 1, "instance_nonce": "old",
             "home": str(home.root), "started_at": 0.0}
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli.os, "kill", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("stale discovery must not be killed")
    ))
    assert cli._stop(home, force=True) == 0
    assert not home.discovery_file.exists()


def test_egress_text_lists_remote_components_only():
    text = install_module._egress_text(
        [
            {"component": "embedder.default", "destination": "https://e.example",
             "sends": ["query"]},
            {"component": "llm.default", "destination": "local", "sends": []},
        ]
    )
    assert "embedder.default -> https://e.example (query)" in text
    assert "llm.default" not in text


def test_egress_text_distinguishes_unavailable_from_no_outbound():
    assert "unavailable" in install_module._egress_text([])
    local_only = install_module._egress_text(
        [{"component": "llm.default", "destination": "local", "sends": []}]
    )
    assert "no component sends" in local_only


def test_egress_lookup_failure_is_silent(tmp_path, monkeypatch):
    class Broken:
        def __init__(self, discovery, token):
            pass

        @staticmethod
        def egress():
            raise RuntimeError("boom")

    monkeypatch.setattr(install_module, "ServiceClient", Broken)
    home = MemoryHome(tmp_path / "home")
    rows = install_module._egress_rows(home, None, "t", object())
    assert rows == []


def test_connect_confirm_allows_non_interactive_capture_off(monkeypatch):
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    confirm = cli._connect_confirm(SimpleNamespace(yes=False, capture="off"))
    assert confirm("anything") is True
    task = cli._connect_confirm(SimpleNamespace(yes=False, capture="task"))
    assert task("anything") is False
    forced = cli._connect_confirm(SimpleNamespace(yes=True, capture="task"))
    assert forced("anything") is True


def test_replacement_confirmation_requires_an_explicit_terminal_yes(monkeypatch):
    checked = SimpleNamespace(items=[
        SimpleNamespace(
            layer="mcp", action="replace", name="jiuwen-memory", path="/tmp/config.toml"
        ),
    ])
    args = SimpleNamespace(yes=False)
    _terminal(monkeypatch, ["yes"])
    assert cli._confirm_replacement(args, checked) is True
    _terminal(monkeypatch, ["n"])
    assert cli._confirm_replacement(args, checked) is False

    _terminal(monkeypatch, [])
    assert cli._confirm_replacement(SimpleNamespace(yes=True), checked) is False
    _no_terminal(monkeypatch)
    assert cli._confirm_replacement(args, checked) is False


@pytest.mark.parametrize("known_residual", [False, True])
def test_direct_connect_only_replaces_after_confirmation(
    tmp_path, monkeypatch, known_residual
):
    from jiuwen_memory_entry.local.hosts import ReplacementItem

    home = _initialized(tmp_path)
    entry = ReplacementItem(
        "mcp", "/tmp/config.toml", "jiuwen-memory", {"url": "http://old"}
    )
    checked = install_module.ReplacementCheck((entry,), known_residual=known_residual)
    calls = []
    monkeypatch.setattr(install_module, "replacement_check", lambda *a, **k: checked)
    monkeypatch.setattr(cli, "_confirm_replacement", lambda *_: not known_residual)

    def connect(_home, _host, **options):
        calls.append(options)
        return install_module.ConnectResult("codex-1", "complete")

    monkeypatch.setattr(cli, "connect", connect)
    args = argparse.Namespace(
        host="codex", home=str(home.root), capture=None, project=None, org=None, hooks=None,
        profile="", edition="", scope="", project_root="", yes=False,
    )

    assert cli._run_connect(args) == 0
    assert calls[0]["replacements"] == (entry,)


def test_direct_connect_does_not_replace_when_confirmation_is_declined(
    tmp_path, monkeypatch
):
    from jiuwen_memory_entry.local.hosts import ReplacementItem

    home = _initialized(tmp_path)
    entry = ReplacementItem(
        "mcp", "/tmp/config.toml", "jiuwen-memory", {"url": "http://old"}
    )
    checked = install_module.ReplacementCheck((entry,))
    monkeypatch.setattr(install_module, "replacement_check", lambda *a, **k: checked)
    monkeypatch.setattr(cli, "_confirm_replacement", lambda *_: False)
    monkeypatch.setattr(
        cli, "connect", lambda *a, **k: pytest.fail("replacement was not confirmed")
    )
    args = argparse.Namespace(
        host="codex", home=str(home.root), capture=None, project=None, org=None, hooks=None,
        profile="", edition="", scope="", project_root="", yes=False,
    )

    assert cli._run_connect(args) == 1


def test_connect_success_clears_only_the_requested_profile_dismissal(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    root = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(root))
    one = {"config_root": str(root.resolve()), "profile": "one"}
    other = {"config_root": str(root.resolve()), "profile": "other"}
    one_key, other_key = instance_key("hermes", one), instance_key("hermes", other)
    save_scan_grant(
        home,
        replace(ScanGrant(allowed=True), dismissed=(one_key, other_key)),
    )
    fake_connect, calls = connect_double(home, instance=one, install_id="hermes-1")
    monkeypatch.setattr(cli, "connect", fake_connect)

    assert cli._run_connect(_connect_args(home, profile="one")) == 0

    assert calls[0][1]["restore_scan"] is True
    stored = install_module._load_install(home, "hermes-1")
    assert stored is not None and stored.state == STATE_CONNECTED
    grant = load_scan_grant(home)
    assert grant.dismissed == (other_key,), "the other profile stays dismissed"
    assert grant.included == (one_key,), "the connected profile is restored"


def test_direct_connect_saves_host_home_for_restart_refresh(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(codex_home))
    instance = {"config_root": str(codex_home.resolve())}
    fake_connect, _calls = connect_double(
        home, instance=instance, install_id="codex-1",
    )
    monkeypatch.setattr(cli, "connect", fake_connect)

    assert cli._run_connect(_connect_args(home, host="codex")) == 0

    grant = load_scan_grant(home)
    assert grant.host_homes["JIUWEN_CODEX_HOME"] == str(codex_home.resolve())
    assert grant.allowed is False, "a directory hint does not grant scan permission"


@pytest.mark.parametrize("state", ["incomplete", "aborted"])
def test_connect_failure_keeps_the_dismissal(tmp_path, monkeypatch, state):
    home = _initialized(tmp_path)
    root = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(root))
    key = instance_key("hermes", {"config_root": str(root.resolve()), "profile": "one"})
    grant = replace(ScanGrant(allowed=True), dismissed=(key,))
    save_scan_grant(home, grant)
    monkeypatch.setattr(
        cli,
        "connect",
        lambda *_args, **_kwargs: install_module.ConnectResult("hermes-1", state),
    )

    assert cli._run_connect(_connect_args(home, profile="one")) == 1

    assert load_scan_grant(home) == grant, "a failed or cancelled CLI connect changes no scan state"


def test_connect_partial_reports_the_scan_state_failure(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setattr(
        cli,
        "connect",
        lambda *_args, **_kwargs: install_module.ConnectResult(
            "hermes-1", "partial", message="scan state failed",
            issue=SCAN_IGNORE_RESTORE_FAILED,
        ),
    )

    assert cli._run_connect(_connect_args(home)) == 1

    output = capsys.readouterr().out
    assert output.startswith("partial: install=hermes-1")
    assert "scan state failed" in output


def test_connect_does_not_preflight_ambiguous_live_records(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    monkeypatch.setattr(install_module, "replacement_check", lambda *a, **k: None)
    instance = InstanceRef("hermes", config_root=str(tmp_path / "hermes"))
    for install_id, created_at in (("hermes-old", 1.0), ("hermes-new", 2.0)):
        install_module._write_record(
            home,
            Installation(
                install_id=install_id,
                host="hermes",
                connector_id=install_id,
                actor=Scope(org="local", agent=install_id),
                project="default",
                state=install_module.STATE_INSTALLING,
                created_at=created_at,
                instance=instance,
            ),
        )
    seen: list[str | None] = []

    def fake_connect(_home, host, *, capture, **_kwargs):
        assert host == "hermes"
        seen.append(capture)
        return install_module.ConnectResult("hermes-new", "complete")

    monkeypatch.setattr(cli, "connect", fake_connect)
    args = argparse.Namespace(
        host="hermes",
        home=str(home.root),
        capture=None,
        project=None,
        org=None,
        hooks=None,
        profile="",
        edition="",
        scope="",
        project_root="",
        yes=True,
    )

    assert cli._run_connect(args) == 0
    assert seen == [None], "connect owns instance selection and policy inheritance"


def test_connect_dsh_expands_default_to_each_concrete_profile(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    _fake_host_homes(monkeypatch, tmp_path)
    seen = []
    monkeypatch.setattr(
        "jiuwen_memory_entry.local.hosts.dsh.profile_names", lambda: ("desktop", "web")
    )

    def fake_connect(_home, host, **options):
        seen.append((host, options["profile"]))
        return install_module.ConnectResult(
            f"{host}-{options['profile']}", "complete", options["profile"]
        )

    monkeypatch.setattr(cli, "connect", fake_connect)
    args = argparse.Namespace(
        host="dsh", home=str(home.root), capture=None, project=None, org=None, hooks=None,
        profile="", edition="", scope="", project_root="", yes=True,
    )

    assert cli._run_connect(args) == 0
    assert seen == [("dsh", "desktop"), ("dsh", "web")]
    assert args.profile == ""


def test_connect_dsh_without_profiles_does_not_connect(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    called = []
    monkeypatch.setattr("jiuwen_memory_entry.local.hosts.dsh.profile_names", lambda: ())
    monkeypatch.setattr(cli, "connect", lambda *args, **kwargs: called.append(True))
    args = argparse.Namespace(
        host="dsh", home=str(home.root), capture=None, project=None, org=None, hooks=None,
        profile="default", edition="", scope="", project_root="", yes=True,
    )

    assert cli._run_connect(args) == 1
    assert called == []


@pytest.mark.parametrize("field", ["dismissed", "manual"])
def test_connect_dsh_default_respects_existing_scan_decisions(tmp_path, monkeypatch, field):
    home = _initialized(tmp_path)
    root = tmp_path / "dsh"
    root.mkdir()
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(root))
    key = instance_key("dsh", {"config_root": str(root.resolve()), "profile": "desktop"})
    save_scan_grant(home, replace(ScanGrant(allowed=True), **{field: (key,)}))
    monkeypatch.setattr(
        "jiuwen_memory_entry.local.hosts.dsh.profile_names", lambda: ("desktop", "web")
    )
    seen = []

    def fake_connect(_home, host, **options):
        seen.append((host, options["profile"]))
        return install_module.ConnectResult(f"{host}-{options['profile']}", "complete")

    monkeypatch.setattr(cli, "connect", fake_connect)
    args = argparse.Namespace(
        host="dsh", home=str(home.root), capture=None, project=None, org=None, hooks=None,
        profile="default", edition="", scope="", project_root="", yes=True,
    )

    assert cli._run_connect(args) == 0
    assert seen == [("dsh", "web")]
    stored = load_scan_grant(home)
    assert getattr(stored, field) == (key,)
    assert stored.included == ()


def test_connect_dsh_explicit_profile_clears_existing_scan_decision(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    root = tmp_path / "dsh"
    root.mkdir()
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(root))
    key = instance_key("dsh", {"config_root": str(root.resolve()), "profile": "desktop"})
    save_scan_grant(home, ScanGrant(allowed=True, dismissed=(key,)))
    fake_connect, calls = connect_double(
        home,
        instance={"config_root": str(root.resolve()), "profile": "desktop"},
        install_id="dsh-desktop",
    )
    monkeypatch.setattr(cli, "connect", fake_connect)
    args = argparse.Namespace(
        host="dsh", home=str(home.root), capture=None, project=None, org=None, hooks=None,
        profile="desktop", edition="", scope="", project_root="", yes=True,
    )

    assert cli._run_connect(args) == 0
    assert calls[0][1]["restore_scan"] is True
    stored = load_scan_grant(home)
    assert stored.dismissed == ()
    assert stored.included == (key,)


def test_op_show_uses_the_authenticated_service(tmp_path, monkeypatch, capsys):
    home = MemoryHome(tmp_path / "home")
    (home.installs_dir / "other").mkdir(parents=True)
    (home.installs_dir / "other" / "token").write_text("other-token\n", encoding="utf-8")
    (home.installs_dir / "owner").mkdir(parents=True)
    (home.installs_dir / "owner" / "token").write_text("owner-token\n", encoding="utf-8")

    class Fake:
        def __init__(self, discovery, token):
            self.token = token

        def post(self, path, payload, **kwargs):
            if self.token != "owner-token":
                return 404, {"error": "NotFound"}
            return 200, {
                "local_op_id": "op-1", "status": "committed", "event_id": "event-1",
                "kernel_operation_id": "kernel-1", "task_id": "task-1",
                "binding_id": "binding-1", "refs": ["u1"],
            }

    monkeypatch.setattr(cli_module(), "ServiceClient", Fake)
    monkeypatch.setattr(
        discovery_module, "live_discovery", lambda _home: object()
    )
    args = type("A", (), {"action": "show", "local_op_id": "op-1",
                          "home": str(home.root), "install": None})
    assert cli_module()._run_op(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["local_op_id"] == "op-1"
    assert payload["event_id"] == "event-1"
    assert payload["kernel_operation_id"] == "kernel-1"
    assert payload["refs"] == ["u1"]


def test_op_show_accepts_a_status_only_response(tmp_path, monkeypatch, capsys):
    home = MemoryHome(tmp_path / "home")
    (home.installs_dir / "owner").mkdir(parents=True)
    (home.installs_dir / "owner" / "token").write_text("t\n", encoding="utf-8")

    class Fake:
        def __init__(self, discovery, token):
            pass

        @staticmethod
        def post(path, payload, **kwargs):
            return 200, {"local_op_id": "op-1", "status": "committed"}

    monkeypatch.setattr(cli_module(), "ServiceClient", Fake)
    monkeypatch.setattr(
        discovery_module, "live_discovery", lambda _home: object()
    )
    args = type("A", (), {"action": "show", "local_op_id": "op-1",
                          "home": str(home.root), "install": "owner"})
    assert cli_module()._run_op(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"local_op_id": "op-1", "status": "committed"}


def cli_module():
    return cli


def test_space_recovery_confirm_does_not_read_connect_args(monkeypatch):
    monkeypatch.setattr(cli_module().sys.stdin, "isatty", lambda: False)
    args = type("Args", (), {"yes": False})  # no capture attribute
    confirm = cli_module()._recover_confirm(args)
    assert confirm("anything") is False
    forced = cli_module()._recover_confirm(type("Args", (), {"yes": True})())
    assert forced("anything") is True


def _initialized(tmp_path) -> MemoryHome:
    home = MemoryHome(tmp_path / "home")
    init_home(home, document_root=tmp_path / "docs", model=ModelSettings())
    return home


def _connect_args(home, host="hermes", profile=""):
    argv = ["connect", host, "--home", str(home.root), "--yes"]
    if profile:
        argv += ["--profile", profile]
    return cli._build_parser().parse_args(argv)


def _terminal(monkeypatch, answers: list[str]) -> list[str]:
    """Pretend to be an interactive terminal; ``input`` answers from ``answers``, in order."""
    prompts: list[str] = []

    def answer(prompt: str = "") -> str:
        prompts.append(prompt)
        return answers.pop(0)

    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", answer)
    return prompts


def _no_terminal(monkeypatch) -> None:
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)


def _fake_host_homes(monkeypatch, tmp_path) -> None:
    """Keep the default locations listed by the CLI inside the fake user directory."""
    for variable, name in _HOST_HOMES:
        monkeypatch.setenv(variable, str(tmp_path / name))


def _probe(monkeypatch, *results: ProbeResult) -> list:
    """Replace ``probe_all``; returns every grant it was called with."""
    calls = []

    def probe_all(grant):
        calls.append(grant)
        return ScanReport(list(results), [], [])

    monkeypatch.setattr(scan_module, "probe_all", probe_all)
    return calls


def _record_connects(monkeypatch) -> list:
    """Replace ``connect_results``; returns ``(args, kwargs)`` of every call."""
    calls = []

    def connect_results(*args, **kwargs):
        calls.append((args, kwargs))
        return []

    monkeypatch.setattr(scan_module, "connect_results", connect_results)
    return calls


def _codex(tmp_path) -> ProbeResult:
    root = str(tmp_path / "codex")
    return ProbeResult(
        host="codex",
        instance={"config_root": root},
        evidence=(str(tmp_path / "codex" / "config.toml"),),
        memory_roots=(root,),
        importable=("fact", "session_turn"),
        state="found",
    )


def _record_install(home, result, state, *, mcp_check=""):
    install_id = f"{result.host}-{state}"
    install_module._write_record(
        home,
        Installation(
            install_id=install_id,
            host=result.host,
            connector_id=install_id,
            actor=Scope(org="local", agent=install_id),
            project="default",
            state=state,
            instance=InstanceRef(result.host, **result.instance),
            mcp_check=mcp_check,
        ),
    )
    return install_id


def _connected(key: str, install_id: str = "codex-1") -> ConnectOutcome:
    return ConnectOutcome(key, "codex", install_id, "complete", "connected codex")


def test_scan_non_interactive_without_yes_does_not_scan(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    _no_terminal(monkeypatch)
    calls = _probe(monkeypatch)
    connects = _record_connects(monkeypatch)

    assert cli.main(["scan", "--home", str(home.root)]) == 0

    output = capsys.readouterr().out
    assert "scan is not allowed" in output
    assert 'run "jiuwen-memory scan" in an interactive terminal' in output, (
        "the way to allow the scan is printed instead"
    )
    assert calls == [] and connects == [], "nothing may be looked at before the user allows it"
    assert not (home.root / "scan.json").exists(), "nobody confirming is not consent"


def test_scan_declined_consent_looks_at_nothing(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    _fake_host_homes(monkeypatch, tmp_path)
    calls = _probe(monkeypatch)
    connects = _record_connects(monkeypatch)
    prompts = _terminal(monkeypatch, ["n"])

    assert cli.main(["scan", "run", "--home", str(home.root)]) == 0

    output = capsys.readouterr().out
    assert prompts == ["allow scanning? [Y/n] "], "the grant is asked for once, default yes"
    assert str(tmp_path / "codex") in output and str(tmp_path / "codebuddy") in output, (
        "the locations that would be looked at are listed"
    )
    assert "in user directories only paths are checked" in output
    assert ("install registrations and product manifests" in output) == (sys.platform == "win32")
    assert "instances that appear later" in output
    assert calls == [] and connects == [], "a declined grant scans nothing"
    assert load_scan_grant(home) == ScanGrant()
    assert not (home.root / "scan.json").exists(), "a declined grant is not written down"


def test_scan_interactive_consent_defaults_to_yes(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    _fake_host_homes(monkeypatch, tmp_path)
    calls = _probe(monkeypatch)
    connects = _record_connects(monkeypatch)
    prompts = _terminal(monkeypatch, [""])

    assert cli.main(["scan", "run", "--home", str(home.root)]) == 0

    grant = load_scan_grant(home)
    assert grant.allowed is True and grant.auto_connect is True, (
        "auto-connect is granted together with the first scan"
    )
    assert grant.version == ScanGrant().version + 1
    assert calls == [grant], "the scan runs on the grant as it was just saved"
    assert connects == [] and prompts == ["allow scanning? [Y/n] "], "nothing found, nothing asked"


def test_scan_consent_lists_added_directories_and_depth(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    _fake_host_homes(monkeypatch, tmp_path)
    _probe(monkeypatch)
    projects = tmp_path / "projects"
    projects.mkdir()
    prompts = _terminal(monkeypatch, ["n"])

    assert cli.main(
        ["scan", "run", "--add-dir", str(projects), "--depth", "3", "--home", str(home.root)]
    ) == 0

    output = capsys.readouterr().out
    assert f"{projects.resolve()} (user-added)" in output
    assert "descended at most 3 levels" in output
    assert prompts == ["allow scanning? [Y/n] "]
    assert load_scan_grant(home) == ScanGrant(), "a declined grant saves no option either"


def test_scan_yes_grants_and_applies_options(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    _no_terminal(monkeypatch)
    calls = _probe(monkeypatch)
    connects = _record_connects(monkeypatch)
    projects = tmp_path / "projects"
    projects.mkdir()

    argv = [
        "scan", "--yes", "--add-dir", str(projects), "--depth", "2", "--home", str(home.root),
    ]
    assert cli.main(argv) == 0, "bare ``scan`` plus options means ``scan run``"

    grant = load_scan_grant(home)
    assert grant.allowed is True, "--yes stands for the user's consent"
    assert grant.extra_dirs == (str(projects.resolve()),), (
        "added directories are stored as real paths"
    )
    assert grant.depth == 2
    assert grant.version == ScanGrant().version + 1, "consent and options are one change"
    assert calls == [grant]
    assert connects == [], "nothing was found, so nothing was connected"

    assert cli.main(["scan", "run", "--remove-dir", str(projects), "--home", str(home.root)]) == 0

    grant = load_scan_grant(home)
    assert grant.extra_dirs == () and grant.depth == 2, "removing one directory keeps the rest"
    assert grant.version == ScanGrant().version + 2


def test_scan_rejects_a_depth_below_one():
    """``--depth 0`` is refused by the option validator; argparse turns it into exit 2."""
    with pytest.raises(argparse.ArgumentTypeError, match="at least 1"):
        cli._scan_depth("0")
    assert cli._scan_depth("2") == 2


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_service_install_anchors_relative_home_before_login(tmp_path, monkeypatch, platform):
    home = _initialized(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    context = SimpleNamespace(platform=platform, executable=sys.executable, stdin=sys.stdin)
    monkeypatch.setattr(cli, "sys", context)
    monkeypatch.setattr(cli.os, "getuid", lambda: 501, raising=False)
    monkeypatch.setattr(cli, "_out", lambda message: None)
    monkeypatch.setattr(cli, "_executable", lambda name: name)
    monkeypatch.setattr(cli.subprocess, "run", lambda *args, **kwargs: None)
    relative = MemoryHome(home.root.relative_to(tmp_path))
    assert cli.main(["service", "install", "--home", str(relative.root)]) == 0, (
        "login service setup failed"
    )
    if platform == "darwin":
        path = tmp_path / "Library/LaunchAgents/com.jiuwen.memory.plist"
        command = plistlib.loads(path.read_bytes())["ProgramArguments"]
        assert command[-1] == str(home.root), "launchd would use the login directory"
    else:
        path = tmp_path / ".config/systemd/user/jiuwen-memory.service"
        unit = path.read_text(encoding="utf-8")
        start = next(line for line in unit.splitlines() if line.startswith("ExecStart="))
        assert shlex.split(start.removeprefix("ExecStart="))[-1] == str(home.root), (
            "systemd lost the configured home"
        )


@pytest.mark.parametrize(("standalone", "background"), [(True, True), (True, False), (False, True)])
@pytest.mark.parametrize("frozen", [False, True])
def test_scan_changes_directory_only_in_background_process(
    tmp_path, monkeypatch, standalone, background, frozen,
):
    home = _initialized(tmp_path)
    host = tmp_path / "host"
    host.mkdir()
    monkeypatch.chdir(host)
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    if standalone:
        monkeypatch.setattr(cli, "__name__", "__main__")
    seen = []

    def record_directory(_home, _args):
        seen.append(Path.cwd())
        return 0

    monkeypatch.setattr(cli, "_scan_run", record_directory)
    argv = ["scan", "run", "--home", str(home.root)]
    if background:
        argv.append("--background")
    assert cli.main(argv) == 0, "scan dispatch failed"
    expected = home.root if standalone and background else host
    assert seen == [expected], "only the dedicated background scanner should leave the host"


def test_background_scan_uses_persisted_host_homes(tmp_path, monkeypatch):
    probe_programs(tmp_path, monkeypatch)
    home = _initialized(tmp_path)
    save_scan_grant(home, ScanGrant(allowed=True))
    user_home = tmp_path / "user"
    user_home.mkdir()
    custom = tmp_path / "custom-codex"
    custom.mkdir()
    (custom / "config.toml").write_text("[profile]\n", encoding="utf-8")
    for variable, _name in _HOST_HOMES:
        monkeypatch.setenv(variable, str(tmp_path / "absent" / variable))
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: user_home))
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(custom))
    _no_terminal(monkeypatch)
    connects = _record_connects(monkeypatch)

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

    grant = load_scan_grant(home)
    assert grant.host_homes["JIUWEN_CODEX_HOME"] == str(custom.resolve()), (
        "the interactive scan must persist the host directories it confirmed"
    )

    monkeypatch.delenv("JIUWEN_CODEX_HOME")
    assert cli.main(["scan", "run", "--background", "--home", str(home.root)]) == 0

    assert len(connects) == 2, "foreground and background scans must each connect the found client"
    _args, _kwargs = connects[-1]
    results = _args[1]
    codex = [result for result in results if result.host == "codex"]
    assert codex, "a later background scan must still probe the persisted host directory"
    assert any(
        Path(path).is_relative_to(custom.resolve()) for path in codex[0].evidence
    ), f"codex evidence must come from the persisted directory: {codex[0].evidence}"


def test_dry_run_does_not_persist_host_homes(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    _fake_host_homes(monkeypatch, tmp_path)
    save_scan_grant(home, ScanGrant(allowed=True))
    _probe(monkeypatch)
    _no_terminal(monkeypatch)
    before = (home.root / "scan.json").read_bytes()

    assert cli.main(["scan", "run", "--yes", "--dry-run", "--home", str(home.root)]) == 0

    assert (home.root / "scan.json").read_bytes() == before, "dry-run 不得写入宿主目录"


@pytest.mark.parametrize("variable", ["JIUWEN_CODEX_HOME", "CODEX_HOME"])
def test_host_homes_does_not_override_explicit_env(tmp_path, monkeypatch, variable):
    monkeypatch.delenv("JIUWEN_CODEX_HOME", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "native"))
    monkeypatch.setenv(variable, str(tmp_path / "explicit"))
    grant = ScanGrant(host_homes={"JIUWEN_CODEX_HOME": str(tmp_path / "persisted")})

    scan_module.apply_host_homes(grant)

    assert scan_module.capture_host_homes()["JIUWEN_CODEX_HOME"] == str(tmp_path / "explicit"), (
        "an explicitly set host home must not be overridden by the persisted one"
    )


def test_scan_background_without_grant_is_noop(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    calls = _probe(monkeypatch)
    connects = _record_connects(monkeypatch)

    assert cli.main(["scan", "run", "--background", "--home", str(home.root)]) == 0

    assert calls == [] and connects == []
    assert not (home.root / "scan.json").exists(), "a background run never grants the scan itself"
    assert "scan is not allowed" in capsys.readouterr().out


def test_scan_background_connects_every_candidate_unattended(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    save_scan_grant(home, ScanGrant(allowed=True))
    result = _codex(tmp_path)
    _probe(monkeypatch, result)
    prompts = _terminal(monkeypatch, [])
    connects = _record_connects(monkeypatch)

    assert cli.main(["scan", "run", "--background", "--home", str(home.root)]) == 0

    assert connects == [
        (
            (home, [result]),
            {
                "confirm": cli._auto_confirm,
                "background": True,
                "allow_known_residual_reuse": False,
                "check_replacements": True,
            },
        )
    ]
    assert prompts == [], "a background run asks nothing, not even about sync"


def test_scan_background_needs_confirmation_is_not_a_failure(
    tmp_path, monkeypatch, capsys
):
    home = _initialized(tmp_path)
    save_scan_grant(home, ScanGrant(allowed=True, auto_connect=True))
    result = _codex(tmp_path)
    _probe(monkeypatch, result)
    _no_terminal(monkeypatch)
    checked = SimpleNamespace(items=(), known_residual=True, token="a" * 64)
    monkeypatch.setattr(install_module, "replacement_check", lambda *a, **k: checked)
    monkeypatch.setattr(
        install_module,
        "connect",
        lambda *a, **k: pytest.fail("unconfirmed background scan must not connect"),
    )

    for _ in range(2):
        assert cli.main(["scan", "run", "--background", "--home", str(home.root)]) == 0
        assert "needs_confirmation: codex" in capsys.readouterr().out

    grant = load_scan_grant(home)
    assert not grant.failures and not grant.manual


@pytest.mark.parametrize(
    "extra_args", [["--yes"], []], ids=["explicit-yes", "without-terminal"],
)
def test_foreground_scan_needs_confirmation_is_not_success(
    tmp_path, monkeypatch, capsys, extra_args
):
    home = _initialized(tmp_path)
    save_scan_grant(home, ScanGrant(allowed=True, auto_connect=True))
    result = _codex(tmp_path)
    _probe(monkeypatch, result)
    _no_terminal(monkeypatch)
    checked = SimpleNamespace(items=(), known_residual=True, token="a" * 64)
    monkeypatch.setattr(install_module, "replacement_check", lambda *a, **k: checked)
    monkeypatch.setattr(
        install_module,
        "connect",
        lambda *a, **k: pytest.fail("unconfirmed foreground scan must not connect"),
    )

    assert cli.main([
        "scan", "run", *extra_args, "--home", str(home.root),
    ]) == 1

    assert "needs_confirmation: codex" in capsys.readouterr().out
    grant = load_scan_grant(home)
    assert not grant.failures and not grant.manual


def test_scan_background_with_auto_connect_off_only_lists(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    save_scan_grant(home, ScanGrant(allowed=True, auto_connect=False))
    _probe(monkeypatch, _codex(tmp_path))
    _terminal(monkeypatch, [])
    connects = _record_connects(monkeypatch)

    assert cli.main(["scan", "run", "--background", "--home", str(home.root)]) == 0

    assert connects == [], "with auto-connect off new instances are listed, not connected"
    output = capsys.readouterr().out
    assert "found: codex" in output
    assert "  connection: eligible" in output and "auto-connect is off" in output


def test_scan_yes_connects_candidates_without_a_terminal(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    save_scan_grant(home, ScanGrant(allowed=True))
    result = _codex(tmp_path)
    _probe(monkeypatch, result)
    _no_terminal(monkeypatch)
    connects = _record_connects(monkeypatch)

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

    ((args, kwargs),) = connects
    assert args == (home, [result])
    assert kwargs == {
        "confirm": cli._auto_confirm,
        "background": False,
        "allow_known_residual_reuse": False,
        "check_replacements": True,
    }, "without a terminal every candidate takes the default answer"


def test_scan_without_terminal_skips_candidates_that_need_confirmation(
    tmp_path, monkeypatch, capsys,
):
    home = _initialized(tmp_path)
    save_scan_grant(home, ScanGrant(allowed=True, auto_connect=True))
    result = replace(_codex(tmp_path), auto_connect_eligible=False)
    _probe(monkeypatch, result)
    _no_terminal(monkeypatch)
    connects = _record_connects(monkeypatch)

    assert cli.main(["scan", "run", "--home", str(home.root)]) == 0

    assert connects == [], "a non-interactive scan cannot confirm a manual launcher candidate"
    assert "explicit confirmation is required" in capsys.readouterr().out


def test_scan_yes_connects_manual_evidence_without_a_terminal(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    save_scan_grant(home, ScanGrant(allowed=True, auto_connect=True))
    result = replace(_codex(tmp_path), auto_connect_eligible=False)
    _probe(monkeypatch, result)
    _no_terminal(monkeypatch)
    connects = _record_connects(monkeypatch)

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

    ((args, _kwargs),) = connects
    assert args == (home, [result])


def test_scan_without_terminal_and_auto_connect_off_dismisses_nothing(
    tmp_path, monkeypatch, capsys
):
    home = _initialized(tmp_path)
    save_scan_grant(home, ScanGrant(allowed=True, auto_connect=False))
    _probe(monkeypatch, _codex(tmp_path))
    _no_terminal(monkeypatch)
    connects = _record_connects(monkeypatch)

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

    assert connects == [], "with auto-connect off nothing is connected unattended"
    assert load_scan_grant(home).dismissed == (), (
        "not being asked is not a dismissal: nothing is remembered against the instance"
    )
    assert "auto-connect is off: nothing was connected" in capsys.readouterr().out


def test_scan_with_auto_connect_off_connects_only_what_is_confirmed(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    save_scan_grant(home, ScanGrant(allowed=True, auto_connect=False))
    result = replace(_codex(tmp_path), auto_connect_eligible=False)
    _probe(monkeypatch, result)
    connects = _record_connects(monkeypatch)
    prompts = _terminal(monkeypatch, ["y"])

    assert cli.main(["scan", "run", "--home", str(home.root)]) == 0

    assert prompts == [f"connect codex config_root={tmp_path / 'codex'}? [y/N] "], (
        "with auto-connect off, no is the default but a yes still connects"
    )
    ((args, kwargs),) = connects
    assert args == (home, [result])
    assert callable(kwargs.pop("replace_confirm"))
    assert kwargs == {
        "confirm": cli._auto_confirm,
        "background": False,
        "allow_known_residual_reuse": True,
        "check_replacements": True,
    }


def test_scan_declined_instance_is_only_skipped_for_this_run(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    result = _codex(tmp_path)
    _probe(monkeypatch, result)
    prompts = _terminal(monkeypatch, ["n"])
    connects = _record_connects(monkeypatch)

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

    assert prompts == [f"connect codex config_root={tmp_path / 'codex'}? [Y/n] "], (
        "each found instance is offered once, default yes"
    )
    assert load_scan_grant(home).dismissed == (), "declining once is not a lasting dismissal"
    assert connects == [], "a declined instance is not connected"
    output = capsys.readouterr().out
    assert "not connected this time; automatic scans can connect it later" in output

    assert cli.main(["scan", "run", "--background", "--home", str(home.root)]) == 0

    assert connects == [
        (
            (home, [result]),
            {
                "confirm": cli._auto_confirm,
                "background": True,
                "allow_known_residual_reuse": False,
                "check_replacements": True,
            },
        )
    ], "the confirmed one-run-only semantics leave the instance to background auto-connect"


def test_scan_lists_active_shared_dsh_as_conflict_for_both_profiles(
    tmp_path, monkeypatch, capsys
):
    home = _initialized(tmp_path)
    root = tmp_path / "dsh"
    install_id = "dsh-shared"
    install_module._write_record(
        home,
        Installation(
            install_id=install_id,
            host="dsh",
            connector_id=install_id,
            actor=Scope(org="local", agent=install_id),
            project="default",
            state=STATE_CONNECTED,
            instance=InstanceRef("dsh", str(root), profile="default"),
            mcp_check="verified",
        ),
    )
    results = [
        ProbeResult(
            host="dsh",
            instance={"config_root": str(root), "profile": profile},
            evidence=(str(root / "profiles" / profile),),
            memory_roots=(),
            importable=(),
            state="found",
        )
        for profile in ("desktop", "web")
    ]
    save_scan_grant(home, replace(load_scan_grant(home), allowed=True))
    _probe(monkeypatch, *results)
    _no_terminal(monkeypatch)
    connects = _record_connects(monkeypatch)

    assert cli.main(["scan", "run", "--dry-run", "--home", str(home.root)]) == 0

    output = capsys.readouterr().out
    assert "scan: 2 instance(s) detected, 0 to connect, 2 only listed" in output
    assert output.count("found: dsh ") == 2
    assert output.count("  connection: conflict") == 2
    assert output.count(f"  install: {install_id}") == 2
    assert "profile=desktop" in output and "profile=web" in output
    assert connects == []


def test_scan_lists_connected_and_disconnected_clients_without_writing(
    tmp_path, monkeypatch, capsys
):
    home = _initialized(tmp_path)
    codex = _codex(tmp_path)
    hermes = ProbeResult(
        host="hermes",
        instance={"config_root": str(tmp_path / "hermes"), "profile": "default"},
        evidence=(str(tmp_path / "hermes" / "config.yaml"),),
        memory_roots=(str(tmp_path / "hermes"),),
        importable=("fact",),
        state="found",
    )
    install_id = _record_install(home, codex, STATE_CONNECTED, mcp_check="verified")
    _record_install(home, hermes, install_module.STATE_DISCONNECTED)
    hermes_key = instance_key("hermes", hermes.instance)
    save_scan_grant(
        home,
        replace(load_scan_grant(home), allowed=True, dismissed=(hermes_key,)),
    )
    _probe(monkeypatch, codex, hermes)
    _no_terminal(monkeypatch)
    connects = _record_connects(monkeypatch)
    before = (home.root / "scan.json").read_bytes()

    assert cli.main(["scan", "run", "--dry-run", "--home", str(home.root)]) == 0

    output = capsys.readouterr().out
    assert "scan: 2 instance(s) detected, 0 to connect, 2 only listed" in output
    assert f"found: codex config_root={tmp_path / 'codex'}" in output
    assert "  connection: connected" in output
    assert f"  install: {install_id}" in output
    assert "  install_status: connected" in output
    assert f"found: hermes profile=default config_root={tmp_path / 'hermes'}" in output
    assert "  connection: ignored" in output
    assert connects == [], "a scan preview changes neither connection state nor eligibility"
    assert (home.root / "scan.json").read_bytes() == before


def test_scan_explicitly_reconnects_excluded_instance(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    result = _codex(tmp_path)
    key = instance_key("codex", result.instance)
    _record_install(home, result, install_module.STATE_DISCONNECTED)
    save_scan_grant(home, replace(load_scan_grant(home), allowed=True, dismissed=(key,)))
    _probe(monkeypatch, result)
    prompts = _terminal(monkeypatch, ["y"])
    connects = _record_connects(monkeypatch)

    assert cli.main(["scan", "run", "--home", str(home.root)]) == 0

    label = f"codex config_root={tmp_path / 'codex'}"
    assert prompts == [f"connect {label}? [y/N] "]
    ((args, kwargs),) = connects
    assert args == (home, [result])
    assert callable(kwargs.pop("replace_confirm"))
    assert kwargs == {
        "confirm": cli._auto_confirm,
        "allow_excluded": True,
        "allow_known_residual_reuse": True,
        "check_replacements": True,
    }
    assert "  connection: ignored" in capsys.readouterr().out


def test_scan_prompts_to_retry_failed_restricted_instance(
    tmp_path, monkeypatch, capsys
):
    home = _initialized(tmp_path)
    result = _codex(tmp_path)
    key = instance_key("codex", result.instance)
    _record_install(
        home,
        result,
        STATE_INSTALLING,
        mcp_check="mcp_start_failed",
    )
    save_scan_grant(home, replace(load_scan_grant(home), allowed=True, dismissed=(key,)))
    _probe(monkeypatch, result)
    prompts = _terminal(monkeypatch, ["y"])
    connects = _record_connects(monkeypatch)

    assert cli.main(["scan", "run", "--home", str(home.root)]) == 0

    label = f"codex config_root={tmp_path / 'codex'}"
    assert prompts == [f"connect {label}? [y/N] "]
    ((args, kwargs),) = connects
    assert args == (home, [result])
    assert callable(kwargs.pop("replace_confirm"))
    assert kwargs == {
        "confirm": cli._auto_confirm,
        "allow_excluded": True,
        "allow_known_residual_reuse": True,
        "check_replacements": True,
    }
    output = capsys.readouterr().out
    assert "  connection: ignored" in output
    assert "  install_status: failed" in output
    assert "  install_issue: mcp_start_failed" in output


def test_scan_declining_excluded_instance_keeps_its_restriction(
    tmp_path, monkeypatch, capsys
):
    home = _initialized(tmp_path)
    result = _codex(tmp_path)
    key = instance_key("codex", result.instance)
    _record_install(home, result, install_module.STATE_DISCONNECTED)
    grant = replace(load_scan_grant(home), allowed=True, dismissed=(key,))
    save_scan_grant(home, grant)
    _probe(monkeypatch, result)
    prompts = _terminal(monkeypatch, ["n"])
    connects = _record_connects(monkeypatch)

    assert cli.main(["scan", "run", "--home", str(home.root)]) == 0

    assert prompts == [f"connect codex config_root={tmp_path / 'codex'}? [y/N] "]
    assert connects == []
    assert load_scan_grant(home) == grant
    assert "  connection: ignored" in capsys.readouterr().out


def test_scan_without_terminal_does_not_reconnect_excluded_instance(
    tmp_path, monkeypatch
):
    home = _initialized(tmp_path)
    result = _codex(tmp_path)
    key = instance_key("codex", result.instance)
    _record_install(home, result, install_module.STATE_DISCONNECTED)
    save_scan_grant(home, replace(load_scan_grant(home), allowed=True, dismissed=(key,)))
    _probe(monkeypatch, result)
    _no_terminal(monkeypatch)
    connects = _record_connects(monkeypatch)

    assert cli.main(["scan", "run", "--home", str(home.root)]) == 0

    assert connects == [], "automatic and unattended runs keep respecting the old decision"


def test_scan_dry_run_lists_without_connecting(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    root = str(tmp_path / "hermes")
    suspected = ProbeResult(
        host="hermes",
        instance={"config_root": root, "profile": "default"},
        evidence=(f"{root}/config.yaml",),
        memory_roots=(),
        importable=("fact", "profile"),
        state="suspected",
    )
    _probe(monkeypatch, _codex(tmp_path), suspected)
    _no_terminal(monkeypatch)
    connects = _record_connects(monkeypatch)

    argv = ["scan", "run", "--yes", "--dry-run", "--home", str(home.root)]
    assert cli.main(argv) == 0

    output = capsys.readouterr().out
    assert "scan: 2 instance(s) detected, 1 to connect, 1 only listed" in output
    assert "found: codex config_root=" in output
    assert f"  key: {instance_key('codex', {'config_root': str(tmp_path / 'codex')})}" in output
    assert f"  evidence: {tmp_path / 'codex' / 'config.toml'}" in output
    assert "  hooks: on by default" in output and "  importable: fact, session_turn" in output
    assert "suspected: hermes profile=default config_root=" in output
    assert "  hooks: off by default" in output
    assert connects == [], "a dry run lists only"


def test_scan_lists_registered_dsh_status_and_conflicts(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    root = str(tmp_path / "dsh")
    instance = {"config_root": root, "profile": "desktop"}
    result = ProbeResult(
        host="dsh",
        instance=instance,
        evidence=(str(tmp_path / "dsh/profiles/desktop/cordis.patch.yml"),),
        memory_roots=(root,),
        importable=("session_turn",),
        state="found",
    )
    _probe(monkeypatch, result)
    install_module._write_record(
        home,
        Installation(
            "dsh-connected", "dsh", "dsh-connected", Scope(org="local"),
            "default", state=STATE_CONNECTED, instance=InstanceRef("dsh", **instance),
        ),
    )

    assert cli.main(["scan", "run", "--yes", "--dry-run", "--home", str(home.root)]) == 0
    output = capsys.readouterr().out
    assert "scan: 1 instance(s) detected, 0 to connect, 1 only listed" in output
    assert "  connection: connected" in output
    assert "  action: none — already connected" in output

    install_module._write_record(
        home,
        Installation(
            "dsh-second", "dsh", "dsh-second", Scope(org="local"),
            "default", state=STATE_CONNECTED, instance=InstanceRef("dsh", **instance),
        ),
    )
    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0
    output = capsys.readouterr().out
    assert "  connection: conflict" in output
    assert "dsh-connected, dsh-second" in output


def test_scan_run_dry_run_leaves_grant_unchanged(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    save_scan_grant(home, ScanGrant(allowed=True))
    result = _codex(tmp_path)
    _probe(monkeypatch, result)
    _no_terminal(monkeypatch)
    _record_connects(monkeypatch)
    install_id = "codex-record"
    install_module._write_record(
        home,
        Installation(
            install_id=install_id,
            host="codex",
            connector_id=install_id,
            actor=Scope(org="local", agent="codex"),
            project="default",
            state=install_module.STATE_DISCONNECTED,
            profile="",
            edition="",
            instance=InstanceRef("codex", config_root=str(tmp_path / "codex")),
        ),
    )
    before = (home.root / "scan.json").read_bytes()

    assert cli.main(["scan", "run", "--yes", "--dry-run", "--home", str(home.root)]) == 0

    after = (home.root / "scan.json").read_bytes()
    assert after == before, "dry-run 不得改写 scan.json（含 dismissed）"


def test_dry_run_does_not_grant_scanning(tmp_path, monkeypatch):
    """同意只是这一次预览的临时授权：授权单仍保持未授权。"""
    home = _initialized(tmp_path)
    _fake_host_homes(monkeypatch, tmp_path)
    _probe(monkeypatch)
    _no_terminal(monkeypatch)

    assert cli.main(["scan", "run", "--yes", "--dry-run", "--home", str(home.root)]) == 0

    assert load_scan_grant(home).allowed is False, (
        "previewing must not persist the scan grant; auto_connect would then scan for real"
    )


def test_dry_run_does_not_persist_dirs_or_depth(tmp_path, monkeypatch):
    """已有授权时，预览的目录与深度也只在本次生效。"""
    home = _initialized(tmp_path)
    projects = tmp_path / "projects"
    projects.mkdir()
    save_scan_grant(home, ScanGrant(allowed=True))
    before = load_scan_grant(home)
    seen = _probe(monkeypatch)
    _no_terminal(monkeypatch)

    assert cli.main([
        "scan", "run", "--yes", "--dry-run",
        "--add-dir", str(projects), "--depth", "2", "--home", str(home.root),
    ]) == 0

    after = load_scan_grant(home)
    assert (after.extra_dirs, after.depth, after.version) == (
        before.extra_dirs, before.depth, before.version,
    ), "dry-run must not persist --add-dir / --depth"
    assert seen[0].extra_dirs == (str(projects),) and seen[0].depth == 2, (
        "the preview still scans the requested range"
    )


def test_scan_offers_sync_authorization_per_connected_install(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    result = _codex(tmp_path)
    _probe(monkeypatch, result)
    key = instance_key("codex", result.instance)
    monkeypatch.setattr(scan_module, "connect_results", lambda *_a, **_k: [_connected(key)])
    syncs = []

    def run_sync(namespace):
        syncs.append(namespace)
        return 0

    monkeypatch.setattr(cli, "_run_sync", run_sync)
    prompts = _terminal(monkeypatch, ["", "y", "n"])

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

    assert prompts == [
        f"connect codex config_root={tmp_path / 'codex'}? [Y/n] ",
        "authorize syncing codex's existing memory now? [y/N] ",
        "write codex's memory now? [y/N] ",
    ], "connecting defaults to yes, authorizing sync defaults to no, then a dry-run"
    grant, dry = syncs
    assert grant.sync_action == "grant"
    assert grant.host == "codex" and grant.install == "codex-1"
    assert grant.home == str(home.root)
    assert grant.dir == list(result.memory_roots)
    assert grant.types == "fact", "sessions are not offered by default"
    assert grant.sessions is False and grant.yes is False
    assert dry.sync_action == "run" and dry.dry_run is True, (
        "授权后先做本地 dry-run，再由用户决定是否真实写入"
    )


def test_scan_sync_run_namespace_matches_parser(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    result = _codex(tmp_path)
    key = instance_key("codex", result.instance)
    seen = []
    monkeypatch.setattr(cli, "_ask", lambda *args, **kwargs: True)
    monkeypatch.setattr(cli, "_run_sync", lambda namespace: seen.append(namespace) or 0)

    assert cli._scan_sync_prompts(home, [result], [_connected(key)]) is True

    run_ns = next(namespace for namespace in seen if namespace.sync_action == "run")
    expected = cli._build_parser().parse_args(
        ["sync", "run", "codex", "--install", "codex-1", "--home", str(home.root)]
    )
    missing = set(vars(expected)) - set(vars(run_ns))
    assert not missing, f"scan 构造的 sync run Namespace 缺少字段: {missing}"


def test_scan_sync_prompts_accepts_a_connect_whose_pending_state_failed(
    tmp_path, monkeypatch
):
    home = _initialized(tmp_path)
    result = _codex(tmp_path)
    key = instance_key("codex", result.instance)
    outcome = ConnectOutcome(
        key,
        "codex",
        "codex-1",
        "partial",
        "scan runtime state could not be saved",
        SCAN_RUNTIME_SAVE_FAILED,
    )
    seen = []
    monkeypatch.setattr(cli, "_ask", lambda *args, **kwargs: True)
    monkeypatch.setattr(cli, "_run_sync", lambda namespace: seen.append(namespace) or 0)

    assert cli._scan_sync_prompts(home, [result], [outcome]) is True
    assert any(namespace.sync_action == "grant" for namespace in seen)


def test_scan_declined_sync_authorization_leaves_the_install_waiting(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    result = _codex(tmp_path)
    _probe(monkeypatch, result)
    key = instance_key("codex", result.instance)
    monkeypatch.setattr(
        scan_module, "connect_results", lambda *_a, **_k: [_connected(key)]
    )
    syncs = []
    monkeypatch.setattr(cli, "_run_sync", lambda namespace: syncs.append(namespace) or 0)
    prompts = _terminal(monkeypatch, ["", "n"])

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

    assert len(prompts) == 2 and syncs == [], "a no to sync is final for this run"


def test_scan_does_not_offer_sync_for_an_instance_without_memory(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    root = str(tmp_path / "hermes")
    result = ProbeResult(
        host="hermes",
        instance={"config_root": root, "profile": "life"},
        evidence=(f"{root}/config.yaml",),
        memory_roots=(),
        importable=("fact", "profile"),
        state="found",
    )
    _probe(monkeypatch, result)
    key = instance_key("hermes", result.instance)
    monkeypatch.setattr(
        scan_module, "connect_results",
        lambda *_a, **_k: [ConnectOutcome(key, "hermes", "hermes-1", "complete")],
    )
    syncs = []
    monkeypatch.setattr(cli, "_run_sync", lambda namespace: syncs.append(namespace) or 0)
    prompts = _terminal(monkeypatch, [""])

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

    assert len(prompts) == 1 and syncs == [], "nothing to import means nothing to authorize"
    assert prompts[0].startswith("connect hermes profile=life "), "the only question is the connect"


def test_scan_reports_a_failed_connect(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    result = _codex(tmp_path)
    _probe(monkeypatch, result)
    key = instance_key("codex", result.instance)
    _no_terminal(monkeypatch)
    failed = ConnectOutcome(key, "dsh", "", "incomplete", "config is locked")
    monkeypatch.setattr(
        scan_module, "connect_results", lambda *_a, **_k: [_connected(key), failed]
    )

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 1

    output = capsys.readouterr().out
    assert "complete: codex install=codex-1 (connected codex)" in output
    assert "incomplete: dsh (config is locked)" in output


def test_scan_reports_what_was_not_scanned(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    report = ScanReport([], ["/projects: depth limit reached"], ["/projects/locked: denied"])
    monkeypatch.setattr(scan_module, "probe_all", lambda grant: report)
    _no_terminal(monkeypatch)

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

    output = capsys.readouterr().out
    assert "scan: 0 instance(s) detected, 0 to connect, 0 only listed" in output
    assert "not fully scanned: /projects: depth limit reached" in output
    assert "skipped: /projects/locked: denied" in output


def test_scan_commands_need_an_initialized_home(tmp_path, capsys):
    home = MemoryHome(tmp_path / "home")
    commands = (
        ["scan"],
        ["scan", "status"],
        ["scan", "include", "k"],
        ["scan", "auto-connect", "off"],
        ["scan", "revoke"],
    )
    for argv in commands:
        assert cli.main([*argv, "--home", str(home.root)]) == 1, argv
        assert "run `jiuwen-memory init`" in capsys.readouterr().out
    assert not home.root.exists(), "nothing is written into an uninitialized data directory"


def test_scan_status_lists_the_grant(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    _fake_host_homes(monkeypatch, tmp_path)
    key = instance_key("codex", {"config_root": "/homes/me/.codex"})
    grant = replace(
        ScanGrant(allowed=True, extra_dirs=(str(tmp_path / "projects"),)),
        dismissed=(key,),
        manual=("dsh|/homes/me/.dsh|desktop|||",),
        pending_sync=("codex-1",),
    )
    save_scan_grant(home, grant)

    assert cli.main(["scan", "status", "--home", str(home.root)]) == 0

    output = capsys.readouterr().out
    assert "scan: allowed (v1)" in output
    assert f"  {tmp_path / 'codebuddy'}" in output, "default locations are listed"
    assert f"{tmp_path / 'projects'} (user-added)" in output
    assert "depth: 4" in output and "auto-connect: on" in output
    assert f"dismissed: {key}" in output
    assert f"needs manual action: {load_scan_grant(home).manual[0]}" in output
    assert "waiting for sync authorization:" in output
    assert "  codex-1 (no install record)" in output


def test_scan_auto_connect_toggles_and_bumps_the_version(tmp_path, capsys):
    home = _initialized(tmp_path)

    assert cli.main(["scan", "auto-connect", "off", "--home", str(home.root)]) == 0

    grant = load_scan_grant(home)
    assert grant.auto_connect is False and grant.version == ScanGrant().version + 1
    assert "auto-connect: off" in capsys.readouterr().out
    assert cli.main(["scan", "auto-connect", "on", "--home", str(home.root)]) == 0
    assert load_scan_grant(home).auto_connect is True


def test_scan_include_restores_only_a_known_instance(tmp_path, capsys):
    home = _initialized(tmp_path)
    key = instance_key("codex", {"config_root": "/homes/me/.codex"})
    grant = replace(ScanGrant(allowed=True), dismissed=(key, "hermes|/homes/me/.hermes|work|||"))
    save_scan_grant(home, grant)

    assert cli.main(["scan", "include", "nope", "--home", str(home.root)]) == 1

    assert "not ignored: nope" in capsys.readouterr().err
    assert cli.main(["scan", "include", key, "--home", str(home.root)]) == 0
    stored = load_scan_grant(home)
    assert stored.dismissed == ("hermes|/homes/me/.hermes|work|||",), "only the named one is back"
    assert stored.version == grant.version + 1


def test_scan_launcher_binds_and_clears_one_instance(tmp_path, capsys):
    home = _initialized(tmp_path)
    key = instance_key("codex", {"config_root": str(tmp_path / "codex")})
    launcher = tmp_path / "bin" / "codex"
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o755)

    assert cli.main([
        "scan", "launcher", key, str(launcher), "--home", str(home.root),
    ]) == 0

    stored = load_scan_grant(home)
    assert stored.launcher_overrides == {key: str(launcher.absolute())}
    capsys.readouterr()

    assert cli.main([
        "scan", "launcher", "codex|relative||||", str(launcher), "--home", str(home.root),
    ]) == 2
    assert cli.main([
        "scan", "launcher", key, str(tmp_path / "not-codex"), "--home", str(home.root),
    ]) == 2
    assert cli.main(["scan", "launcher", key, "--clear", "--home", str(home.root)]) == 0
    assert load_scan_grant(home).launcher_overrides == {}


@pytest.mark.skipif(os.name != "posix", reason="POSIX paths may contain a pipe")
def test_scan_launcher_accepts_config_root_with_pipe(tmp_path):
    home = _initialized(tmp_path)
    root = tmp_path / "codex|work"
    root.mkdir()
    key = instance_key("codex", {"config_root": str(root.resolve())})
    launcher = tmp_path / "bin" / "codex"
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o755)

    assert cli.main([
        "scan", "launcher", key, str(launcher), "--home", str(home.root),
    ]) == 0

    assert load_scan_grant(home).launcher_overrides == {
        key: str(launcher.absolute()),
    }


def test_scan_launcher_rejects_workbuddy(tmp_path, capsys):
    home = _initialized(tmp_path)
    key = instance_key("workbuddy", {
        "config_root": str(tmp_path / "workbuddy"),
        "edition": "community",
        "scope": "user",
    })
    launcher = tmp_path / "bin" / "workbuddy.exe"
    launcher.parent.mkdir()
    launcher.write_bytes(b"")

    assert cli.main([
        "scan", "launcher", key, str(launcher), "--home", str(home.root),
    ]) == 2

    assert load_scan_grant(home).launcher_overrides == {}
    assert "not a valid absolute workbuddy executable" in capsys.readouterr().err


def test_scan_revoke_preserves_incompatible_grant(tmp_path, capsys):
    home = _initialized(tmp_path)
    path = home.root / "scan.json"
    text = '{"allowed": true, "extra_dirs": ["/legacy/project"]}\n'
    path.write_text(text, encoding="utf-8")

    assert cli.main(["scan", "revoke", "--home", str(home.root)]) == 0

    assert path.read_text(encoding="utf-8") == text
    assert "incompatible settings were left unchanged" in capsys.readouterr().out


def test_scan_auto_connect_requires_reauthorization_for_incompatible_grant(tmp_path, capsys):
    home = _initialized(tmp_path)
    path = home.root / "scan.json"
    text = '{"allowed": false, "extra_dirs": ["/legacy/project"]}\n'
    path.write_text(text, encoding="utf-8")

    assert cli.main(["scan", "auto-connect", "on", "--home", str(home.root)]) == 1

    assert path.read_text(encoding="utf-8") == text
    assert "incompatible format" in capsys.readouterr().err


def test_scan_status_explains_incompatible_grant(tmp_path, capsys):
    home = _initialized(tmp_path)
    path = home.root / "scan.json"
    path.write_text('{"allowed": true, "extra_dirs": ["/legacy/project"]}\n', encoding="utf-8")

    assert cli.main(["scan", "status", "--home", str(home.root)]) == 0

    output = capsys.readouterr().out
    assert "scan settings: incompatible format" in output
    assert 'jiuwen-memory scan --yes' in output


def test_background_scan_explains_incompatible_grant_without_rewriting(tmp_path, capsys):
    home = _initialized(tmp_path)
    path = home.root / "scan.json"
    text = '{"allowed": true, "extra_dirs": ["/legacy/project"]}\n'
    path.write_text(text, encoding="utf-8")

    assert cli.main(["scan", "run", "--background", "--home", str(home.root)]) == 0

    assert path.read_text(encoding="utf-8") == text
    output = capsys.readouterr().out
    assert "scan settings are incompatible" in output
    assert 'jiuwen-memory scan --yes' in output


def test_scan_explicit_authorization_replaces_incompatible_grant(tmp_path, monkeypatch):
    home = _initialized(tmp_path)
    path = home.root / "scan.json"
    path.write_text('{"allowed": true, "extra_dirs": ["/legacy/project"]}\n', encoding="utf-8")
    _probe(monkeypatch)
    _no_terminal(monkeypatch)

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

    stored = load_scan_grant(home)
    assert stored.allowed is True
    assert stored.as_dict()["schema_version"] == 2
    assert stored.extra_dirs == ()


def test_scan_revoke_stops_the_scan_and_keeps_the_rest(tmp_path):
    home = _initialized(tmp_path)
    key = instance_key("codex", {"config_root": "/homes/me/.codex"})
    grant = replace(
        ScanGrant(allowed=True, extra_dirs=(str(tmp_path / "projects"),)),
        dismissed=(key,),
        pending_sync=("codex-1",),
    )
    save_scan_grant(home, grant)
    install_id = "codex-1"
    install_module._write_record(
        home,
        Installation(
            install_id=install_id,
            host="codex",
            connector_id=install_id,
            actor=Scope(org="local", agent="a"),
            project="default",
            state=STATE_CONNECTED,
            sync={"grant_id": "g", "version": 1, "roots": ["/mem"], "types": ["fact"]},
            instance=InstanceRef("codex", config_root="/homes/me/.codex"),
        ),
    )
    record = home.installs_dir / install_id / "install.json"
    before = record.read_bytes()

    assert cli.main(["scan", "revoke", "--home", str(home.root)]) == 0

    stored = load_scan_grant(home)
    assert stored.allowed is False and stored.version == grant.version + 1
    assert stored.extra_dirs == grant.extra_dirs and stored.dismissed == (key,)
    assert stored.pending_sync == ("codex-1",), "revoking the scan decides no sync authorization"
    assert record.read_bytes() == before, "an existing install, sync grant included, is untouched"


def test_init_non_interactive_prints_scan_hint(tmp_path, monkeypatch, capsys):
    home = MemoryHome(tmp_path / "home")
    _no_terminal(monkeypatch)
    calls = _probe(monkeypatch)

    argv = ["init", "--home", str(home.root), "--document-root", str(tmp_path / "docs")]
    assert cli.main(argv) == 0

    output = capsys.readouterr().out
    assert "jiuwen-memory service start" in output
    assert 'run "jiuwen-memory scan" to find and connect local agents' in output
    assert calls == [], "init never scans on its own"
    assert not (home.root / "scan.json").exists()


def test_init_interactive_offers_the_scan(tmp_path, monkeypatch):
    home = MemoryHome(tmp_path / "home")
    _fake_host_homes(monkeypatch, tmp_path)
    calls = _probe(monkeypatch, _codex(tmp_path))
    connects = _record_connects(monkeypatch)
    prompts = _terminal(monkeypatch, [""])

    argv = ["init", "--home", str(home.root), "--document-root", str(tmp_path / "docs")]
    assert cli.main(argv) == 0

    assert home.service_config.is_file()
    assert prompts == ["allow scanning? [Y/n] "], "a successful init offers the scan grant"
    assert load_scan_grant(home).allowed is True and len(calls) == 1
    assert connects == [], "offline init may list candidates but must not connect"


def test_pending_sync_hint_precedes_other_commands(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    _fake_host_homes(monkeypatch, tmp_path)
    _terminal(monkeypatch, [])
    save_scan_grant(home, replace(ScanGrant(allowed=True), pending_sync=("codex-1", "dsh-2")))

    assert cli.main(["service", "status", "--home", str(home.root)]) == 1

    err = capsys.readouterr().err
    assert (
        '2 agent(s) connected by scan are waiting for sync authorization: '
        'run "jiuwen-memory scan status"'
    ) in err

    assert cli.main(["scan", "status", "--home", str(home.root)]) == 0

    captured = capsys.readouterr()
    assert captured.err == "", "scan itself does not repeat the reminder"
    assert "  codex-1 (no install record)" in captured.out
    assert "  dsh-2 (no install record)" in captured.out


def test_pending_sync_hint_needs_a_terminal_and_something_pending(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    save_scan_grant(home, replace(ScanGrant(allowed=True), pending_sync=("codex-1",)))
    _no_terminal(monkeypatch)

    assert cli.main(["service", "status", "--home", str(home.root)]) == 1

    assert capsys.readouterr().err == "", "the reminder is for a person at the terminal"
    _terminal(monkeypatch, [])
    save_scan_grant(home, ScanGrant(allowed=True))
    assert cli.main(["service", "status", "--home", str(home.root)]) == 1
    assert capsys.readouterr().err == "", "nothing pending means nothing to remind"


def test_pending_sync_hint_survives_an_unreadable_grant(tmp_path, monkeypatch, capsys):
    """The reminder is best-effort: a contended grant lock never fails the command."""
    home = _initialized(tmp_path)
    _terminal(monkeypatch, [])

    def refuse(_home):
        raise ConflictError(message="another process is updating the scan grant")

    monkeypatch.setattr(scan_module, "load_scan_grant", refuse)

    assert cli.main(["service", "status", "--home", str(home.root)]) == 1
    assert capsys.readouterr().err == "", "no reminder, and no failure of the command"


def test_sync_grant_stops_the_pending_sync_reminder(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    install_id = "codex-1"
    install_module._write_record(
        home,
        Installation(
            install_id=install_id,
            host="codex",
            connector_id=install_id,
            actor=Scope(org="local", agent="a"),
            project="default",
            state=STATE_CONNECTED,
            instance=InstanceRef("codex", config_root=str(tmp_path / "codex")),
        ),
    )
    save_scan_grant(home, replace(ScanGrant(allowed=True), pending_sync=(install_id,)))
    source = tmp_path / "codex" / "memories"
    source.mkdir(parents=True)

    argv = [
        "sync", "grant", "codex", "--install", install_id, "--dir", str(source), "--yes",
        "--home", str(home.root),
    ]
    assert cli.main(argv) == 0, capsys.readouterr().out

    assert load_scan_grant(home).pending_sync == (), "a granted install no longer waits"
    stored = install_module._load_install(home, install_id).sync
    assert SyncGrant.from_dict(stored).roots == (str(source.resolve()),)


def _connect_codex(home, tmp_path):
    install_id = "codex-1"
    source = tmp_path / "codex" / "memories"
    source.mkdir(parents=True)
    install_module._write_record(
        home,
        Installation(
            install_id=install_id,
            host="codex",
            connector_id=install_id,
            actor=Scope(org="local", agent="a"),
            project="default",
            state=STATE_CONNECTED,
            instance=InstanceRef("codex", config_root=str(tmp_path / "codex")),
        ),
    )
    (home.installs_dir / install_id / "token").write_text("token\n", encoding="utf-8")
    return install_id, source


def _codex_sync_install(tmp_path):
    """一个已授权 sync 的 Codex 安装，作为 `sync run` 的端到端前提。"""
    home = _initialized(tmp_path)
    install_id, source = _connect_codex(home, tmp_path)
    install_module.set_sync_grant(
        home, install_id, new_grant([str(source)], types={"fact"}, target_space="default"),
    )
    return home, install_id


def test_sync_run_does_not_start_a_stopped_service(tmp_path, monkeypatch, capsys):
    home, install_id = _codex_sync_install(tmp_path)
    monkeypatch.setattr(
        discovery_module, "_start_locked", lambda *_: pytest.fail("unexpected startup")
    )
    assert cli.main([
        "sync", "run", "codex", "--install", install_id, "--yes", "--home", str(home.root),
    ]) == 1
    assert "jiuwen-memory service start" in capsys.readouterr().err
    assert not home.discovery_file.exists()


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_sync_run_exits_nonzero_when_the_report_has_failures(tmp_path, monkeypatch, capsys, extra):
    """Issue #380: 报告里已有 failed 条目时，sync 不能以 0 退出。"""
    home, install_id = _codex_sync_install(tmp_path)
    posted = []

    class Fake:
        def __init__(self, discovery, token):
            pass

        @staticmethod
        def post(path, payload, **kwargs):
            posted.append(payload)
            return 200, {"failed": [["", "source scan: TypeError"]], "plan_id": ""}

    monkeypatch.setattr(cli, "ServiceClient", Fake)
    monkeypatch.setattr(cli, "ensure_service", lambda _home: object())
    argv = [
        "sync", "run", "codex", "--install", install_id, "--yes", *extra,
        "--home", str(home.root),
    ]
    assert cli.main(argv) == 1, "a sync report with failures must not exit 0"
    assert len(posted) == 1, "a failed preview must never be applied"
    assert json.loads(capsys.readouterr().out)["failed"] == [["", "source scan: TypeError"]]


def test_sync_apply_failure_after_a_successful_preview_exits_nonzero(
    tmp_path, monkeypatch, capsys
):
    """预览成功、实际执行失败时，最终报告的 failed 仍要变成非零退出码。"""
    home, install_id = _codex_sync_install(tmp_path)
    calls = []

    class Fake:
        def __init__(self, discovery, token):
            pass

        @staticmethod
        def post(path, payload, **kwargs):
            calls.append(payload)
            if path == "/local/sync/task":
                return 200, {"state": "partial", "result": {
                    "failed": [["codex:memories#0", "LLMTimeoutError"]], "plan_id": "",
                }}
            if payload.get("plan_id"):
                return 202, {"state": "queued", "task_id": payload["task_id"]}
            return 200, {"failed": [], "plan_id": "plan-1"}

    monkeypatch.setattr(cli, "ServiceClient", Fake)
    monkeypatch.setattr(cli, "ensure_service", lambda _home: object())
    argv = [
        "sync", "run", "codex", "--install", install_id, "--yes", "--home", str(home.root),
    ]
    assert cli.main(argv) == 1, "apply 阶段的 failed 也要让 sync 非零退出"
    assert [payload["dry_run"] for payload in calls[:2]] == [True, False], (
        "先只读预览、再带着 plan_id 执行"
    )
    assert calls[1]["plan_id"] == "plan-1"
    # 预览与最终报告都会打印，取最后一行：报告才是退出码的来源。
    report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert report["result"]["failed"] == [["codex:memories#0", "LLMTimeoutError"]]


@pytest.mark.parametrize("action, extra, expected", [
    ("run", ["--yes"], [("/local/sync", None), ("/local/sync", None),
                         ("/local/sync/task", None)]),
    ("run", ["--dry-run"], [("/local/sync", None)]),
    ("recheck", [], [("/local/sync/recover", 120.0)]),
    ("status", [], [("/local/sync/status", None)]),
])
def test_sync_request_timeout_by_operation(tmp_path, monkeypatch, action, extra, expected):
    home, install_id = _codex_sync_install(tmp_path)
    calls = []

    class Fake:
        def __init__(self, discovery, token):
            pass

        @staticmethod
        def post(path, _payload, *, timeout=None):
            calls.append((path, timeout))
            if path == "/local/sync/task":
                return 200, {"state": "completed", "result": {"failed": []}}
            if _payload.get("task_id"):
                return 202, {"state": "queued"}
            return 200, {"failed": [], "plan_id": "plan-1"}

    monkeypatch.setattr(cli, "ServiceClient", Fake)
    monkeypatch.setattr(cli, "live_discovery" if action == "status" else "ensure_service",
                        lambda _home: object())
    assert cli.main([
        "sync", action, "codex", "--install", install_id, *extra,
        "--home", str(home.root),
    ]) == 0
    assert calls == expected, "only recovery retains the longer timeout"


def test_sync_timeout_is_not_automatically_retried(tmp_path, monkeypatch, capsys):
    import io
    import urllib.request

    home, install_id = _codex_sync_install(tmp_path)
    found = discovery_module.Discovery(1, 12345, 1, "test", str(home.root), 0.0)
    calls = []
    submissions = []

    def urlopen(request, *, timeout):
        payload = json.loads(request.data)
        calls.append(timeout)
        if payload.get("dry_run"):
            response = io.BytesIO(b'{"failed": [], "plan_id": "plan-1"}')
            response.status = 200
            return response
        if request.full_url.endswith("/local/sync/task"):
            assert payload["task_id"] == submissions[0]["task_id"]
            response = io.BytesIO(b'{"state":"completed","result":{"added":1}}')
            response.status = 200
            return response
        submissions.append(payload)
        raise TimeoutError("timed out")

    monkeypatch.setattr(cli, "ensure_service", lambda _home: found)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert cli.main([
        "sync", "run", "codex", "--install", install_id, "--yes", "--home", str(home.root),
    ]) == 1
    assert calls == [10.0, 10.0], "a timeout must not resubmit a possibly executed write"
    error = capsys.readouterr().err
    assert "timed out after 10s" in error
    assert "sync task" in error and "may still be running" in error
    assert "unreachable" not in error
    assert len(submissions) == 1
    task_id = submissions[0]["task_id"]
    assert task_id in error
    assert cli.main([
        "sync", "task", "codex", task_id, "--install", install_id, "--home", str(home.root),
    ]) == 0
    assert len(submissions) == 1, "resume must query the original task without submitting a write"
    assert json.loads(capsys.readouterr().out)["result"]["added"] == 1


def test_scan_distinguishes_connection_from_unconfirmed_import(tmp_path, monkeypatch, capsys):
    home = _initialized(tmp_path)
    result = _codex(tmp_path)
    key = instance_key("codex", result.instance)
    _probe(monkeypatch, result)

    def connect(scan_home, chosen, **kwargs):
        assert chosen == [result]
        install_id, _ = _connect_codex(scan_home, tmp_path)
        return [_connected(key, install_id)]

    monkeypatch.setattr(scan_module, "connect_results", connect)
    monkeypatch.setattr(cli, "live_discovery", lambda _home: argparse.Namespace(port=0))
    monkeypatch.setattr(cli, "ensure_service", lambda _home: argparse.Namespace(port=0))
    monkeypatch.setattr(cli.ServiceClient, "egress", lambda client: [])
    _terminal(monkeypatch, ["", "y", "y", "y"])

    def post(_client, path, payload, *, timeout=None):
        if path == "/local/sync/task":
            return 200, {"state": "partial", "result": {
                "plan_id": "", "added": 1, "failed": [], "unconfirmed": 1,
            }}
        assert path == "/local/sync"
        if payload.get("task_id"):
            return 202, {"state": "queued"}
        return 200, {"plan_id": "p", "added": 1, "failed": [], "unconfirmed": 1}

    monkeypatch.setattr(cli.ServiceClient, "post", post)
    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 1
    captured = capsys.readouterr()
    assert "codex-1 connected and sync authorized" in captured.err
    assert "1 added, 0 updated, 1 unconfirmed" in captured.err
    assert "sync status" in captured.err and "sync recheck" in captured.err


@pytest.mark.parametrize("remaining", [0, 1])
def test_sync_applies_eligible_items_and_checks_final_unconfirmed_count(
    tmp_path, monkeypatch, capsys, remaining,
):
    home, install_id = _codex_sync_install(tmp_path)
    calls = []

    def post(_client, path, payload, *, timeout=None):
        if path == "/local/sync/task":
            return 200, {
                "state": "partial" if remaining else "completed",
                "result": {"plan_id": "", "added": 1, "failed": [], "unconfirmed": remaining},
            }
        assert path == "/local/sync"
        calls.append(payload)
        if payload["dry_run"]:
            return 200, {"plan_id": "p", "added": 1, "failed": [], "unconfirmed": 1}
        assert payload["plan_id"] == "p"
        return 202, {"state": "queued", "task_id": payload["task_id"]}

    monkeypatch.setattr(cli, "ensure_service", lambda _home: argparse.Namespace(port=0))
    monkeypatch.setattr(cli.ServiceClient, "post", post)
    argv = ["sync", "run", "codex", "--install", install_id, "--home", str(home.root)]
    assert cli.main([*argv, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["unconfirmed"] == 1
    assert cli.main([*argv, "--yes"]) == remaining
    assert [call["dry_run"] for call in calls] == [True, True, False]
    captured = capsys.readouterr()
    assert "connected and sync authorized" not in captured.err
    for command in ("status", "recheck"):
        hint = f'jiuwen-memory sync {command} codex --install {install_id} --home "{home.root}"'
        assert (hint in captured.err) is bool(remaining)
    reports = [json.loads(line) for line in captured.out.splitlines() if line.startswith("{")]
    preview, task = reports
    applied = task["result"]
    assert preview["unconfirmed"] == 1
    assert applied["added"] == 1 and applied["unconfirmed"] == remaining


@pytest.mark.parametrize("state,exit_code", [
    ("completed", 0), ("partial", 1), ("failed", 1), ("interrupted", 1),
])
def test_sync_task_resumes_polling_and_returns_terminal_exit_code(
    tmp_path, monkeypatch, capsys, state, exit_code,
):
    home, install_id = _codex_sync_install(tmp_path)
    replies = iter([
        {"state": "queued"},
        {"state": "running", "progress": {"completed": 90, "total": 100}},
        {"state": state, "result": {"added": 10}},
    ])
    calls = []

    def post(client, path, payload, **kwargs):
        calls.append((path, payload))
        assert path == "/local/sync/task", "resuming must never resubmit writes"
        return 200, next(replies)

    monkeypatch.setattr(cli, "ensure_service", lambda home: SimpleNamespace(port=0))
    monkeypatch.setattr(cli.ServiceClient, "post", post)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    assert cli.main([
        "sync", "task", "codex", "a" * 32, "--install", install_id, "--home", str(home.root),
    ]) == exit_code
    assert len(calls) == 3
    output = capsys.readouterr().out
    assert "90/100 sources processed" in output
    assert json.loads(output.splitlines()[-1])["state"] == state


def test_hook_probe_returns_the_explicit_acknowledgement(capsys):
    from jiuwen_memory_adapter.codex.hooks import HOOK_PROBE_OUTPUT

    assert cli.main([
        "hook", "codex", "UserPromptSubmit",
        "--install", "codex-1234567890ab", "--probe",
    ]) == 0
    assert capsys.readouterr().out.strip() == HOOK_PROBE_OUTPUT
