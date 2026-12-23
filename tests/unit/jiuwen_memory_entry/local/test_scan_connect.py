"""Scan-driven auto-connect: candidate filtering, batch connect and bookkeeping (F17 D16)."""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import builtins
import json
import os
import shlex
import shutil
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from jiuwen_memory.api import ConflictError, Scope
from jiuwen_memory_entry.local import cli
from jiuwen_memory_entry.local import install as install_module
from jiuwen_memory_entry.local import scan as scan_module
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    STATE_DISCONNECTED,
    STATE_INSTALLING,
    Installation,
    InstanceRef,
)
from jiuwen_memory_entry.local.portal_catalog import probe_target
from jiuwen_memory_entry.local.scan import (
    MANUAL_AFTER_FAILURES,
    SCAN_IGNORE_RESTORE_FAILED,
    SCAN_RUNTIME_SAVE_FAILED,
    ConnectOutcome,
    ProbeResult,
    ScanGrant,
    ScanReport,
    candidates,
    change_scan_grant,
    connect_results,
    default_locations,
    dismiss_instance,
    include_instance,
    instance_key,
    load_scan_grant,
    resolve_pending_sync,
    restore_after_connect,
    save_scan_grant,
    scan_ignore_snapshot,
)
from tests.unit.jiuwen_memory_entry.local.fixtures import connect_double

pytestmark = pytest.mark.unit


@pytest.fixture
def home(tmp_path) -> MemoryHome:
    """A data directory whose user already allowed the scan."""
    memory = MemoryHome(tmp_path / "memory")
    save_scan_grant(memory, ScanGrant(allowed=True))
    return memory


@pytest.fixture
def connect(monkeypatch) -> _Connect:
    """Stand-in for ``install.connect``: records every call, never starts a service."""
    fake = _Connect()
    monkeypatch.setattr(install_module, "connect", fake)
    return fake


class _Connect:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.script: list[object] = []

    def __call__(self, _home, host: str, **kwargs):
        self.calls.append((host, kwargs))
        answer = self.script.pop(0) if self.script else "complete"
        if isinstance(answer, Exception):
            raise answer
        return install_module.ConnectResult(
            install_id=f"{host}-{len(self.calls)}", state=answer, message=answer
        )


class _ReauthorizationRequired(ConflictError):
    code = "scan_grant_reauthorization_required"


def _found(
    host: str,
    instance: dict,
    *,
    memory_roots: tuple[str, ...] | None = None,
    importable: tuple[str, ...] | None = None,
) -> ProbeResult:
    root = instance.get("config_root", "")
    return ProbeResult(
        host=host,
        instance=instance,
        evidence=(f"{root}/config.toml",),
        memory_roots=(root,) if memory_roots is None else memory_roots,
        importable=("fact",) if importable is None else importable,
        state="found",
    )


def test_background_scan_does_not_auto_connect_application_evidence_only(
    home, monkeypatch,
):
    result = ProbeResult(
        host="codex",
        instance={"config_root": str(home.root.parent / "codex")},
        evidence=("/Applications/ChatGPT.app",),
        memory_roots=(),
        importable=(),
        state="found",
        auto_connect_eligible=False,
    )

    def unexpected(*_args, **_kwargs):
        raise AssertionError("application evidence alone must not auto-connect")

    monkeypatch.setattr(scan_module, "_connect_one", unexpected)

    (outcome,) = connect_results(home, [result], background=True)

    assert outcome.state == "skipped"
    assert outcome.message == "installation requires explicit confirmation"


def _report(*results: ProbeResult) -> ScanReport:
    return ScanReport(list(results), [], [])


def _record(home: MemoryHome, host: str, instance: dict, state: str) -> str:
    """Write an install record the way ``connect`` leaves it."""
    install_id = f"{host}-record"
    install_module._write_record(
        home,
        Installation(
            install_id=install_id,
            host=host,
            connector_id=install_id,
            actor=Scope(org="local", agent=host),
            project="default",
            state=state,
            profile=instance.get("profile", ""),
            edition=instance.get("edition", ""),
            instance=InstanceRef(host, **instance) if instance else None,
        ),
    )
    return install_id


def test_default_locations_are_listed_without_looking(tmp_path, monkeypatch):
    for variable, name in (
        ("JIUWEN_CODEX_HOME", "codex"),
        ("JIUWEN_DSH_HOME", "dsh"),
        ("JIUWEN_HERMES_HOME", "hermes"),
        ("JIUWEN_WORKBUDDY_HOME", "workbuddy"),
        ("JIUWEN_CODEBUDDY_HOME", "codebuddy"),
    ):
        monkeypatch.setenv(variable, str(tmp_path / name))

    def refuse(*_args, **_kwargs):
        raise AssertionError("the consent prompt looked at the filesystem")

    monkeypatch.setattr(builtins, "open", refuse)
    monkeypatch.setattr(Path, "open", refuse)
    monkeypatch.setattr(Path, "read_text", refuse)
    monkeypatch.setattr(Path, "stat", refuse)
    monkeypatch.setattr(Path, "is_dir", refuse)
    monkeypatch.setattr(os, "stat", refuse)
    monkeypatch.setattr(os, "lstat", refuse)

    expected = [tmp_path / name for name in ("codex", "dsh", "hermes", "workbuddy", "codebuddy")]
    assert default_locations() == expected, (
        "every default location, in host order, existing or not"
    )


def test_connected_instance_is_skipped(home, connect, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    install_id = _record(home, "codex", codex, STATE_CONNECTED)
    report = _report(_found("codex", codex))

    assert candidates(home, report, ScanGrant(allowed=True)) == [], (
        "an instance that is already connected is not a candidate"
    )
    (outcome,) = connect_results(home, report.results)
    assert (outcome.state, outcome.install_id) == ("skipped", install_id), (
        "connecting an already connected instance reports the existing install"
    )
    assert connect.calls == [], "connect must not run again for a connected instance"


def test_background_candidates_exclude_foreground_only_instances(home, tmp_path):
    foreground = replace(
        _found("codex", {"config_root": str(tmp_path / "manual-codex")}),
        auto_connect_eligible=False,
    )
    automatic = _found("hermes", {"config_root": str(tmp_path / "hermes")})
    report = _report(foreground, automatic)
    grant = ScanGrant(allowed=True)

    assert candidates(home, report, grant) == [foreground, automatic]
    assert candidates(home, report, grant, background=True) == [automatic]


def test_connected_instance_wins_over_an_old_exclusion(home, connect, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    install_id = _record(home, "codex", codex, STATE_CONNECTED)
    save_scan_grant(
        home,
        replace(
            load_scan_grant(home),
            dismissed=(instance_key("codex", codex),),
        ),
    )

    (outcome,) = connect_results(
        home, [_found("codex", codex)], allow_excluded=True
    )

    assert (outcome.state, outcome.install_id) == ("skipped", install_id)
    assert connect.calls == [], "a historical exclusion cannot cause a duplicate install"


def test_disconnected_instance_is_dismissed_and_not_reconnected(home, connect, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    key = instance_key("codex", codex)
    _record(home, "codex", codex, STATE_DISCONNECTED)
    grant = change_scan_grant(ScanGrant(), allowed=True)
    save_scan_grant(home, grant)
    report = _report(_found("codex", codex))

    assert candidates(home, report, grant) == [], "a disconnected instance is not a candidate"
    stored = load_scan_grant(home)
    assert stored.dismissed == (key,), "the user's disconnect is remembered as ignored"
    assert stored.version == grant.version + 1, "remembering it is an authorization change"
    assert candidates(home, report, stored) == [], "it stays ignored on later scans"
    (outcome,) = connect_results(home, report.results)
    assert outcome.state == "dismissed"
    assert connect.calls == [], "a disconnected instance must never be connected by a scan"


def test_candidates_without_persist_does_not_dismiss(home, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    key = instance_key("codex", codex)
    _record(home, "codex", codex, STATE_DISCONNECTED)
    grant = change_scan_grant(ScanGrant(), allowed=True)
    save_scan_grant(home, grant)
    report = _report(_found("codex", codex))

    assert candidates(home, report, grant, persist=False) == [], (
        "a dry run still filters out the disconnected instance"
    )
    unchanged = load_scan_grant(home)
    assert key not in unchanged.dismissed, "persist=False 不得写入 dismissed"
    assert unchanged.version == grant.version, "persist=False 不得推进版本"

    assert candidates(home, report, grant, persist=True) == []
    stored = load_scan_grant(home)
    assert key in stored.dismissed, "persist=True 时才记录 dismissed"
    assert stored.version == grant.version + 1


def test_dismissed_or_manual_instance_is_not_connected(home, connect, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    key = instance_key("codex", codex)
    save_scan_grant(
        home, replace(load_scan_grant(home), dismissed=(key,), manual=(key,))
    )
    report = _report(_found("codex", codex))

    assert candidates(home, report, load_scan_grant(home)) == []
    assert connect_results(home, report.results)[0].state == "dismissed"
    assert connect.calls == [], "an ignored instance is only listed, never connected"


def test_explicit_retry_keeps_exclusion_after_failure(home, connect, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    key = instance_key("codex", codex)
    _record(home, "codex", codex, STATE_DISCONNECTED)
    connect.script = ["incomplete"]

    (outcome,) = connect_results(
        home, [_found("codex", codex)], allow_excluded=True
    )

    assert outcome.state == "incomplete"
    assert load_scan_grant(home).dismissed == (key,), (
        "the retry protects the client before changing its install record"
    )
    assert candidates(home, _report(_found("codex", codex)), load_scan_grant(home)) == []


def test_explicit_retry_restores_auto_connect_only_after_success(
    home, monkeypatch, tmp_path
):
    codex = {"config_root": str(tmp_path / "codex")}
    key = instance_key("codex", codex)
    install_id = _record(home, "codex", codex, STATE_DISCONNECTED)
    save_scan_grant(home, replace(load_scan_grant(home), dismissed=(key,)))
    fake_connect, calls = connect_double(
        home,
        instance=codex,
        install_id=install_id,
        require_snapshot=True,
    )
    monkeypatch.setattr(install_module, "connect", fake_connect)

    (outcome,) = connect_results(
        home, [_found("codex", codex)], allow_excluded=True
    )

    assert outcome.state == "complete"
    assert calls[0][1]["reconnect_id"] == install_id
    assert calls[0][1]["restore_scan"] is True
    grant = load_scan_grant(home)
    assert key not in grant.dismissed and key in grant.included
    assert scan_module.classify_results(
        home, _report(_found("codex", codex)), grant
    )[0].state == "connected"


def test_explicit_retry_reports_partial_success_when_restriction_restore_fails(
    home, monkeypatch, tmp_path
):
    codex = {"config_root": str(tmp_path / "codex")}
    key = instance_key("codex", codex)
    _record(home, "codex", codex, STATE_DISCONNECTED)
    save_scan_grant(home, replace(load_scan_grant(home), dismissed=(key,)))
    fake_connect, calls = connect_double(
        home,
        instance=codex,
        install_id="codex-1",
        state="partial",
        require_snapshot=True,
    )
    monkeypatch.setattr(install_module, "connect", fake_connect)

    (outcome,) = connect_results(
        home, [_found("codex", codex)], allow_excluded=True
    )

    assert outcome.state == "partial"
    assert calls[0][1]["restore_scan"] is True
    grant = load_scan_grant(home)
    assert key in grant.dismissed, "the failed cleanup must remain visible"
    assert grant.pending_sync == ("codex-1",), "a live connection still awaits sync"


def test_explicit_retry_keeps_manual_restriction_when_cancelled(home, connect, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    key = instance_key("codex", codex)
    save_scan_grant(home, replace(load_scan_grant(home), manual=(key,)))
    connect.script = ["aborted"]

    (outcome,) = connect_results(
        home, [_found("codex", codex)], allow_excluded=True
    )

    assert outcome.state == "aborted"
    assert load_scan_grant(home).manual == (key,)
    assert candidates(home, _report(_found("codex", codex)), load_scan_grant(home)) == []


def test_explicit_retry_still_requires_the_scan_grant(
    tmp_path, connect,
):
    home = MemoryHome(tmp_path / "memory")
    _record(home, "codex", {"config_root": str(tmp_path / "codex")}, STATE_DISCONNECTED)

    (outcome,) = connect_results(
        home,
        [_found("codex", {"config_root": str(tmp_path / "codex")})],
        allow_excluded=True,
    )

    assert (outcome.state, outcome.message) == ("skipped", "scan is not allowed")
    assert connect.calls == []
    assert load_scan_grant(home) == ScanGrant()


def test_explicit_retry_stops_after_scan_is_revoked(home, monkeypatch, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    hermes = {"config_root": str(tmp_path / "hermes")}
    first, second = _found("codex", codex), _found("hermes", hermes)
    save_scan_grant(
        home,
        replace(
            load_scan_grant(home),
            allowed=True,
            dismissed=(
                instance_key("codex", codex),
                instance_key("hermes", hermes),
            ),
        ),
    )

    def revoke(_host, _options):
        save_scan_grant(
            home, change_scan_grant(load_scan_grant(home), allowed=False)
        )

    fake_connect, calls = connect_double(
        home,
        instance=codex,
        install_id="codex-1",
        during=revoke,
        require_snapshot=True,
    )
    monkeypatch.setattr(install_module, "connect", fake_connect)

    outcomes = connect_results(home, [first, second], allow_excluded=True)

    assert [host for host, _options in calls] == ["codex"], (
        "revoking scan permission stops the remaining retries"
    )
    assert outcomes[1].state == "skipped"


def test_interrupted_install_is_resumed(home, connect, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    _record(home, "codex", codex, STATE_INSTALLING)
    report = _report(_found("codex", codex))

    assert candidates(home, report, ScanGrant(allowed=True)) == report.results, (
        "an install an earlier scan left incomplete is still a candidate"
    )
    assert connect_results(home, report.results)[0].state == "complete"
    assert len(connect.calls) == 1, "connect resumes the incomplete install"


def test_other_instance_of_the_same_host_is_still_a_candidate(home, connect, tmp_path):
    hermes = tmp_path / "hermes"
    _record(home, "hermes", {"config_root": str(hermes), "profile": "default"}, STATE_CONNECTED)
    work = _found("hermes", {"config_root": str(hermes), "profile": "work"})
    report = _report(work)

    assert candidates(home, report, ScanGrant(allowed=True)) == [work], (
        "profiles are separate instances: one being connected says nothing about the other"
    )
    assert connect_results(home, report.results)[0].state == "complete"


def test_active_legacy_shared_dsh_install_is_conflict_for_both_profiles(
    home, connect, tmp_path
):
    home_dir = str(tmp_path / "dsh")
    install_id = _record(
        home,
        "dsh",
        {"config_root": home_dir, "profile": "default"},
        STATE_CONNECTED,
    )
    report = _report(
        _found("dsh", {"config_root": home_dir, "profile": "desktop"}),
        _found("dsh", {"config_root": home_dir, "profile": "web"}),
    )

    assert candidates(home, report, ScanGrant(allowed=True)) == []
    outcomes = connect_results(home, report.results)

    assert [outcome.state for outcome in outcomes] == ["conflict", "conflict"]
    assert all(install_id in outcome.message for outcome in outcomes)
    assert connect.calls == []


def test_legacy_shared_dsh_installing_record_cannot_resume(home, connect, tmp_path):
    root = str(tmp_path / "dsh")
    install_id = _record(
        home,
        "dsh",
        {"config_root": root, "profile": "default"},
        STATE_INSTALLING,
    )
    report = _report(
        _found("dsh", {"config_root": root, "profile": "desktop"}),
        _found("dsh", {"config_root": root, "profile": "web"}),
    )

    assert candidates(home, report, ScanGrant(allowed=True)) == []
    outcomes = connect_results(home, report.results)

    assert [(item.state, item.install_id) for item in outcomes] == [
        ("conflict", ""),
        ("conflict", ""),
    ]
    assert all(install_id in item.message for item in outcomes)
    assert connect.calls == []


def test_overlapping_dsh_records_are_reported_without_connecting(home, connect, tmp_path):
    root = str(tmp_path / "dsh")
    instance = {"config_root": root, "profile": "desktop"}
    ids = []
    for install_id in ("dsh-first", "dsh-second"):
        install_module._write_record(
            home,
            Installation(
                install_id=install_id,
                host="dsh",
                connector_id=install_id,
                actor=Scope(org="local", agent=install_id),
                project="default",
                state=STATE_CONNECTED,
                instance=InstanceRef("dsh", **instance),
            ),
        )
        ids.append(install_id)
    report = _report(_found("dsh", instance))

    assert candidates(home, report, ScanGrant(allowed=True)) == []
    (outcome,) = connect_results(home, report.results, selected=True)

    assert outcome.state == "conflict"
    assert set(outcome.message.split(": ", 1)[1].split(", ")) == set(ids)
    assert connect.calls == []


def test_dsh_disconnect_retained_record_can_be_reconnected(home, connect, tmp_path):
    instance = {"config_root": str(tmp_path / "dsh"), "profile": "desktop"}
    (home.installs_dir / "dsh-record").mkdir(parents=True)
    install_module._write_record(
        home,
        Installation(
            install_id="dsh-record",
            host="dsh",
            connector_id="dsh-record",
            actor=Scope(org="local", agent="dsh"),
            project="default",
            state=STATE_DISCONNECTED,
            instance=InstanceRef("dsh", **instance),
            entries=[{"path": str(tmp_path / "dsh/profiles/desktop/cordis.patch.yml")}],
        ),
    )

    (outcome,) = connect_results(
        home, _report(_found("dsh", instance)).results, selected=True
    )

    assert outcome.state == "complete"
    assert connect.calls[0][1]["reconnect_id"] == "dsh-record"


def test_scan_replacement_confirmation_is_scoped_to_each_instance(
    home, connect, monkeypatch, tmp_path
):
    from jiuwen_memory_entry.local.hosts import ReplacementItem

    entries = (
        ReplacementItem(
            "mcp",
            str(tmp_path / "config.toml"),
            "jiuwen-memory",
            {"url": "http://old"},
        ),
    )
    checked = install_module.ReplacementCheck(entries, token="a" * 64)
    monkeypatch.setattr(install_module, "replacement_check", lambda *a, **k: checked)
    results = [
        _found("codex", {"config_root": str(tmp_path / "one")}),
        _found("codex", {"config_root": str(tmp_path / "two")}),
    ]
    decisions = iter((False, True))

    outcomes = connect_results(
        home,
        results,
        check_replacements=True,
        replace_confirm=lambda _checked: next(decisions),
    )

    assert [outcome.state for outcome in outcomes] == ["skipped", "complete"]
    ((_host, options),) = connect.calls
    assert options["replacements"] == entries


def test_unconfirmed_replacement_stops_before_connect(home, connect, monkeypatch, tmp_path):
    from jiuwen_memory_entry.local.hosts import ReplacementItem

    entries = (
        ReplacementItem(
            "mcp",
            str(tmp_path / "config.toml"),
            "jiuwen-memory",
            {"url": "http://old"},
        ),
    )
    checked = install_module.ReplacementCheck(entries, token="b" * 64)
    monkeypatch.setattr(install_module, "replacement_check", lambda *a, **k: checked)

    (outcome,) = connect_results(
        home,
        [_found("codex", {"config_root": str(tmp_path / "only")})],
        check_replacements=True,
    )

    assert outcome.state == "needs_confirmation"
    assert outcome.confirmation == {
        "host": "codex",
        "target": probe_target("codex", {"config_root": str(tmp_path / "only")}),
        "items": [{
            "layer": "mcp",
            "path": str(tmp_path / "config.toml"),
            "name": "jiuwen-memory",
            "action": "replace",
        }],
        "replacement_token": "b" * 64,
    }
    assert connect.calls == []


@pytest.mark.parametrize("host", ["codex", "dsh"])
@pytest.mark.parametrize("known_residual", [False, True])
def test_background_auto_connect_prompts_without_counting_a_failure(
    home, connect, monkeypatch, tmp_path, host, known_residual
):
    from jiuwen_memory_entry.local.hosts import ReplacementItem

    instance = {"config_root": str(tmp_path / host)}
    if host == "dsh":
        instance["profile"] = "web"
    checked = install_module.ReplacementCheck(
        (
            ReplacementItem(
                "mcp",
                str(tmp_path / host / "config.toml"),
                "jiuwen-memory",
                {"url": "http://old"},
            ),
        ),
        known_residual=known_residual,
        token="c" * 64,
    )
    monkeypatch.setattr(install_module, "replacement_check", lambda *a, **k: checked)

    for _ in range(2):
        (outcome,) = connect_results(
            home,
            [_found(host, instance)],
            background=True,
            check_replacements=True,
        )

        assert outcome.state == "needs_confirmation"
        assert outcome.issue == "replacement_required"
        assert outcome.confirmation["target"] == probe_target(host, instance)
        assert outcome.confirmation["replacement_token"] == "c" * 64
    assert connect.calls == []
    grant = load_scan_grant(home)
    assert not grant.failures and not grant.manual


def test_explicit_connect_preserves_known_residual_shortcut(
    home, connect, monkeypatch, tmp_path
):
    from jiuwen_memory_entry.local.hosts import ReplacementItem

    instance = {"config_root": str(tmp_path / "codex")}
    checked = install_module.ReplacementCheck(
        (
            ReplacementItem(
                "mcp",
                str(tmp_path / "codex/config.toml"),
                "jiuwen-memory",
                {"url": "http://old"},
            ),
        ),
        known_residual=True,
        token="e" * 64,
    )
    monkeypatch.setattr(install_module, "replacement_check", lambda *a, **k: checked)

    (outcome,) = connect_results(
        home,
        [_found("codex", instance)],
        selected=True,
        allow_known_residual_reuse=True,
        check_replacements=True,
    )

    assert outcome.state == "complete"
    assert connect.calls[0][1]["replacements"] == checked.items


def test_multiple_disconnected_records_use_the_same_confirmation_flow(
    home, connect, monkeypatch, tmp_path
):
    root = tmp_path / "codex"
    root.mkdir()
    config = root / "config.toml"
    config.write_text(
        '[mcp_servers.jiuwen-memory]\nurl = "http://old.example/mcp"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(root))
    instance = {"config_root": str(root.resolve())}
    for install_id, created_at in (("codex-old", 1.0), ("codex-current", 2.0)):
        install_module._write_record(
            home,
            Installation(
                install_id,
                "codex",
                install_id,
                Scope(org="local", agent="codex"),
                "default",
                state=STATE_DISCONNECTED,
                instance=InstanceRef("codex", **instance),
                created_at=created_at,
            ),
        )
    result = _found("codex", instance)

    (first,) = connect_results(
        home, [result], selected=True, check_replacements=True
    )

    assert first.state == "needs_confirmation"
    assert first.issue == "replacement_required"
    assert connect.calls == []

    (confirmed,) = connect_results(
        home,
        [result],
        selected=True,
        check_replacements=True,
        replace_confirmed=True,
        replacement_token=first.confirmation["replacement_token"],
    )

    assert confirmed.state == "complete"
    assert connect.calls[0][1]["reconnect_id"] == "codex-current"
    assert [
        item.name for item in connect.calls[0][1]["replacements"]
    ] == ["jiuwen-memory"]


def test_current_connected_config_wins_over_old_disconnected_records(
    home, connect, monkeypatch, tmp_path
):
    root = tmp_path / "codex"
    root.mkdir()
    config = root / "config.toml"
    config.write_text(
        '[mcp_servers.jiuwen-memory]\nurl = "http://current.example/mcp"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(root))
    instance = {"config_root": str(root.resolve())}
    install_module._write_record(
        home,
        Installation(
            "codex-current",
            "codex",
            "codex-current",
            Scope(org="local", agent="codex"),
            "default",
            state=STATE_CONNECTED,
            instance=InstanceRef("codex", **instance),
            entries=[{
                "path": str(config),
                "section": "mcp_servers.jiuwen-memory",
                "layer": "mcp",
                "value": {
                    "install_id": "codex-current",
                    "entry": {"url": "http://current.example/mcp"},
                },
            }],
        ),
    )
    install_module._write_record(
        home,
        Installation(
            "codex-old",
            "codex",
            "codex-old",
            Scope(org="local", agent="codex"),
            "default",
            state=STATE_DISCONNECTED,
            instance=InstanceRef("codex", **instance),
        ),
    )

    (outcome,) = connect_results(
        home,
        [_found("codex", instance)],
        selected=True,
        check_replacements=True,
    )

    assert outcome.state == "complete"
    assert "replacements" not in connect.calls[0][1]


def test_selected_dsh_reconnect_clears_dismissed_after_success(home, monkeypatch, tmp_path):
    instance = {"config_root": str(tmp_path / "dsh"), "profile": "desktop"}
    install_id = _record(home, "dsh", instance, STATE_DISCONNECTED)
    dismiss_instance(home, "dsh", instance)
    key = instance_key("dsh", instance)
    assert load_scan_grant(home).dismissed == (key,)
    fake_connect, calls = connect_double(
        home, instance=instance, install_id=install_id, require_snapshot=True
    )
    monkeypatch.setattr(install_module, "connect", fake_connect)

    (outcome,) = connect_results(
        home, _report(_found("dsh", instance)).results, selected=True
    )

    assert outcome.state == "complete"
    assert calls[0][1]["reconnect_id"] == install_id
    assert calls[0][1]["restore_scan"] is True
    stored = load_scan_grant(home)
    assert stored.dismissed == ()
    assert stored.included == (key,)


def test_dsh_path_alias_matches_recorded_instance(tmp_path):
    from jiuwen_memory_entry.local.install import install_instance_ref

    if os.name == "nt":
        pytest.skip("symlink creation is privilege-dependent on Windows")
    real = tmp_path / "real-dsh"
    real.mkdir()
    alias = tmp_path / "alias-dsh"
    alias.symlink_to(real, target_is_directory=True)
    recorded = Installation(
        "dsh-record",
        "dsh",
        "dsh-record",
        Scope(org="local"),
        "default",
        instance=InstanceRef("dsh", str(real), profile="desktop"),
    )
    assert install_instance_ref(recorded).config_root == str(real.resolve())
    assert instance_key("dsh", {"config_root": str(alias), "profile": "desktop"}) == (
        instance_key("dsh", {"config_root": str(real), "profile": "desktop"})
    )


def test_legacy_dsh_scan_key_uses_the_normalized_instance(home, tmp_path):
    if os.name == "nt":
        pytest.skip("symlink creation is privilege-dependent on Windows")
    real = tmp_path / "real-dsh"
    real.mkdir()
    alias = tmp_path / "alias-dsh"
    alias.symlink_to(real, target_is_directory=True)
    canonical = instance_key("dsh", {"config_root": str(real), "profile": "desktop"})
    legacy = f"dsh|{alias}|desktop|||"
    data = ScanGrant(allowed=True).as_dict()
    data["dismissed"] = [legacy]
    (home.root / "scan.json").write_text(json.dumps(data), encoding="utf-8")

    result = _found("dsh", {"config_root": str(real), "profile": "desktop"})
    assert candidates(home, _report(result), load_scan_grant(home)) == []
    assert load_scan_grant(home).dismissed == (canonical,)

    assert include_instance(home, legacy)
    stored = load_scan_grant(home)
    assert stored.dismissed == ()
    assert stored.included == (canonical,)


def test_other_edition_of_the_same_host_is_still_a_candidate(home, connect, tmp_path):
    community = {"config_root": str(tmp_path / "workbuddy"), "edition": "community"}
    _record(home, "workbuddy", community, STATE_DISCONNECTED)
    enterprise = _found(
        "workbuddy", {"config_root": str(tmp_path / "codebuddy"), "edition": "enterprise"}
    )
    grant = ScanGrant(allowed=True)
    report = _report(enterprise)

    assert candidates(home, report, grant) == [enterprise], (
        "disconnecting one edition must not ignore the other"
    )
    assert load_scan_grant(home) == ScanGrant(allowed=True), (
        "nothing new was ignored, nothing was written"
    )


def test_only_found_instances_are_connected(home, connect, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    found = _found("codex", codex)
    suspected = replace(found, state="suspected")
    unavailable = replace(found, state="unavailable", reason="dsh command not found")
    report = _report(found, suspected, unavailable)
    grant = ScanGrant(allowed=True)

    assert candidates(home, report, grant) == [found], (
        "suspected and unavailable instances are listed, not connected"
    )
    outcomes = connect_results(home, report.results)
    assert [outcome.state for outcome in outcomes] == ["complete", "skipped", "unavailable"]
    assert outcomes[2].message == "dsh command not found"
    assert outcomes[1].install_id == "" and outcomes[2].install_id == ""
    assert len(connect.calls) == 1


def test_one_failure_does_not_block_others(home, connect, tmp_path):
    hermes = str(tmp_path / "hermes")
    results = [
        _found("hermes", {"config_root": hermes, "profile": profile}, memory_roots=())
        for profile in ("work", "life", "home")
    ]
    connect.script = ["complete", RuntimeError("config file is locked"), "complete"]

    outcomes = connect_results(home, results)

    assert [outcome.state for outcome in outcomes] == ["complete", "incomplete", "complete"], (
        "the second instance failing must not touch the first and the third"
    )
    assert "config file is locked" in outcomes[1].message, "the reason is kept for the report"
    assert [outcome.install_id for outcome in outcomes if outcome.state == "complete"] == [
        "hermes-1",
        "hermes-3",
    ]
    assert len(connect.calls) == 3, "every instance gets its own attempt"
    assert [outcome.key for outcome in outcomes] == [
        instance_key(result.host, result.instance) for result in results
    ]


def test_background_failures_move_to_manual_after_three(home, connect, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    key = instance_key("codex", codex)
    connect.script = ["incomplete", RuntimeError("busy"), "incomplete", "complete"]
    results = [_found("codex", codex)]

    connect_results(home, results, background=True)
    assert load_scan_grant(home).failures == {key: 1}, "the first failure is counted"

    connect_results(home, results, background=True)
    grant = load_scan_grant(home)
    assert (grant.failures, grant.manual) == ({key: 2}, ()), "two failures only count"

    connect_results(home, results, background=True)
    grant = load_scan_grant(home)
    assert grant.manual == (key,), f"{MANUAL_AFTER_FAILURES} failures in a row need manual action"
    assert key not in grant.failures, "the count is reset once manual action is needed"
    assert grant.version == ScanGrant().version, "runtime state never moves the version"

    (outcome,) = connect_results(home, results, background=True)
    assert outcome.state == "dismissed", "an instance needing manual action is not retried"
    assert len(connect.calls) == 3, "the fourth run did not call connect"


def test_background_instance_lock_contention_does_not_count_as_a_failure(
    home, connect, tmp_path, monkeypatch,
):
    def busy(*_args):
        raise ConflictError("client is already being updated")

    monkeypatch.setattr("jiuwen_memory_entry.local.scan.instance_lock", busy)
    result = _found("codex", {"config_root": str(tmp_path / "codex")})
    for _ in range(MANUAL_AFTER_FAILURES):
        (outcome,) = connect_results(home, [result], background=True)
        assert outcome.state == "skipped"
    assert connect.calls == []
    grant = load_scan_grant(home)
    assert grant.failures == {} and not grant.manual

    (outcome,) = connect_results(home, [result], selected=True)
    assert outcome.state == "incomplete"
    assert connect.calls == []


def test_dsh_outcome_lock_contention_is_reported_as_partial(
    home, monkeypatch, tmp_path
):
    instance = {"config_root": str(tmp_path / "dsh"), "profile": "desktop"}
    fake_connect, _calls = connect_double(home, instance=instance)
    monkeypatch.setattr(install_module, "connect", fake_connect)
    acquisitions = 0

    @contextmanager
    def lock_after_connect(_home, _key):
        nonlocal acquisitions
        acquisitions += 1
        if acquisitions == 2:
            raise ConflictError("client is already being updated")
        yield

    monkeypatch.setattr("jiuwen_memory_entry.local.scan.instance_lock", lock_after_connect)

    (outcome,) = connect_results(home, [_found("dsh", instance)])

    assert outcome.state == "partial"
    assert outcome.issue == "scan_runtime_save_failed"
    assert "another operation is updating this client" in outcome.message
    assert load_scan_grant(home).pending_sync == ()


def test_background_dsh_installing_failure_counts_until_manual(
    home, monkeypatch, tmp_path
):
    instance = {"config_root": str(tmp_path / "dsh"), "profile": "desktop"}
    key = instance_key("dsh", instance)
    install_id = "dsh-failing"
    calls = []

    def failing_connect(_home, host, **_options):
        calls.append(host)
        install = install_module._load_install(home, install_id)
        if install is None:
            install_module._write_record(
                home,
                Installation(
                    install_id=install_id,
                    host="dsh",
                    connector_id=install_id,
                    actor=Scope(org="local", agent=install_id),
                    project="default",
                    state=STATE_INSTALLING,
                    instance=InstanceRef("dsh", **instance),
                ),
            )
        return install_module.ConnectResult(
            install_id, "incomplete", message="invalid patch"
        )

    monkeypatch.setattr(install_module, "connect", failing_connect)
    report = [_found("dsh", instance)]

    connect_results(home, report, background=True)
    assert load_scan_grant(home).failures == {key: 1}
    connect_results(home, report, background=True)
    assert load_scan_grant(home).failures == {key: 2}
    connect_results(home, report, background=True)
    stored = load_scan_grant(home)
    assert stored.failures == {}
    assert stored.manual == (key,)

    (outcome,) = connect_results(home, report, background=True)
    assert outcome.state == "dismissed"
    assert calls == ["dsh", "dsh", "dsh"]


def test_background_dsh_failure_does_not_count_another_installing_install(
    home, monkeypatch, tmp_path
):
    instance = {"config_root": str(tmp_path / "dsh"), "profile": "desktop"}
    key = instance_key("dsh", instance)
    install_module._write_record(
        home,
        Installation(
            install_id="dsh-other",
            host="dsh",
            connector_id="dsh-other",
            actor=Scope(org="local", agent="dsh-other"),
            project="default",
            state=STATE_INSTALLING,
            instance=InstanceRef("dsh", **instance),
        ),
    )
    monkeypatch.setattr(
        install_module,
        "connect",
        lambda *_args, **_kwargs: install_module.ConnectResult(
            "dsh-attempt", "incomplete", message="invalid patch"
        ),
    )

    (outcome,) = connect_results(
        home, [_found("dsh", instance)], background=True
    )

    assert outcome.state == "incomplete"
    stored = load_scan_grant(home)
    assert stored.failures == {}
    assert key not in stored.manual


def test_interactive_failure_is_not_counted(home, connect, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    connect.script = ["incomplete"] * (MANUAL_AFTER_FAILURES + 1)
    results = [_found("codex", codex)]

    for _ in range(MANUAL_AFTER_FAILURES + 1):
        connect_results(home, results)

    grant = load_scan_grant(home)
    assert (grant.failures, grant.manual) == ({}, ()), (
        "only unattended runs give up on an instance; a user running the scan decides"
    )


def test_success_clears_the_failure_count(home, connect, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    key = instance_key("codex", codex)
    save_scan_grant(home, replace(ScanGrant(allowed=True), failures={key: 1}))
    connect.script = ["incomplete", "complete"]

    connect_results(home, [_found("codex", codex)], background=True)
    assert load_scan_grant(home).failures == {key: 2}, "a failure extends the streak"
    connect_results(home, [_found("codex", codex)], background=True)

    assert load_scan_grant(home).failures == {}, "a success ends the streak of failures"


def test_successful_connect_marks_pending_sync(home, connect, tmp_path):
    codex = _found(
        "codex", {"config_root": str(tmp_path / "codex")}, importable=("fact", "session_turn")
    )
    bare = _found(
        "hermes",
        {"config_root": str(tmp_path / "hermes"), "profile": "life"},
        memory_roots=(),
    )
    nothing = _found(
        "dsh", {"config_root": str(tmp_path / "dsh"), "profile": "web"}, importable=()
    )
    grant = change_scan_grant(ScanGrant(), allowed=True)
    save_scan_grant(home, grant)

    outcomes = connect_results(home, [codex, bare, nothing])

    assert [outcome.state for outcome in outcomes] == ["complete"] * 3, (
        "an instance without memory to import is connected all the same"
    )
    stored = load_scan_grant(home)
    assert stored.pending_sync == ("codex-1",), (
        "only an instance with memory roots and importable types waits for sync authorization"
    )
    assert stored.version == grant.version, "pending sync is runtime state"


def test_host_homes_update_does_not_fail_on_incompatible_grant(home, monkeypatch, tmp_path):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(codex_home))
    before = load_scan_grant(home)
    calls = []

    def reject(_home, grant, **_kwargs):
        calls.append(grant)
        raise _ReauthorizationRequired("incompatible scan grant")

    monkeypatch.setattr(scan_module, "save_scan_grant", reject)

    assert scan_module.persist_host_homes(home) is False
    assert len(calls) == 1
    assert load_scan_grant(home) == before


def test_reauth_error_with_other_scan_state_change_stays_partial(
    home, connect, monkeypatch, tmp_path,
):
    codex_home = tmp_path / "codex"
    result = _found("codex", {"config_root": str(codex_home)})
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(codex_home))
    calls = []

    def reject(_home, grant, **_kwargs):
        calls.append(grant)
        raise _ReauthorizationRequired("incompatible scan grant")

    monkeypatch.setattr(scan_module, "save_scan_grant", reject)

    (outcome,) = connect_results(home, [result])

    assert outcome.state == "partial"
    assert outcome.issue == SCAN_RUNTIME_SAVE_FAILED
    assert len(calls) == 1
    assert load_scan_grant(home).pending_sync == ()


def test_other_scan_grant_conflict_is_not_swallowed(home, connect, monkeypatch, tmp_path):
    codex_home = tmp_path / "codex"
    result = _found("codex", {"config_root": str(codex_home)})
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(codex_home))
    calls = []

    def reject(_home, grant, **_kwargs):
        calls.append(grant)
        raise ConflictError("scan state is busy")

    monkeypatch.setattr(scan_module, "save_scan_grant", reject)

    (outcome,) = connect_results(home, [result])

    assert outcome.state == "partial"
    assert outcome.issue == SCAN_RUNTIME_SAVE_FAILED
    assert "scan state is busy" in outcome.message
    assert len(calls) == 1


def test_pending_sync_is_not_duplicated(home, connect, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    save_scan_grant(home, replace(ScanGrant(allowed=True), pending_sync=("codex-1",)))

    connect_results(home, [_found("codex", codex)])

    assert load_scan_grant(home).pending_sync == ("codex-1",), "an install is listed only once"


def test_connect_results_stops_after_revoke(home, monkeypatch, tmp_path):
    first = _found("codex", {"config_root": str(tmp_path / "codex")})
    second = _found(
        "hermes", {"config_root": str(tmp_path / "hermes"), "profile": "life"}
    )
    connected: list[str] = []

    def fake_connect(_home, host, **_kwargs):
        connected.append(host)
        save_scan_grant(home, change_scan_grant(load_scan_grant(home), allowed=False))
        return install_module.ConnectResult(install_id=f"{host}-1", state="complete")

    monkeypatch.setattr(install_module, "connect", fake_connect)

    outcomes = connect_results(home, [first, second])

    assert connected == ["codex"], "第一项连接时撤权，第二项不得再连接"
    assert outcomes[1].state == "skipped", "撤权后的实例标记为 skipped"


def _sync_prompt_case(tmp_path):
    instance = {"config_root": str(tmp_path / "host")}
    chosen = [
        _found(
            "fake",
            instance,
            memory_roots=(str(tmp_path / "mem"),),
            importable=("fact",),
        )
    ]
    outcome = ConnectOutcome(
        key=instance_key("fake", instance),
        host="fake",
        install_id="fake-1",
        state="complete",
    )
    return chosen, outcome


def test_scan_sync_prompt_runs_dry_run_then_asks(monkeypatch, home, tmp_path):
    chosen, outcome = _sync_prompt_case(tmp_path)
    calls: list[tuple] = []
    answers = iter([True, True])

    def fake_ask(text, prompt, *, default):
        calls.append(("ask", prompt))
        return next(answers)

    def fake_run_sync(args):
        calls.append(("sync", args.sync_action, getattr(args, "dry_run", None)))
        return 0

    monkeypatch.setattr(cli, "_ask", fake_ask)
    monkeypatch.setattr(cli, "_run_sync", fake_run_sync)

    assert cli._scan_sync_prompts(home, chosen, [outcome]) is True
    assert calls == [
        ("ask", "authorize syncing fake's existing memory now?"),
        ("sync", "grant", None),
        ("sync", "run", True),
        ("ask", "write fake's memory now?"),
        ("sync", "run", False),
    ], f"顺序必须是 grant → dry-run → 确认 → run: {calls}"


def test_scan_sync_prompt_skips_real_run_when_confirmation_is_declined(
    monkeypatch, home, tmp_path
):
    chosen, outcome = _sync_prompt_case(tmp_path)
    calls: list[tuple] = []
    answers = iter([True, False])

    def fake_ask(text, prompt, *, default):
        calls.append(("ask", prompt))
        return next(answers)

    def fake_run_sync(args):
        calls.append(("sync", args.sync_action, getattr(args, "dry_run", None)))
        return 0

    monkeypatch.setattr(cli, "_ask", fake_ask)
    monkeypatch.setattr(cli, "_run_sync", fake_run_sync)

    assert cli._scan_sync_prompts(home, chosen, [outcome]) is True, "授权保留，扫描算成功"
    assert ("sync", "run", False) not in calls, "拒绝写入时不得执行真实 run"


def test_resolve_pending_sync(home):
    save_scan_grant(home, replace(ScanGrant(allowed=True), pending_sync=("codex-1", "dsh-2")))

    resolve_pending_sync(home, "codex-1")

    assert load_scan_grant(home).pending_sync == ("dsh-2",)
    resolve_pending_sync(home, "dsh-2")
    resolve_pending_sync(home, "unknown")
    assert load_scan_grant(home).pending_sync == (), (
        "the last one goes, an unknown id changes nothing"
    )


def test_include_overrides_an_earlier_disconnect(home, connect, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    key = instance_key("codex", codex)
    _record(home, "codex", codex, STATE_DISCONNECTED)
    grant = load_scan_grant(home)
    report = _report(_found("codex", codex))
    assert candidates(home, report, grant) == []

    include_instance(home, key)

    stored = load_scan_grant(home)
    assert candidates(home, report, stored) == report.results, (
        "after scan include the disconnected install no longer counts as ignoring the instance"
    )
    again = load_scan_grant(home)
    assert candidates(home, report, stored) == report.results, "and the next scan agrees"
    assert again == stored, "including once is enough: nothing is dismissed behind the user's back"
    (outcome,) = connect_results(home, report.results)
    assert outcome.state == "complete", "connect goes on where the earlier install left off"
    assert len(connect.calls) == 1


def test_include_restores_dismissed(home, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    work = {"config_root": str(tmp_path / "hermes"), "profile": "work"}
    codex_key, work_key = instance_key("codex", codex), instance_key("hermes", work)
    dismiss_instance(home, "codex", codex)
    grant = load_scan_grant(home)
    dismiss_instance(home, "codex", codex)
    assert load_scan_grant(home) == grant, "dismissing an ignored instance again changes nothing"

    dismiss_instance(home, "hermes", work)
    include_instance(home, codex_key)

    stored = load_scan_grant(home)
    assert stored.dismissed == (work_key,), "only the named instance is included again"
    assert stored.included == (codex_key,), "the explicit decision is what outlasts later scans"
    assert stored.version == grant.version + 2, "one for the second dismissal, one for include"
    (restored,) = candidates(
        home, _report(_found("codex", codex), _found("hermes", work)), stored
    )
    assert restored.host == "codex", "an included instance is a candidate again"

    dismiss_instance(home, "codex", codex)

    assert load_scan_grant(home).included == (), "a later dismissal cancels the inclusion"


def test_include_clears_manual_action(home):
    key = "dsh|/homes/me/.dsh|desktop|||"
    save_scan_grant(home, replace(ScanGrant(allowed=True), manual=(key,), failures={key: 0}))

    include_instance(home, key)

    grant = load_scan_grant(home)
    assert grant.manual == (), "scan include is the way back from needs-manual-action"


def test_include_of_an_instance_that_is_not_ignored_is_a_noop(home):
    grant = replace(ScanGrant(allowed=True, depth=2), dismissed=("a",), manual=("b",))
    save_scan_grant(home, grant)

    include_instance(home, "zzz")

    assert load_scan_grant(home) == grant, "including an instance that is not ignored is a no-op"


def test_background_scan_keeps_the_capture_of_an_install_it_resumes(home, connect, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    install_id = _record(home, "codex", codex, STATE_INSTALLING)
    record = install_module._load_install(home, install_id)
    install_module._write_record(home, replace(record, capture="off"))
    report = _report(_found("codex", codex))

    (outcome,) = connect_results(home, report.results, background=True)

    assert outcome.state == "complete"
    assert connect.calls[0][1]["capture"] is None, "a resumed install keeps its capture policy"


@pytest.mark.parametrize(("host", "expected_capture"), [("codex", "task"), ("jiuwenswarm", None)])
def test_background_scan_names_the_default_for_a_new_install(
    home, connect, tmp_path, host, expected_capture,
):
    instance = {"config_root": str(tmp_path / host)}
    report = _report(_found(host, instance))

    (outcome,) = connect_results(home, report.results, background=True)

    assert outcome.state == "complete"
    assert connect.calls[0][1]["capture"] == expected_capture


def test_connect_uses_default_hooks(home, connect, tmp_path):
    instance = {
        "config_root": str(tmp_path / "workbuddy"),
        "edition": "community",
        "scope": "user",
        "project_root": "",
    }

    connect_results(home, [_found("workbuddy", instance)])

    ((host, kwargs),) = connect.calls
    assert host == "workbuddy"
    assert kwargs["hooks"] is None, "hooks follow the host default; the scan never turns them on"
    assert kwargs["capture"] is None, "capture is left to connect's own default"
    assert (kwargs["edition"], kwargs["scope"], kwargs["project_root"]) == (
        "community",
        "user",
        "",
    ), "the instance found by the probe is the instance connected"
    assert kwargs["confirm"] is None


def test_connect_passes_profile_and_confirm_through(home, connect, tmp_path):
    profile = {"config_root": str(tmp_path / "hermes"), "profile": "work"}

    def confirm(_text: str) -> bool:
        return True

    connect_results(home, [_found("hermes", profile)], confirm=confirm)

    ((_host, kwargs),) = connect.calls
    assert kwargs["profile"] == "work"
    assert kwargs["confirm"] is confirm


def test_disconnect_landing_during_connect_wins(home, monkeypatch, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    undone = []

    def connect_while_user_disconnects(_home, host, **_kwargs):
        dismiss_instance(home, host, codex)
        return install_module.ConnectResult(install_id="codex-1", state="complete", message="ok")

    def disconnect(_home, install_id):
        undone.append(install_id)
        return []

    monkeypatch.setattr(install_module, "connect", connect_while_user_disconnects)
    monkeypatch.setattr(install_module, "disconnect", disconnect)

    (outcome,) = connect_results(home, [_found("codex", codex)], background=True)

    assert undone == ["codex-1"], "a connection made against the user's decision is undone"
    assert outcome.state == "dismissed"
    grant = load_scan_grant(home)
    assert grant.pending_sync == () and grant.failures == {}, (
        "an undone connection neither waits for sync nor counts as a failure"
    )


def test_failed_undo_is_reported_as_incomplete(home, monkeypatch, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}

    def connect_while_user_disconnects(_home, host, **_kwargs):
        dismiss_instance(home, host, codex)
        return install_module.ConnectResult(install_id="codex-1", state="complete", message="ok")

    def disconnect(_home, _install_id):
        raise RuntimeError("config is locked")

    monkeypatch.setattr(install_module, "connect", connect_while_user_disconnects)
    monkeypatch.setattr(install_module, "disconnect", disconnect)

    (outcome,) = connect_results(home, [_found("codex", codex)])

    assert outcome.state == "incomplete", "the user's decision could not be carried out"
    assert "config is locked" in outcome.message, "the reason stays visible"
    assert outcome.install_id == "codex-1", "the install to look at is still named"


def test_connect_results_requires_the_scan_grant(tmp_path, monkeypatch):
    memory = MemoryHome(tmp_path / "memory")
    fake = _Connect()
    monkeypatch.setattr(install_module, "connect", fake)

    (outcome,) = connect_results(memory, [_found("codex", {"config_root": "/homes/me/.codex"})])

    assert outcome.state == "skipped" and outcome.message == "scan is not allowed"
    assert fake.calls == [], "connecting needs the scan grant, not only a list of instances"
    assert load_scan_grant(memory) == ScanGrant(), "refusing writes nothing"


def test_revoked_grant_connects_nothing(tmp_path, home, monkeypatch):
    save_scan_grant(home, change_scan_grant(load_scan_grant(home), allowed=False))
    fake = _Connect()
    monkeypatch.setattr(install_module, "connect", fake)

    (outcome,) = connect_results(home, [_found("codex", {"config_root": "/homes/me/.codex"})])

    assert outcome.state == "skipped"
    assert fake.calls == []


def test_explicit_connect_restores_only_the_selected_instance(home, monkeypatch, tmp_path):
    root = str(tmp_path / "hermes")
    one = {"config_root": root, "profile": "one"}
    other = {"config_root": root, "profile": "other"}
    one_key, other_key = instance_key("hermes", one), instance_key("hermes", other)
    save_scan_grant(
        home,
        replace(ScanGrant(allowed=True), dismissed=(one_key, other_key)),
    )
    fake_connect, calls = connect_double(home, instance=one, require_snapshot=True)
    monkeypatch.setattr(install_module, "connect", fake_connect)

    (outcome,) = connect_results(home, [_found("hermes", one)], selected=True)

    assert outcome.state == "complete"
    assert calls[0][1]["restore_scan"] is True
    grant = load_scan_grant(home)
    assert grant.dismissed == (other_key,), (
        "only the instance the user explicitly connected is restored"
    )
    assert grant.included == (one_key,), "the explicit connect is the remembered decision"


def test_explicit_connect_uses_the_normalized_install_record(home, monkeypatch, tmp_path):
    root = tmp_path / "hermes"
    canonical = {"config_root": str(root.resolve()), "profile": "one"}
    requested = {"config_root": str(root / "sub" / ".."), "profile": "one"}
    key = instance_key("hermes", canonical)
    assert instance_key("hermes", requested) != key, "the request is not normalized"
    save_scan_grant(home, replace(ScanGrant(allowed=True), dismissed=(key,)))
    fake_connect, _calls = connect_double(home, instance=canonical, require_snapshot=True)
    monkeypatch.setattr(install_module, "connect", fake_connect)

    (outcome,) = connect_results(home, [_found("hermes", requested)], selected=True)

    assert outcome.state == "complete"
    grant = load_scan_grant(home)
    assert grant.dismissed == (), "the normalized install record, not the request, is used"
    assert grant.included == (key,)


def test_explicit_connect_skips_a_connected_instance_with_stale_dismissal(
    home, connect, tmp_path
):
    instance = {"config_root": str(tmp_path / "hermes"), "profile": "one"}
    key = instance_key("hermes", instance)
    _record(home, "hermes", instance, STATE_CONNECTED)
    save_scan_grant(home, replace(ScanGrant(allowed=True), dismissed=(key,)))

    (outcome,) = connect_results(home, [_found("hermes", instance)], selected=True)

    assert outcome.state == "skipped"
    assert connect.calls == [], "an already connected instance is reused, not installed again"
    grant = load_scan_grant(home)
    assert grant.dismissed == ()
    assert grant.included == (key,)


def test_explicit_connect_clears_manual_state(home, monkeypatch, tmp_path):
    instance = {"config_root": str(tmp_path / "hermes"), "profile": "one"}
    key = instance_key("hermes", instance)
    save_scan_grant(home, replace(ScanGrant(allowed=True), manual=(key,)))
    fake_connect, _calls = connect_double(home, instance=instance, require_snapshot=True)
    monkeypatch.setattr(install_module, "connect", fake_connect)

    (outcome,) = connect_results(home, [_found("hermes", instance)], selected=True)

    assert outcome.state == "complete"
    grant = load_scan_grant(home)
    assert grant.manual == (), "a successful explicit connect leaves needs-manual-action"
    assert grant.included == (key,)


def test_restore_after_connect_covers_every_profile_of_a_shared_install(home, monkeypatch):
    root = "/homes/me/.dsh"
    install = Installation(
        install_id="dsh-1",
        host="dsh",
        connector_id="dsh-1",
        actor=Scope(org="local", agent="dsh-1"),
        project="default",
        state=STATE_CONNECTED,
        instance=InstanceRef("dsh", root),
    )
    desktop = instance_key("dsh", {"config_root": root, "profile": "desktop"})
    web = instance_key("dsh", {"config_root": root, "profile": "web"})
    other = instance_key("hermes", {"config_root": root, "profile": "one"})
    save_scan_grant(
        home,
        replace(ScanGrant(allowed=True), dismissed=(desktop, web, other)),
    )
    ignored_before = scan_ignore_snapshot(home)
    saves = []
    original = scan_module.save_scan_grant

    def counting_save(state_home, grant):
        saves.append(grant.version)
        original(state_home, grant)

    monkeypatch.setattr(scan_module, "save_scan_grant", counting_save)

    restore_after_connect(
        home,
        install,
        ignored_before=ignored_before,
    )

    assert len(saves) == 1, "one grant update covers every covered profile"
    grant = load_scan_grant(home)
    assert set(grant.dismissed) == {other}
    assert set(grant.included) == {desktop, web}


def test_restore_after_connect_keeps_ignores_added_after_the_snapshot(home):
    root = str(home.root / "hermes")
    one = {"config_root": root, "profile": "one"}
    two = {"config_root": root, "profile": "two"}
    one_key, two_key = instance_key("hermes", one), instance_key("hermes", two)
    install = Installation(
        install_id="hermes-1",
        host="hermes",
        connector_id="hermes-1",
        actor=Scope(org="local", agent="hermes-1"),
        project="default",
        state=STATE_CONNECTED,
        instance=InstanceRef("hermes", root, profile="one"),
    )
    save_scan_grant(home, replace(ScanGrant(allowed=True), dismissed=(one_key,)))
    ignored_before = scan_ignore_snapshot(home)
    dismiss_instance(home, "hermes", two)

    restore_after_connect(
        home,
        install,
        ignored_before=ignored_before,
    )

    grant = load_scan_grant(home)
    assert grant.dismissed == (two_key,)
    assert one_key in grant.included
    assert two_key not in grant.included


@pytest.mark.parametrize("state", ["incomplete", "aborted"])
def test_explicit_connect_failure_keeps_the_dismissal(home, connect, tmp_path, state):
    work = {"config_root": str(tmp_path / "hermes"), "profile": "work"}
    key = instance_key("hermes", work)
    save_scan_grant(home, replace(ScanGrant(allowed=True), dismissed=(key,)))
    connect.script = [state]

    (outcome,) = connect_results(home, [_found("hermes", work)], selected=True)

    assert outcome.state == state
    grant = load_scan_grant(home)
    assert grant.dismissed == (key,), "a failed or cancelled connect does not clear the dismissal"
    assert grant.included == ()


@pytest.mark.parametrize("state", ["complete", "partial"])
def test_scan_state_write_failure_keeps_the_connect_result(
    home, connect, monkeypatch, tmp_path, state
):
    work = {"config_root": str(tmp_path / "hermes"), "profile": "work"}
    connect.script = [state]

    def fail(*_args, **_kwargs):
        raise OSError("unwritable")

    monkeypatch.setattr("jiuwen_memory_entry.local.scan.save_scan_grant", fail)

    outcomes = connect_results(home, [_found("hermes", work)], selected=True)

    assert len(outcomes) == 1
    outcome = outcomes[0]
    assert outcome.install_id == "hermes-1", "the completed host connection is preserved"
    assert outcome.state == "partial", "a failed scan-state write is a partial failure"
    assert outcome.issue == SCAN_RUNTIME_SAVE_FAILED
    assert "scan state could not be saved" in outcome.message
    assert "unwritable" in outcome.message


def test_connected_instance_restore_failure_preserves_install_id(
    home, connect, monkeypatch, tmp_path
):
    instance = {"config_root": str(tmp_path / "hermes"), "profile": "one"}
    key = instance_key("hermes", instance)
    install_id = _record(home, "hermes", instance, STATE_CONNECTED)
    save_scan_grant(home, replace(ScanGrant(allowed=True), dismissed=(key,)))

    def fail(*_args, **_kwargs):
        raise OSError("unwritable")

    monkeypatch.setattr(scan_module, "save_scan_grant", fail)

    (outcome,) = connect_results(home, [_found("hermes", instance)], selected=True)

    assert connect.calls == []
    assert outcome.state == "partial"
    assert outcome.install_id == install_id
    assert outcome.issue == SCAN_IGNORE_RESTORE_FAILED
    assert "OSError" in outcome.message
    assert "unwritable" in outcome.message
    assert load_scan_grant(home).dismissed == (key,)


def test_background_connect_does_not_restore_scan_state(home, connect, tmp_path):
    instance = {"config_root": str(tmp_path / "codex")}

    (outcome,) = connect_results(home, [_found("codex", instance)], background=True)

    assert outcome.state == "complete"
    assert connect.calls[0][1]["restore_scan"] is False


def test_disconnect_landing_during_explicit_connect_wins(home, monkeypatch, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    undone = []

    def during(host, _options):
        dismiss_instance(home, host, codex)

    fake_connect, _calls = connect_double(
        home, instance=codex, install_id="codex-1", during=during, require_snapshot=True
    )

    def disconnect(_home, install_id):
        undone.append(install_id)
        return []

    monkeypatch.setattr(install_module, "connect", fake_connect)
    monkeypatch.setattr(install_module, "disconnect", disconnect)

    (outcome,) = connect_results(home, [_found("codex", codex)], selected=True)

    assert undone == ["codex-1"], "a disconnect that lands during the connect still wins"
    assert outcome.state == "dismissed"


def test_partial_connect_still_undoes_a_new_disconnect(home, monkeypatch, tmp_path):
    codex = {"config_root": str(tmp_path / "codex")}
    undone = []

    def connect_partial(_home, host, **options):
        assert options.get("ignored_before") is not None
        dismiss_instance(home, host, codex)
        return install_module.ConnectResult(
            "codex-1",
            "partial",
            message="scan state restore failed",
            issue=SCAN_IGNORE_RESTORE_FAILED,
        )

    def disconnect(_home, install_id):
        undone.append(install_id)
        return []

    monkeypatch.setattr(install_module, "connect", connect_partial)
    monkeypatch.setattr(install_module, "disconnect", disconnect)

    (outcome,) = connect_results(home, [_found("codex", codex)], selected=True)

    assert undone == ["codex-1"], "a dismiss during a partial connect is still honored"
    assert outcome.state == "dismissed"


def test_partial_connect_keeps_a_preexisting_dismissed_connection(
    home, monkeypatch, tmp_path
):
    codex = {"config_root": str(tmp_path / "codex")}
    key = instance_key("codex", codex)
    save_scan_grant(home, replace(load_scan_grant(home), dismissed=(key,)))
    undone = []

    def connect_partial(_home, _host, **_options):
        return install_module.ConnectResult(
            "codex-1",
            "partial",
            message="scan state restore failed",
            issue=SCAN_IGNORE_RESTORE_FAILED,
        )

    def disconnect(_home, install_id):
        undone.append(install_id)
        return []

    monkeypatch.setattr(install_module, "connect", connect_partial)
    monkeypatch.setattr(install_module, "disconnect", disconnect)

    (outcome,) = connect_results(home, [_found("codex", codex)], selected=True)

    assert undone == [], "a partial connect does not roll back its completed host connection"
    assert outcome.state == "partial"
    assert outcome.issue == SCAN_IGNORE_RESTORE_FAILED
    assert load_scan_grant(home).dismissed == (key,)


def test_disconnect_dismisses_the_instance(tmp_path, home):
    codex = {"config_root": str(tmp_path / "codex")}
    init_home(home, document_root=tmp_path / "docs", model=ModelSettings())
    install_id = _record(home, "codex", codex, STATE_CONNECTED)

    assert install_module.disconnect(home, install_id) == []

    assert load_scan_grant(home).dismissed == (instance_key("codex", codex),), (
        "an instance the user disconnected is ignored from now on"
    )


def test_disconnect_of_a_record_without_instance_writes_no_grant(tmp_path):
    data_home = MemoryHome(tmp_path / "memory")
    init_home(data_home, document_root=tmp_path / "docs", model=ModelSettings())
    install_id = _record(data_home, "codex", {}, STATE_CONNECTED)

    install_module.disconnect(data_home, install_id)

    assert not (data_home.root / "scan.json").exists(), (
        "a record from before instances were recorded has nothing to ignore"
    )


def _initialized_home(tmp_path) -> MemoryHome:
    home = MemoryHome(tmp_path / "memory")
    init_home(home, document_root=tmp_path / "docs", model=ModelSettings())
    save_scan_grant(home, ScanGrant(allowed=True))
    return home


def _restore_action(home: MemoryHome, key: str) -> str:
    hint = cli._scan_command_hint(cli._scan_include_command(home, key))
    return f"  action: {hint} to restore eligibility"


def test_scan_run_lists_every_connection_state(tmp_path, monkeypatch, capsys):
    home = _initialized_home(tmp_path)
    new = _found("codex", {"config_root": str(tmp_path / "codex-new")})
    connected = _found(
        "hermes", {"config_root": str(tmp_path / "hermes"), "profile": "work"}
    )
    ignored = _found("dsh", {"config_root": str(tmp_path / "dsh-ignored")})
    manual = _found(
        "workbuddy",
        {"config_root": str(tmp_path / "workbuddy"), "edition": "community"},
    )
    disconnected = _found("codex", {"config_root": str(tmp_path / "codex-old")})
    suspected = replace(
        _found("dsh", {"config_root": str(tmp_path / "dsh-suspected")}), state="suspected"
    )
    _record(home, "hermes", connected.instance, STATE_CONNECTED)
    _record(home, "codex", disconnected.instance, STATE_DISCONNECTED)
    save_scan_grant(
        home,
        replace(
            load_scan_grant(home),
            dismissed=(instance_key("dsh", ignored.instance),),
            manual=(instance_key("workbuddy", manual.instance),),
        ),
    )
    report = ScanReport(
        [new, connected, ignored, manual, disconnected, suspected], [], []
    )
    monkeypatch.setattr(scan_module, "probe_all", lambda _grant: report)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    connects = []
    monkeypatch.setattr(
        scan_module,
        "connect_results",
        lambda *args, **kwargs: connects.append((args, kwargs)) or [],
    )
    before = (home.root / "scan.json").read_bytes()

    assert cli.main(["scan", "run", "--yes", "--dry-run", "--home", str(home.root)]) == 0

    output = capsys.readouterr().out
    assert "scan: 6 instance(s) detected, 1 to connect, 5 only listed" in output
    assert output.count("found: ") == 5, "探测状态仍是 found，不改成连接状态"
    assert "  connection: eligible\n  action: connect" in output
    assert "  connection: connected\n  action: none — already connected" in output
    assert (
        "  connection: ignored\n"
        f"{_restore_action(home, instance_key('dsh', ignored.instance))}"
    ) in output
    assert (
        "  connection: manual\n  action: manual intervention required" in output
    )
    assert (
        "  connection: disconnected\n"
        f"{_restore_action(home, instance_key('codex', disconnected.instance))}"
    ) in output
    assert (
        "suspected: dsh config_root=" in output
        and "  connection: unavailable\n  action: none — not connectable" in output
    )
    assert connects == [], "dry-run 不触发接入"
    assert (home.root / "scan.json").read_bytes() == before, "dry-run 不改写授权文件"


def test_scan_run_connects_only_candidates_but_lists_all(tmp_path, monkeypatch, capsys):
    home = _initialized_home(tmp_path)
    new = _found("codex", {"config_root": str(tmp_path / "codex-new")})
    connected = _found(
        "hermes", {"config_root": str(tmp_path / "hermes"), "profile": "work"}
    )
    ignored = _found("dsh", {"config_root": str(tmp_path / "dsh-ignored")})
    _record(home, "hermes", connected.instance, STATE_CONNECTED)
    save_scan_grant(
        home,
        replace(
            load_scan_grant(home),
            dismissed=(instance_key("dsh", ignored.instance),),
        ),
    )
    report = ScanReport([new, connected, ignored], [], [])
    monkeypatch.setattr(scan_module, "probe_all", lambda _grant: report)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    calls = []
    monkeypatch.setattr(
        scan_module,
        "connect_results",
        lambda *args, **kwargs: calls.append((args, kwargs)) or [],
    )

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

    output = capsys.readouterr().out
    assert "scan: 3 instance(s) detected, 1 to connect, 2 only listed" in output
    assert "found: hermes" in output and "found: dsh" in output
    assert len(calls) == 1 and calls[0][0][1] == [new], (
        "只有候选进入 connect_results，其余状态仅展示"
    )


def test_scan_shows_connected_when_an_earlier_dismissal_was_reconnected(
    tmp_path, monkeypatch, capsys
):
    home = _initialized_home(tmp_path)
    hermes = _found(
        "hermes", {"config_root": str(tmp_path / "hermes"), "profile": "default"}
    )
    key = instance_key("hermes", hermes.instance)
    _record(home, "hermes", hermes.instance, STATE_CONNECTED)
    save_scan_grant(home, replace(load_scan_grant(home), dismissed=(key,)))
    monkeypatch.setattr(scan_module, "probe_all", lambda _grant: ScanReport([hermes], [], []))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    calls = []
    monkeypatch.setattr(
        scan_module,
        "connect_results",
        lambda *args, **kwargs: calls.append((args, kwargs)) or [],
    )

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

    output = capsys.readouterr().out
    assert "scan: 1 instance(s) detected, 0 to connect, 1 only listed" in output
    assert "found: hermes" in output
    assert "  connection: connected\n  action: none — already connected" in output
    assert "connection: ignored" not in output
    assert calls == []
    assert load_scan_grant(home).dismissed == (key,), (
        "展示 connected 不改变 dismissed 的接入资格记录"
    )


def test_scan_include_command_quotes_key_and_home(tmp_path, monkeypatch, capsys):
    home = MemoryHome(tmp_path / "memory home 'custom'")
    init_home(home, document_root=tmp_path / "docs", model=ModelSettings())
    save_scan_grant(home, ScanGrant(allowed=True))
    instance = {
        "config_root": str(tmp_path / 'host "one"'),
        "profile": "work space's",
    }
    key = instance_key("hermes", instance)
    save_scan_grant(home, replace(load_scan_grant(home), dismissed=(key,)))
    result = _found("hermes", instance)
    monkeypatch.setattr(scan_module, "probe_all", lambda _grant: ScanReport([result], [], []))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)

    assert cli.main(["scan", "run", "--yes", "--dry-run", "--home", str(home.root)]) == 0

    output = capsys.readouterr().out
    command = cli._scan_include_command(home, key)
    assert _restore_action(home, key) in output
    assert f"--home {cli._quote_shell_arg(str(home.root))}" in command
    if os.name != "nt":
        assert shlex.split(command) == [
            "jiuwen-memory",
            "scan",
            "include",
            key,
            "--home",
            str(home.root),
        ], "命令按 shell 引用后仍保留完整 key 与自定义 home"


def test_powershell_quote_format_is_literal(tmp_path, monkeypatch):
    """只有文本级断言；真实 PowerShell 的 argv 由解释器测试覆盖。"""
    monkeypatch.setattr(cli.os, "name", "nt")
    assert cli._quote_shell_arg("a|b c") == "'a|b c'"
    assert cli._quote_shell_arg('a"b') == '\'a"b\''
    assert cli._quote_shell_arg("$HOME it's") == "'$HOME it''s'"
    home = MemoryHome(tmp_path / "memory home")
    key = "hermes|/homes/me/$HOME|work 'one'|||"
    command = cli._scan_include_command(home, key)
    assert command == (
        "jiuwen-memory scan include "
        f"{cli._quote_powershell_arg(key)} --home "
        f"{cli._quote_powershell_arg(str(home.root))}"
    )
    connection = scan_module.InstanceConnection(key, "ignored", can_include=True)
    assert "PowerShell" in cli._scan_action_text(connection, home)


def test_powershell_receives_generated_include_arguments(tmp_path, monkeypatch):
    interpreter = None
    for name in ("pwsh", "powershell"):
        interpreter = shutil.which(name)
        if interpreter:
            break
    if interpreter is None:
        pytest.skip(
            "PowerShell is not installed; real argument delivery cannot be verified here"
        )
    home = MemoryHome(tmp_path / "memory home")
    # Use a real host path: Windows forbids double quotes in directory names.
    # POSIX still covers double quotes, while both platforms cover dollars and spaces.
    directory = tmp_path / ('$HOME "two"' if os.name != "nt" else "$HOME two")
    directory.mkdir()
    key = scan_module.instance_key("hermes", {
        "config_root": str(directory), "profile": "work 'one'",
    })
    with monkeypatch.context() as context:
        context.setattr(cli.os, "name", "nt")
        command = cli._scan_include_command(home, key)
    prefix, separator, arguments = command.partition(" ")
    assert (prefix, separator) == ("jiuwen-memory", " "), (
        "生成命令必须以 jiuwen-memory 开头"
    )
    echo = tmp_path / "echo_args.py"
    echo.write_text(
        "import json, sys\nprint(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    invocation = (
        f"& {cli._quote_powershell_arg(sys.executable)} "
        f"{cli._quote_powershell_arg(str(echo))} {arguments}"
    )
    result = subprocess.run(
        [interpreter, "-NoProfile", "-NonInteractive", "-Command", invocation],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [
        "scan",
        "include",
        key,
        "--home",
        str(home.root),
    ], "PowerShell 直接调用外部 Python 时收到的 argv 必须与生成命令一致"


def test_dry_run_disconnected_hint_recovers_via_include(tmp_path, monkeypatch, capsys):
    home = _initialized_home(tmp_path)
    codex = _found("codex", {"config_root": str(tmp_path / "codex-old")})
    key = instance_key("codex", codex.instance)
    _record(home, "codex", codex.instance, STATE_DISCONNECTED)
    report = ScanReport([codex], [], [])
    monkeypatch.setattr(scan_module, "probe_all", lambda _grant: report)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    before = (home.root / "scan.json").read_bytes()

    assert cli.main(["scan", "run", "--yes", "--dry-run", "--home", str(home.root)]) == 0

    output = capsys.readouterr().out
    assert "  connection: disconnected" in output
    command = cli._scan_include_command(home, key)
    assert _restore_action(home, key) in output
    assert (home.root / "scan.json").read_bytes() == before, "dry-run 不改写授权文件"
    argv = (
        ["scan", "include", key, "--home", str(home.root)]
        if os.name == "nt"
        else shlex.split(command)[1:]
    )
    assert cli.main(argv) == 0, "提示中的恢复命令应当可执行"
    grant = load_scan_grant(home)
    assert key in grant.included
    assert scan_module.classify_results(home, report, grant)[0].state == "eligible"
    assert candidates(home, report, grant, persist=False) == [codex]


def test_dry_run_legacy_disconnected_record_recovers_via_include(
    tmp_path, monkeypatch, capsys
):
    home = _initialized_home(tmp_path)
    instance = {"config_root": str(tmp_path / "codex-old"), "profile": "work"}
    codex = _found("codex", instance)
    key = instance_key("codex", instance)
    install_module._write_record(
        home,
        Installation(
            install_id="codex-legacy",
            host="codex",
            connector_id="codex-legacy",
            actor=Scope(org="local", agent="codex"),
            project="default",
            state=STATE_DISCONNECTED,
            profile="work",
            edition="",
            instance=None,
            entries=[{"path": str(tmp_path / "codex-old" / "config.toml")}],
        ),
    )
    report = ScanReport([codex], [], [])
    monkeypatch.setattr(scan_module, "probe_all", lambda _grant: report)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    before = (home.root / "scan.json").read_bytes()

    assert cli.main(["scan", "run", "--yes", "--dry-run", "--home", str(home.root)]) == 0

    output = capsys.readouterr().out
    assert "  connection: disconnected" in output
    assert _restore_action(home, key) in output
    assert (home.root / "scan.json").read_bytes() == before, "dry-run 不改写授权文件"
    command = cli._scan_include_command(home, key)
    argv = (
        ["scan", "include", key, "--home", str(home.root)]
        if os.name == "nt"
        else shlex.split(command)[1:]
    )
    assert cli.main(argv) == 0, "旧记录的完整探测 key 也应可恢复"
    grant = load_scan_grant(home)
    assert key in grant.included
    assert scan_module.classify_results(home, report, grant)[0].state == "eligible"


def test_include_rejects_an_ambiguous_legacy_disconnect(tmp_path):
    home = _initialized_home(tmp_path)
    codex = _found("codex", {"config_root": str(tmp_path / "codex-old")})
    key = instance_key("codex", codex.instance)
    for install_id in ("codex-old-1", "codex-old-2"):
        install_module._write_record(
            home,
            Installation(
                install_id=install_id,
                host="codex",
                connector_id=install_id,
                actor=Scope(org="local", agent="codex"),
                project="default",
                state=STATE_DISCONNECTED,
                instance=None,
                entries=[{"path": str(tmp_path / "codex-old" / "config.toml")}],
            ),
        )
    report = ScanReport([codex], [], [])

    connection = scan_module.classify_results(home, report, load_scan_grant(home))[0]

    assert connection.state == "disconnected"
    assert connection.can_include is False, "多个旧记录都能匹配时不得猜测"
    action = cli._scan_action_text(connection, home)
    assert "manual confirmation required" in action
    assert "multiple matching install records" in action
    assert "scan run" not in action, "不得把完整扫描当作记录断开的隐式步骤"
    assert include_instance(home, key) is False
    assert load_scan_grant(home).included == ()


def test_dry_run_ambiguous_disconnect_does_not_suggest_full_scan(
    tmp_path, monkeypatch, capsys
):
    home = _initialized_home(tmp_path)
    legacy = _found("codex", {"config_root": str(tmp_path / "codex-old")})
    new = _found("hermes", {"config_root": str(tmp_path / "hermes-new")})
    for install_id in ("codex-old-1", "codex-old-2"):
        install_module._write_record(
            home,
            Installation(
                install_id=install_id,
                host="codex",
                connector_id=install_id,
                actor=Scope(org="local", agent="codex"),
                project="default",
                state=STATE_DISCONNECTED,
                instance=None,
                entries=[{"path": str(tmp_path / "codex-old" / "config.toml")}],
            ),
        )
    report = ScanReport([legacy, new], [], [])
    monkeypatch.setattr(scan_module, "probe_all", lambda _grant: report)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    connects = []
    monkeypatch.setattr(
        scan_module,
        "connect_results",
        lambda *args, **kwargs: connects.append((args, kwargs)) or [],
    )
    before = (home.root / "scan.json").read_bytes()

    assert cli.main(["scan", "run", "--yes", "--dry-run", "--home", str(home.root)]) == 0

    output = capsys.readouterr().out
    assert "scan: 2 instance(s) detected, 1 to connect, 1 only listed" in output
    assert "  connection: eligible\n  action: connect" in output
    assert "manual confirmation required" in output
    assert "multiple matching install records" in output
    assert "scan run" not in output, "不得引导执行可能接入其他实例的完整扫描"
    assert "record the disconnect" not in output
    assert connects == []
    assert (home.root / "scan.json").read_bytes() == before


def test_normal_scan_keeps_ambiguous_disconnect_for_manual_confirmation(
    tmp_path, monkeypatch, capsys
):
    home = _initialized_home(tmp_path)
    codex = _found("codex", {"config_root": str(tmp_path / "codex-old")})
    key = instance_key("codex", codex.instance)
    for install_id in ("codex-old-1", "codex-old-2"):
        install_module._write_record(
            home,
            Installation(
                install_id=install_id,
                host="codex",
                connector_id=install_id,
                actor=Scope(org="local", agent="codex"),
                project="default",
                state=STATE_DISCONNECTED,
                instance=None,
                entries=[{"path": str(tmp_path / "codex-old" / "config.toml")}],
            ),
        )
    report = ScanReport([codex], [], [])
    monkeypatch.setattr(scan_module, "probe_all", lambda _grant: report)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    connects = []
    monkeypatch.setattr(
        scan_module,
        "connect_results",
        lambda *args, **kwargs: connects.append((args, kwargs)) or [],
    )

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

    first = capsys.readouterr().out
    assert "  connection: disconnected" in first
    assert "manual confirmation required" in first
    assert key not in load_scan_grant(home).dismissed, (
        "歧义断开不得自动写成用户忽略"
    )
    assert connects == []

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

    second = capsys.readouterr().out
    assert "  connection: disconnected" in second
    assert "manual confirmation required" in second
    assert "scan include" not in second
    assert cli.main(["scan", "include", key, "--home", str(home.root)]) == 1
    assert "not ignored" in capsys.readouterr().err
    assert include_instance(home, key) is False
    assert key not in load_scan_grant(home).included


def test_already_dismissed_ambiguous_disconnect_still_requires_confirmation(
    tmp_path, monkeypatch, capsys
):
    home = _initialized_home(tmp_path)
    codex = _found("codex", {"config_root": str(tmp_path / "codex-old")})
    key = instance_key("codex", codex.instance)
    for install_id in ("codex-old-1", "codex-old-2"):
        install_module._write_record(
            home,
            Installation(
                install_id=install_id,
                host="codex",
                connector_id=install_id,
                actor=Scope(org="local", agent="codex"),
                project="default",
                state=STATE_DISCONNECTED,
                instance=None,
                entries=[{"path": str(tmp_path / "codex-old" / "config.toml")}],
            ),
        )
    save_scan_grant(home, replace(load_scan_grant(home), dismissed=(key,)))
    report = ScanReport([codex], [], [])
    monkeypatch.setattr(scan_module, "probe_all", lambda _grant: report)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)

    assert cli.main(["scan", "run", "--yes", "--dry-run", "--home", str(home.root)]) == 0

    connection = scan_module.classify_results(home, report, load_scan_grant(home))[0]
    output = capsys.readouterr().out
    assert connection.state == "ignored"
    assert connection.can_include is False, "旧 dismissed 不得绕过歧义检查"
    assert "  connection: ignored" in output
    assert "manual confirmation required" in output
    assert "scan include" not in output
    assert include_instance(home, key) is False
    assert load_scan_grant(home).dismissed == (key,)


def _write_legacy_disconnect(home: MemoryHome, install_id: str, config_root: Path) -> None:
    install_module._write_record(
        home,
        Installation(
            install_id=install_id,
            host="codex",
            connector_id=install_id,
            actor=Scope(org="local", agent="codex"),
            project="default",
            state=STATE_DISCONNECTED,
            instance=None,
            entries=[{"path": str(config_root / "config.toml")}],
        ),
    )


def test_pipe_path_unique_disconnect_can_be_included(
    tmp_path, monkeypatch, capsys
):
    home = _initialized_home(tmp_path)
    root = tmp_path / "agents|work" / "codex"
    codex = _found("codex", {"config_root": str(root)})
    key = instance_key("codex", codex.instance)
    _record(home, "codex", codex.instance, STATE_DISCONNECTED)
    report = ScanReport([codex], [], [])
    monkeypatch.setattr(scan_module, "probe_all", lambda _grant: report)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)

    assert cli.main(["scan", "run", "--yes", "--dry-run", "--home", str(home.root)]) == 0

    output = capsys.readouterr().out
    assert "  connection: disconnected" in output
    assert _restore_action(home, key) in output
    command = cli._scan_include_command(home, key)
    argv = (
        ["scan", "include", key, "--home", str(home.root)]
        if os.name == "nt"
        else shlex.split(command)[1:]
    )
    assert cli.main(argv) == 0, "含 | 的路径经 shell 引用后应能恢复"
    grant = load_scan_grant(home)
    assert key in grant.included
    assert scan_module.classify_results(home, report, grant)[0].state == "eligible"


def test_pipe_path_ambiguous_disconnect_stays_manual_after_normal_scan(
    tmp_path, monkeypatch, capsys
):
    home = _initialized_home(tmp_path)
    root = tmp_path / "agents|work" / "codex"
    codex = _found("codex", {"config_root": str(root)})
    key = instance_key("codex", codex.instance)
    for install_id in ("codex-old-1", "codex-old-2"):
        _write_legacy_disconnect(home, install_id, root)
    report = ScanReport([codex], [], [])
    monkeypatch.setattr(scan_module, "probe_all", lambda _grant: report)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    connects = []
    monkeypatch.setattr(
        scan_module,
        "connect_results",
        lambda *args, **kwargs: connects.append((args, kwargs)) or [],
    )

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

    first = capsys.readouterr().out
    assert "manual confirmation required" in first
    assert key not in load_scan_grant(home).dismissed
    assert connects == []

    assert cli.main(["scan", "run", "--yes", "--home", str(home.root)]) == 0

    second = capsys.readouterr().out
    assert "manual confirmation required" in second
    assert "scan include" not in second
    assert cli.main(["scan", "include", key, "--home", str(home.root)]) == 1
    assert "not ignored" in capsys.readouterr().err
    assert include_instance(home, key) is False


@pytest.mark.parametrize("field", ["dismissed", "manual"])
def test_pipe_path_ambiguous_disconnect_rejects_legacy_marker(
    tmp_path, field, capsys
):
    home = _initialized_home(tmp_path)
    root = tmp_path / "agents|work" / "codex"
    codex = _found("codex", {"config_root": str(root)})
    key = instance_key("codex", codex.instance)
    for install_id in ("codex-old-1", "codex-old-2"):
        _write_legacy_disconnect(home, install_id, root)
    save_scan_grant(home, replace(load_scan_grant(home), **{field: (key,)}))
    before = (home.root / "scan.json").read_bytes()

    assert cli.main(["scan", "include", key, "--home", str(home.root)]) == 1
    assert "not ignored" in capsys.readouterr().err
    assert (home.root / "scan.json").read_bytes() == before, "拒绝时授权文件不变"
    assert include_instance(home, key) is False


def test_pipe_path_user_dismissed_without_disconnect_restores(tmp_path):
    home = _initialized_home(tmp_path)
    root = tmp_path / "agents|work" / "codex"
    key = instance_key("codex", {"config_root": str(root)})
    save_scan_grant(home, replace(load_scan_grant(home), dismissed=(key,)))

    assert cli.main(["scan", "include", key, "--home", str(home.root)]) == 0

    grant = load_scan_grant(home)
    assert key not in grant.dismissed
    assert key in grant.included
