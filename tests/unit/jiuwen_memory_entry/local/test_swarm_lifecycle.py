# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Swarm is an explicit, single-Worker owner of a Local service."""

import json
import os
import plistlib
import sys
import threading
import time
from contextlib import ExitStack
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.api import ConflictError, LocalTokenStore, PermissionDeniedError, ValidationError
from jiuwen_memory_entry.local import (
    _swarm,
    _swarm_connections,
    cli,
    discovery,
    install,
    locks,
    portal_agents,
    portal_imports,
    scan,
    swarm,
)
from jiuwen_memory_entry.local import (
    service as service_module,
)
from jiuwen_memory_entry.local._swarm import (
    _bridge_lock,
    _bridge_retired,
    _check_connection,
    _owner,
    _publish_swarm,
    _read,
    _worker_alive,
)
from jiuwen_memory_entry.local._swarm_connections import (
    _restore_clients,
    _resume,
    _resume_instance,
    _set_restore,
    _suspend_clients,
)
from jiuwen_memory_entry.local.client import ServiceClient
from jiuwen_memory_entry.local.discovery import (
    _SWARM_GENERATION,
    _SWARM_SESSION,
    _WORKER_CLIENT,
    _confirm_stopping,
    _interpreter,
    _swarm_managed,
)
from jiuwen_memory_entry.local.home import (
    DEFAULT_MODEL,
    MemoryHome,
    _write_private,
    init_home,
)
from jiuwen_memory_entry.local.hosts import (
    NATIVE_HOST_HOMES,
    ReplacementItem,
    configured_host_home,
)
from jiuwen_memory_entry.local.hosts import codex as codex_module
from jiuwen_memory_entry.local.hosts import skill as skill_module
from jiuwen_memory_entry.local.install import (
    _configured_bridge,
    _entry_record,
    _host_install,
    _load_install,
    _revoke_install_token,
    _settings,
    _token_db,
    _update_record,
    _write_record,
)
from jiuwen_memory_entry.local.locks import _cleanup_window, file_lock
from jiuwen_memory_entry.local.mcp_check import VERIFIED
from jiuwen_memory_entry.local.portal_agents import PortalAgentConnections, portal_action
from jiuwen_memory_entry.local.portal_catalog import client_cards
from jiuwen_memory_entry.local.scan import _blocking_reason
from jiuwen_memory_entry.local.service import LocalService, _LocalHttpServer
from jiuwen_memory_entry.local.sync.grant import new_grant

pytestmark = pytest.mark.unit


@pytest.fixture
def home(tmp_path, monkeypatch):
    directory = tmp_path / "codex"
    directory.mkdir()
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(directory))
    memory = MemoryHome(tmp_path / "memory")
    init_home(memory, document_root=tmp_path / "docs", model=DEFAULT_MODEL)
    return memory


def _install(home, host="codex", profile=""):
    ref = install.InstanceRef(host, str(home.root.parent / host), profile=profile)
    record = install.step_install_id(
        home, host, capture=None, project="default", org="local", instance=ref, hooks=False,
        worker_scoped=host != "jiuwenswarm", profile=profile,
    )
    token = install.step_token(home, record)
    return _update_record(home, record, state=install.STATE_CONNECTED), token


def test_owner_close_without_a_launch_has_nothing_to_clean(home):
    owner = swarm.SwarmLocalService(home)
    assert owner.closed_status() is None
    assert owner.close(timeout=0) == {"state": "closed", "pending": []}


def test_owner_acknowledges_only_its_own_completed_cleanup(home, monkeypatch):
    child = Mock()
    child.poll.return_value = None
    instance = discovery.Discovery(
        os.getpid(), 42, 1, "current", home.canonical, 1, started_by_worker=True,
    )

    def start(_home, *, swarm_process, **kwargs):
        swarm_process(child)
        return instance

    _write_private(home.run_dir / _SWARM_SESSION, '{"generation":"worker"}')
    monkeypatch.setattr(swarm, "ensure_service", start)
    owner = swarm.SwarmLocalService(home)
    assert owner.start() is instance
    owner.request_stop()
    _publish_swarm(home, "worker", "current", "closed", pending=[])
    assert owner.closed_status() is None
    child.poll.return_value = 0
    with file_lock(home.run_dir / "local-server.lock"):
        assert owner.closed_status() is None
    _publish_swarm(home, "worker", "previous", "closed", pending=[])
    assert owner.closed_status() is None
    _publish_swarm(home, "worker", "current", "failed", pending=["client_cleanup"])
    with pytest.raises(discovery.ServiceUnavailable, match="client_cleanup"):
        owner.closed_status()
    _publish_swarm(home, "worker", "current", "closed", pending=[])
    assert owner.close(timeout=0) == _read(home, "swarm-result.json")


@pytest.mark.parametrize("exit_code", [1, 0])
def test_owner_cannot_confirm_child_that_exited_before_ready(home, monkeypatch, exit_code):
    def fail_start(_home, *, swarm_process, **kwargs):
        child = Mock()
        child.poll.return_value = exit_code
        swarm_process(child)
        raise discovery.ServiceUnavailable("startup failed")

    # Neither process exit nor the last service's clean result confirms this launch.
    _publish_swarm(home, "previous", "old", "closed", pending=[])
    monkeypatch.setattr(swarm, "ensure_service", fail_start)
    owner = swarm.SwarmLocalService(home)
    with pytest.raises(discovery.ServiceUnavailable, match="startup failed"):
        owner.start()
    owner.request_stop()
    assert owner.closed_status() == {"state": "unconfirmed"}
    assert owner.close(timeout=0) == {"state": "unconfirmed"}


def test_owner_stop_before_child_registration_does_not_acknowledge_close(home, monkeypatch):
    owner = swarm.SwarmLocalService(home)
    child = Mock()
    child.poll.side_effect = [None, 1]

    def delayed_start(_home, *, swarm_process, **kwargs):
        owner.request_stop()
        assert owner.closed_status() is None
        assert owner.close(timeout=0) == {"state": "unconfirmed"}
        swarm_process(child)
        raise discovery.ServiceUnavailable("start cancelled")

    monkeypatch.setattr(swarm, "ensure_service", delayed_start)
    with pytest.raises(discovery.ServiceUnavailable, match="start cancelled"):
        owner.start()
    child.kill.assert_called_once_with()
    child.wait.assert_called_once_with(timeout=2)
    assert owner.closed_status() == {"state": "unconfirmed"}


def test_worker_identity_uses_generation_and_lock_not_pid(home):
    marker = home.run_dir / _SWARM_SESSION
    marker.write_text(json.dumps({"generation": "first", "pid": os.getpid()}), encoding="utf-8")
    with file_lock(home.run_dir / "swarm-worker.lock"):
        assert _worker_alive(home, "first")
        assert not _worker_alive(home, "other")
        renewed = {"generation": "second", "pid": os.getpid()}
        marker.write_text(json.dumps(renewed), encoding="utf-8")
        with pytest.raises(discovery.ServiceUnavailable):
            _check_connection(home, "first")
    assert not _worker_alive(home, "second")
    # A crashed launch ticket cannot reserve the data directory.
    assert not _swarm_managed(home)
    assert _check_connection(home) == ""


@pytest.fixture
def running(home):
    (home.run_dir / _SWARM_SESSION).write_text('{"generation":"first"}', encoding="utf-8")
    with file_lock(home.run_dir / "swarm-worker.lock"):
        yield home


def test_frozen_init_does_not_register_the_host_binary(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "WorkSwarm.exe"))
    home = MemoryHome(tmp_path / "memory")
    init_home(home, document_root=tmp_path / "docs", model=DEFAULT_MODEL)
    assert not home.interpreter_file.exists()
    home.interpreter_file.write_text(sys.executable, encoding="utf-8")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))
    assert _interpreter(home) == sys.executable


def test_borrowing_is_non_owning_and_stopping_service_is_not_replaced(home, monkeypatch):
    existing = discovery.Discovery(os.getpid(), 42, 1, "nonce", home.canonical, 1)
    monkeypatch.setattr(discovery, "live_discovery", lambda _: existing)
    with ExitStack() as worker:
        assert discovery.ensure_service(home, swarm_worker=worker) is existing
    assert not _owner(home)
    monkeypatch.setattr(discovery, "live_discovery", lambda _: None)
    with file_lock(home.run_dir / "local-server.lock"), ExitStack() as worker:
        with pytest.raises(discovery.ServiceUnavailable, match="adopt"):
            discovery.ensure_service(home, swarm_worker=worker)
    assert not _owner(home)


def test_stack_only_releases_ownership_without_waiting_for_process(home, monkeypatch):
    service = discovery.Discovery(os.getpid(), 42, 1, "nonce", home.canonical, 1)

    def launch(directory, deadline, timeout, *, swarm_generation):
        assert _worker_alive(directory, swarm_generation)
        server.enter_context(file_lock(home.run_dir / "local-server.lock"))
        _publish_swarm(directory, swarm_generation, service.instance_nonce, "ready")
        return service

    monkeypatch.setattr(_swarm, "_start_locked", launch)
    with ExitStack() as server, ExitStack() as worker:
        bound = discovery.ensure_service(home, swarm_worker=worker)
        assert bound.started_by_worker and bound.payload() == service.payload()
        generation = _owner(home)
        worker.close()
        worker.close()
        assert not _worker_alive(home, generation)


@pytest.mark.parametrize("state", ["closed", "failed", "stale_ready"])
def test_startup_fails_promptly_when_service_exits(home, monkeypatch, state):
    service = discovery.Discovery(os.getpid(), 42, 1, "nonce", home.canonical, 1)

    def launch(directory, deadline, timeout, *, swarm_generation):
        if state == "stale_ready":
            _publish_swarm(directory, swarm_generation, service.instance_nonce, "ready")
        else:
            server.enter_context(file_lock(directory.run_dir / "local-server.lock"))
            _publish_swarm(directory, swarm_generation, service.instance_nonce, state)
        return service

    monkeypatch.setattr(_swarm, "_start_locked", launch)
    with ExitStack() as server, ExitStack() as worker:
        with pytest.raises(discovery.ServiceUnavailable, match="exited|stopped"):
            discovery.ensure_service(home, swarm_worker=worker, timeout=1)
        assert not _worker_alive(home, _owner(home))


@pytest.mark.parametrize("winerror", [5, 32, 13])
def test_ticket_read_only_retries_transient_windows_errors(home, monkeypatch, winerror):
    path = home.run_dir / _SWARM_SESSION
    path.write_text('{"generation":"current"}', encoding="utf-8")
    original = Path.read_text
    attempts = []

    def read(file, **kwargs):
        attempts.append(file)
        if len(attempts) == 1:
            error = PermissionError("file busy")
            error.winerror = winerror
            raise error
        return original(file, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    if winerror == 13:
        with pytest.raises(PermissionError):
            _owner(home)
        assert attempts == [path]
    else:
        assert _owner(home) == "current"
        assert attempts == [path, path]


@pytest.mark.skipif(os.name != "nt", reason="Windows exclusive sharing mode")
def test_result_read_retries_a_real_windows_sharing_violation(home, monkeypatch):
    import win32con
    import win32file

    _publish_swarm(home, "first", "service", "ready")
    path = home.run_dir / "swarm-result.json"
    with ExitStack() as locked:
        handle = win32file.CreateFile(
            str(path), win32con.GENERIC_READ, 0, None, win32con.OPEN_EXISTING, 0, None,
        )
        locked.callback(handle.Close)
        with pytest.raises(PermissionError):
            path.read_text(encoding="utf-8")
        # Release only after the actual failing open has requested a retry.
        monkeypatch.setattr(time, "sleep", lambda _: locked.close())
        assert _read(home, path.name)["state"] == "ready"


def test_exception_after_ready_publishes_failure_and_pending_cleanup(home, running, monkeypatch):
    monkeypatch.setenv(_SWARM_GENERATION, "first")
    monkeypatch.setattr(service_module, "_AGENT_CLEANUP_RETRY_SECONDS", 0)
    record, _ = _install(home)
    service = LocalService(home)

    def fail_reload():
        _publish_swarm(home, "first", service.nonce, "ready")
        raise RuntimeError("reload failed")

    monkeypatch.setattr(service, "_install_signals", lambda: None)
    monkeypatch.setattr(service, "_assemble", fail_reload)
    with file_lock(home.installs_dir / record.install_id / "sync.lock"):
        with pytest.raises(RuntimeError, match="reload failed"):
            service.serve()
    assert not _owner(home)
    assert _read(home, "swarm-result.json") == {
        "generation": "first", "instance_nonce": service.nonce,
        "state": "failed", "pending": [record.install_id],
    }


def test_nonzero_start_exit_releases_ticket_and_publishes_failure(
    home, running, monkeypatch,
):
    monkeypatch.setenv(_SWARM_GENERATION, "first")
    service = LocalService(home)
    # Dreaming now retries in the same process. Even the old exit code is terminal.
    monkeypatch.setattr(service, "_serve", lambda: 3)
    assert service.serve() == 3
    assert not _owner(home)
    assert _read(home, "swarm-result.json").get("state") == "failed"


def test_failed_terminal_write_preserves_the_service_exception(home, running, monkeypatch):

    monkeypatch.setenv(_SWARM_GENERATION, "first")
    service = LocalService(home)

    def fail():
        raise RuntimeError("assembly failed")

    def unavailable(*args, **kwargs):
        raise PermissionError("result unavailable")

    monkeypatch.setattr(service, "_serve", fail)
    monkeypatch.setattr(service_module, "_publish_swarm", unavailable)
    with pytest.raises(RuntimeError, match="assembly failed"):
        service.serve()
    assert not _owner(home)


def test_borrowed_bridge_stop_is_scoped_to_executable_and_service(home, monkeypatch):
    existing = discovery.Discovery(os.getpid(), 42, 1, "nonce", home.canonical, 1)
    monkeypatch.setattr(discovery, "live_discovery", lambda _: existing)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(home.root / "v1" / "workswarm.exe"))
    lock = _bridge_lock(existing)
    assert not _bridge_retired(home, lock)
    with ExitStack() as worker:
        discovery.ensure_service(home, swarm_worker=worker)
        assert not _bridge_retired(home, lock)
    assert _bridge_retired(home, lock)
    other = replace(existing, instance_nonce="next")
    assert not _bridge_retired(home, _bridge_lock(other))
    monkeypatch.setattr(sys, "executable", str(home.root / "v2" / "workswarm.exe"))
    assert not _bridge_retired(home, _bridge_lock(existing))
    monkeypatch.setattr(sys, "frozen", False)
    assert not _bridge_retired(home, _bridge_lock(existing))


def test_bad_worker_argument_does_not_claim_a_standalone_home(home):
    with pytest.raises(TypeError, match="ExitStack"):
        discovery.ensure_service(home, swarm_worker=True)
    assert not _swarm_managed(home)


def test_worker_dying_during_its_own_install_does_not_suspend_swarm(home, monkeypatch):
    marker = home.run_dir / _SWARM_SESSION
    marker.write_text('{"generation":"first"}', encoding="utf-8")
    issue = install.step_token

    def expire_worker(directory, record):
        token = issue(directory, record)
        marker.write_text('{"generation":"next"}', encoding="utf-8")
        return token

    service = discovery.Discovery(os.getpid(), 42, 1, "nonce", home.canonical, 1)
    monkeypatch.setattr(discovery, "live_discovery", lambda _: service)
    monkeypatch.setattr(install, "step_token", expire_worker)
    with file_lock(home.run_dir / "swarm-worker.lock"):
        result = install.connect(home, "jiuwenswarm", write_host_config=False)
    assert result.state == "incomplete" and result.install_id
    assert not _load_install(home, result.install_id).swarm_pending


@pytest.mark.parametrize("failure", ["revoke", "record"])
def test_connect_keeps_original_error_when_cleanup_fails(home, running, monkeypatch, failure):
    service = discovery.Discovery(os.getpid(), 42, 1, "nonce", home.canonical, 1)
    monkeypatch.setattr(discovery, "live_discovery", lambda _: service)
    issue = install.step_token

    def fail_cleanup(*args, **kwargs):
        raise OSError("secondary failure")

    def expire_worker(directory, record):
        token = issue(directory, record)
        (home.run_dir / _SWARM_SESSION).unlink()
        return token

    monkeypatch.setattr(install, "step_token", expire_worker)
    operation = "_revoke_install_token" if failure == "revoke" else "_update_record"
    with monkeypatch.context() as errors:
        errors.setattr(install, operation, fail_cleanup)
        result = install.connect(home, "codex", hooks=False)
    assert result.state == "incomplete" and "no longer accepting" in result.message
    key = result.install_id
    if failure == "revoke":
        assert _load_install(home, key).swarm_pending == "cleanup"
    else:
        token = (home.installs_dir / key / "token").read_text(encoding="utf-8").strip()
        store = LocalTokenStore(_token_db(home, _settings(home)))
        try:
            assert store.resolve(token) is None
        finally:
            store.close()
    assert not _suspend_clients(home, before_start=True)
    assert _load_install(home, key).swarm_pending == "paused"


def test_transport_error_does_not_suspend_a_live_worker(home, running, monkeypatch):
    service = discovery.Discovery(os.getpid(), 42, 1, "nonce", home.canonical, 1)

    def offline(*args):
        raise discovery.ServiceUnavailable("temporary failure")

    monkeypatch.setattr(discovery, "live_discovery", lambda _: service)
    monkeypatch.setattr(install, "step_token", offline)
    result = install.connect(home, "codex", hooks=False)
    assert result.state == "incomplete" and result.message == "temporary failure"
    assert not _load_install(home, result.install_id).swarm_pending


def test_disconnect_waits_for_reload_before_immediate_reconnect(home, monkeypatch):
    record, _ = _install(home)
    _, survivor = _install(home, "hermes")
    service = discovery.Discovery(os.getpid(), 42, 1, "nonce", home.canonical, 1)
    seen = []

    class Reloading:
        def __init__(self, instance, token):
            assert instance == service and token == survivor

        @staticmethod
        def reload():
            return {"target_generation": 2}

        @staticmethod
        def status():
            seen.append(len(seen))
            if len(seen) == 2:
                raise discovery.ServiceUnavailable("rebinding")
            return {"instance_nonce": "nonce", "reload_generation": seen[-1]}

    monkeypatch.setattr(discovery, "live_discovery", lambda _: service)
    monkeypatch.setattr(install, "ServiceClient", Reloading)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    assert not install.disconnect(home, record.install_id)
    assert seen == [0, 1, 2]


@pytest.mark.parametrize(("host", "profile"), [("dsh", "desktop"), ("codex", "")])
def test_pending_cleanup_reserves_instance_without_exposing_connection_actions(
    home, running, monkeypatch, host, profile,
):
    record, _ = _install(home, host, profile)
    monkeypatch.setenv(f"JIUWEN_{host.upper()}_HOME", record.instance.config_root)
    key = record.install_id
    raw = asdict(record.instance)
    result = scan.ProbeResult(host, raw, (), (), (), "found")
    report = scan.ScanReport([result], [], [])
    snapshot = portal_agents.scan_snapshot(report)
    with file_lock(home.installs_dir / key / "sync.lock"):
        assert _suspend_clients(home) == [key]
    pending = _load_install(home, key)
    assert pending.state == "connected" and pending.swarm_pending == "cleanup"
    for current in (True, False):
        cards = client_cards(snapshot, [pending], scan_current=current)
        card = next(c for c in cards if c["host"] == host and c["found"])
        assert card["status"] == "cleanup"
        assert card["target"] is None and "verify_target" not in card
    classified = scan.classify_results(home, report, scan.ScanGrant())[0]
    assert classified.state == "conflict" and classified.install_issue == "cleanup_incomplete"
    assert not classified.can_include
    assert portal_agents.run_action(home, "verify", key)["issues"] == ["target_changed"]
    for state in ("connected", "installing", "disconnected"):
        _update_record(home, record, state=state)
        with pytest.raises(ConflictError, match="complete Swarm cleanup"):
            install.step_install_id(
                home, host, capture=None, project="default", org="local",
                instance=record.instance, profile=profile,
            )
    assert _suspend_clients(home, retry_only=True) == []
    assert _load_install(home, key).swarm_pending == "paused"


def test_status_does_not_probe_worker_lock_but_a_mutation_checks_generation(home, monkeypatch):
    operator = PortalAgentConnections(
        home, lambda *_: True, stopping=threading.Event(), worker_generation=lambda: "old",
    )
    record, _ = _install(home)
    with monkeypatch.context() as polling:
        polling.setattr(_swarm, "_held", lambda *_: pytest.fail("unexpected lock probe"))
        assert operator.request({}, "op")["swarm_managed"]
    with pytest.raises(discovery.ServiceUnavailable):
        operator.request(
            {"action": "set_restore", "target": record.install_id, "swarm_restore": True}, "op",
        )
    assert not _load_install(home, record.install_id).swarm_restore


@pytest.mark.parametrize(
    ("host", "profile", "edition", "variable"),
    [
        ("dsh", "desktop", "", "JIUWEN_DSH_HOME"),
        ("hermes", "default", "", "JIUWEN_HERMES_HOME"),
        ("workbuddy", "", "community", "JIUWEN_WORKBUDDY_HOME"),
        ("workbuddy", "", "enterprise", "JIUWEN_CODEBUDDY_HOME"),
    ],
)
def test_restore_home_only_applies_to_current_operation(
    home, monkeypatch, host, profile, edition, variable,
):
    root = (home.root.parent / host).resolve()
    root.mkdir()
    ref = install.InstanceRef(host, str(root), profile=profile, edition=edition)
    record, _ = _install(home)
    approved = replace(record, host=host, instance=ref)
    monkeypatch.delenv(variable, raising=False)
    native_variable = NATIVE_HOST_HOMES.get(variable)
    if native_variable:
        monkeypatch.delenv(native_variable, raising=False)

    def probe(directory, item, stopping, **_kwargs):
        assert install.host_directory_matches(install.install_instance_ref(item))
        assert configured_host_home(variable) == str(root)
        assert not configured_host_home(variable, os.environ)
        raise ConflictError(message="probe failed")

    monkeypatch.setattr(_swarm_connections, "_resume_instance", probe)
    with pytest.raises(ConflictError, match="probe failed"):
        _resume(home, approved, threading.Event())
    assert not configured_host_home(variable)


@pytest.mark.parametrize("evidence", ["launcher", "macos_bundle"])
def test_resume_keeps_foreground_installation_evidence(home, tmp_path, monkeypatch, evidence):
    record, _ = _install(home)
    root = Path(record.instance.config_root)
    (root / "config.toml").touch()
    if evidence == "launcher":
        launcher = tmp_path / "bin" / "codex"
        launcher.parent.mkdir()
        launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        launcher.chmod(0o755)
        scan.save_scan_grant(home, scan.ScanGrant(launcher_overrides={
            scan.instance_key("codex", asdict(record.instance)): str(launcher),
        }))
    else:
        applications = tmp_path / "Applications"
        bundle = applications / "Codex.app"
        executable = bundle / "Contents" / "MacOS" / "codex"
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b"")
        executable.chmod(0o755)
        (bundle / "Contents" / "Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier": "com.openai.codex",
            "CFBundleExecutable": "codex",
        }))
        monkeypatch.setattr(
            _swarm_connections,
            "application_roots",
            lambda: (applications,),
        )
    monkeypatch.setattr(_swarm_connections, "_clients", lambda _home: ())
    monkeypatch.setattr(_swarm_connections, "live_discovery", lambda _home: None)
    monkeypatch.setattr(_swarm_connections, "_settings", lambda _home: {
        "memory_api": {"globals": {"continuity_connectors": {
            record.connector_id: {
                "enabled": True,
                "actor": asdict(record.actor),
                "source_app": "codex",
                "projects": [record.project],
            },
        }}},
    })

    with pytest.raises(ConflictError, match="service unavailable"):
        _resume(home, record, threading.Event())


@pytest.mark.parametrize(
    "change", ["sync", "project", "instance", "actor", "connector", "hooks", "consent"],
)
def test_restore_checks_grant_after_lock_and_uses_latest_sync_metadata(home, monkeypatch, change):
    record, _ = _install(home)
    _set_restore(home, record.install_id, True)
    assert not _suspend_clients(home)
    paused = _load_install(home, record.install_id)
    changes = {
        "sync": {"sync": {"interval": 300}},
        "project": {"project": "other"},
        "instance": {"instance": replace(record.instance, config_root=str(home.root))},
        "actor": {"actor": replace(record.actor, user="other")},
        "connector": {"connector_id": "other"},
        "hooks": {"hooks": not record.hooks},
        "consent": {"swarm_restore": False},
    }
    update = changes.get(change)
    assert update is not None, f"unknown grant change: {change}"
    fresh = _update_record(home, paused, **update)
    resumed = []
    monkeypatch.setattr(_swarm_connections, "_clients", lambda _: [paused])
    monkeypatch.setattr(
        _swarm_connections,
        "_resume",
        lambda _, item, stop, **_kwargs: resumed.append(item),
    )
    _restore_clients(home, threading.Event())
    assert resumed == ([fresh] if change == "sync" else [])


def test_suspend_excludes_swarm_and_blocks_scan_even_for_included_clients(home, monkeypatch):
    record, token = _install(home)
    own, own_token = _install(home, "jiuwenswarm")
    assert not _suspend_clients(home)
    store = LocalTokenStore(_token_db(home, _settings(home)))
    try:
        assert store.resolve(token) is None
        assert store.resolve(own_token).actor == own.actor
    finally:
        store.close()
    paused = _load_install(home, record.install_id)
    assert paused.swarm_pending == "paused" and not paused.swarm_restore
    assert _load_install(home, own.install_id) == own
    result = scan.ProbeResult(
        host="codex", instance={"config_root": record.instance.config_root},
        evidence=(), memory_roots=(), importable=(), state="found",
    )
    key = scan.instance_key("codex", asdict(record.instance))
    grant = scan.ScanGrant(allowed=True, included=(key,))
    assert _blocking_reason([paused], result, grant)[0] == "suspended"
    assert not _blocking_reason([paused], result, grant, allow_suspended=True)[0]
    monkeypatch.setattr(_swarm_connections, "_resume", lambda *_: pytest.fail("no consent"))
    _restore_clients(home, threading.Event())
    assert not _suspend_clients(home)


def test_conflict_retries_without_overwriting_user_changes_or_leaving_access(home):
    record, token = _install(home)
    writer = install.HOSTS["codex"].mcp_writer()
    entries = writer.merge(_host_install(home, record))
    _update_record(home, record, entries=[_entry_record(e) for e in entries])
    config = home.root.parent / "codex" / "config.toml"
    original = config.read_text(encoding="utf-8")
    edited = original.replace("command =", 'extra = "custom"\ncommand =')
    assert edited != original
    config.write_text(edited, encoding="utf-8")
    key = record.install_id
    _set_restore(home, key, True)
    assert _suspend_clients(home) == [key]
    assert config.read_text(encoding="utf-8") == edited
    pending = _load_install(home, key)
    assert pending.swarm_pending == "cleanup" and pending.swarm_restore
    store = LocalTokenStore(_token_db(home, _settings(home)))
    try:
        assert store.resolve(token) is None
    finally:
        store.close()
    config.write_text(original, encoding="utf-8")
    assert _suspend_clients(home, retry_only=True) == []
    assert _load_install(home, key).swarm_pending == "paused"
    install.disconnect(home, key)
    removed = _load_install(home, key)
    assert not removed.swarm_restore and not removed.swarm_pending


def test_restore_replacement_requires_target_and_token_for_pending_cleanup(home, monkeypatch):
    record, _ = _install(home)
    _set_restore(home, record.install_id, True)
    pending = _update_record(
        home,
        _load_install(home, record.install_id),
        state=install.STATE_DISCONNECTED,
        worker_scoped=False,
        entries=[{"path": str(home.root.parent / "codex" / "config.toml")}],
        swarm_pending="cleanup",
    )
    resumed = []
    monkeypatch.setattr(_swarm_connections, "_clients", lambda _: [pending])

    def resume(_home, current, _stopping, *, replacement_token=""):
        resumed.append((current.install_id, replacement_token))
        return True

    monkeypatch.setattr(_swarm_connections, "_resume", resume)

    assert _restore_clients(home, threading.Event()) == {}
    assert resumed == []

    restored = _restore_clients(
        home,
        threading.Event(),
        target=record.install_id,
        replacement_token="a" * 64,
    )

    assert restored.keys() == {record.install_id}
    assert resumed == [(record.install_id, "a" * 64)]


@pytest.mark.parametrize("cleanup_failure", [False, True])
def test_confirmed_restore_retires_other_disconnected_records(
    home, monkeypatch, cleanup_failure,
):
    previous, _ = _install(home, "dsh", "web")
    previous = _update_record(
        home,
        previous,
        state=install.STATE_DISCONNECTED,
        entries=[],
        worker_scoped=False,
    )
    other = replace(previous, install_id="dsh-2222222222222222")
    _write_record(home, other)
    current_id = "dsh-1111111111111111"
    current = replace(
        previous,
        install_id=current_id,
        connector_id=current_id,
        actor=replace(previous.actor, agent=current_id),
        state=install.STATE_DISCONNECTED,
        sync={"enabled": True, "interval": 120},
        hooks=True,
        entries=[],
        worker_scoped=False,
        swarm_pending="paused",
        swarm_restore=True,
        replacement_record_ids=(),
    )
    _write_record(home, current)
    ref = install.InstanceRef(
        "dsh", previous.instance.config_root, profile="web",
    )
    checked = install.ReplacementCheck(
        items=(ReplacementItem(
            "mcp",
            str(Path(previous.instance.config_root) / "profiles" / "web" / "cordis.patch.yml"),
            "jiuwen-memory",
            {"url": "http://old.example/mcp"},
        ),),
        token="e" * 64,
        record_ids=(previous.install_id, other.install_id),
    )
    observed = {}

    monkeypatch.setattr(
        _swarm_connections,
        "_restore_prerequisites",
        lambda _home, _install, _stopping: (ref, SimpleNamespace()),
    )
    monkeypatch.setattr(
        _swarm_connections,
        "replacement_check",
        lambda _home, _host, _ref, **_kwargs: checked,
    )
    if cleanup_failure:
        real_rmtree = install.shutil.rmtree

        def fail_retire(path, *args, **kwargs):
            if path == home.installs_dir / previous.install_id:
                raise OSError("cleanup failed")
            return real_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(
            install.shutil,
            "rmtree",
            fail_retire,
        )

    class Client:
        def __init__(self, *_args, **_kwargs):
            pass

        @staticmethod
        def post(*_args, **_kwargs):
            return 200, {}

    monkeypatch.setattr(_swarm_connections, "ServiceClient", Client)

    def write_hosts(_home, writing, *, replacements=(), commit=None):
        observed["replacements"] = replacements
        observed["record_ids"] = _load_install(home, writing.install_id).replacement_record_ids
        if commit:
            commit([])
        return SimpleNamespace(entries=())

    monkeypatch.setattr(_swarm_connections, "step_hosts", write_hosts)

    assert _resume_instance(
        home, current, threading.Event(), replacement_token=checked.token,
    )
    assert observed == {
        "replacements": checked.items,
        "record_ids": checked.record_ids,
    }
    restored = _load_install(home, current_id)
    assert restored is not None and restored.state == install.STATE_CONNECTED
    assert not (home.installs_dir / other.install_id).exists()
    if cleanup_failure:
        assert (home.installs_dir / previous.install_id).exists()
        assert restored.replacement_record_ids == (previous.install_id,)
    else:
        assert not (home.installs_dir / previous.install_id).exists()
        assert restored.replacement_record_ids == ()
    token = (home.installs_dir / current_id / "token").read_text(encoding="utf-8").strip()
    store = LocalTokenStore(_token_db(home, _settings(home)))
    try:
        assert store.resolve(token) is not None
    finally:
        store.close()
    assert (
        restored.install_id,
        restored.actor,
        restored.project,
        restored.sync,
        restored.hooks,
        restored.capture,
        restored.swarm_restore,
    ) == (
        current_id,
        current.actor,
        current.project,
        current.sync,
        current.hooks,
        current.capture,
        current.swarm_restore,
    )


@pytest.mark.parametrize("pending", ["paused", "cleanup"])
def test_confirmed_restore_rejects_disappeared_plan(home, monkeypatch, pending):
    record, token = _install(home)
    current = _update_record(
        home, record, state=install.STATE_DISCONNECTED, swarm_pending=pending,
        swarm_restore=True, worker_scoped=False,
    )
    config = home.root.parent / "codex" / "config.toml"
    config.write_text('model = "keep"\n', encoding="utf-8")
    before = config.read_bytes()
    monkeypatch.setattr(
        _swarm_connections, "_restore_prerequisites",
        lambda *_args: (current.instance, object()),
    )
    monkeypatch.setattr(_swarm_connections, "_check_restore_config", lambda *_args: None)
    monkeypatch.setattr(_swarm_connections, "step_token", Mock())
    monkeypatch.setattr(_swarm_connections, "step_hosts", Mock())

    assert not _resume_instance(home, current, threading.Event(), replacement_token="a" * 64)
    assert _load_install(home, current.install_id) == current
    assert config.read_bytes() == before
    assert (home.installs_dir / current.install_id / "token").read_text().strip() == token
    _swarm_connections.step_token.assert_not_called()
    _swarm_connections.step_hosts.assert_not_called()


@pytest.mark.parametrize("failure", ["record", "stop"])
def test_confirmed_restore_rolls_back_before_commit(home, monkeypatch, failure):
    record, _ = _install(home)
    record = _update_record(
        home, record, state=install.STATE_DISCONNECTED, worker_scoped=False,
        swarm_restore=True, swarm_pending="paused", entries=[],
    )
    config = home.root.parent / "codex" / "config.toml"
    config.write_text(
        'model = "keep"\n[mcp_servers.jiuwen-memory]\nurl = "http://old.example/mcp"\n',
        encoding="utf-8",
    )
    before = config.read_bytes()
    checked = install.replacement_check(home, "codex", record.instance, restoring=record)
    assert checked is not None
    monkeypatch.setattr(
        _swarm_connections, "_restore_prerequisites", lambda *_: (record.instance, object()),
    )
    monkeypatch.setattr(install, "check_bridge", lambda *_: None)
    client = Mock()
    client.return_value.post.return_value = (200, {})
    monkeypatch.setattr(_swarm_connections, "ServiceClient", client)
    original_update = _swarm_connections._update_record
    stopping = threading.Event()

    def update(*args, **kwargs):
        if kwargs.get("state") == install.STATE_CONNECTED and failure == "record":
            raise OSError("cannot write connection")
        return original_update(*args, **kwargs)

    monkeypatch.setattr(_swarm_connections, "_update_record", update)
    if failure == "stop":
        writer = install.HOSTS["codex"].mcp_writer()
        verify = writer.verify

        def verify_then_stop(host_install):
            result = verify(host_install)
            stopping.set()
            return result

        monkeypatch.setattr(writer, "verify", verify_then_stop)
        spec = install.HOSTS["codex"]
        monkeypatch.setitem(install.HOSTS, "codex", replace(spec, mcp_writer=lambda: writer))

    with pytest.raises((OSError, ConflictError)):
        _resume_instance(home, record, stopping, replacement_token=checked.token)

    assert config.read_bytes() == before
    restored = _load_install(home, record.install_id)
    assert restored.state == install.STATE_DISCONNECTED
    assert restored.swarm_restore
    token = (home.installs_dir / record.install_id / "token").read_text().strip()
    store = LocalTokenStore(_token_db(home, _settings(home)))
    try:
        assert store.resolve(token) is None
    finally:
        store.close()


def test_restore_waiting_for_confirmation_does_not_block_other_clients(home, monkeypatch):
    first_record, _ = _install(home)
    second_record, _ = _install(home, "hermes")
    _set_restore(home, first_record.install_id, True)
    _set_restore(home, second_record.install_id, True)
    first = _update_record(
        home,
        _load_install(home, first_record.install_id),
        state=install.STATE_DISCONNECTED,
        swarm_pending="paused",
    )
    second = _update_record(
        home,
        _load_install(home, second_record.install_id),
        state=install.STATE_DISCONNECTED,
        swarm_pending="paused",
    )
    resumed = []
    monkeypatch.setattr(_swarm_connections, "_clients", lambda _: [first, second])

    def resume(_home, current, _stopping, **_kwargs):
        resumed.append(current.install_id)
        return current.install_id == second.install_id

    monkeypatch.setattr(_swarm_connections, "_resume", resume)

    restored = _restore_clients(home, threading.Event())

    assert resumed == [first.install_id, second.install_id]
    assert restored.keys() == {second.install_id}


def test_status_surfaces_pending_restore_replacement_confirmation(home, monkeypatch):
    record, _ = _install(home)
    _set_restore(home, record.install_id, True)
    pending = _update_record(
        home,
        _load_install(home, record.install_id),
        state=install.STATE_DISCONNECTED,
        swarm_pending="cleanup",
    )
    confirmation = {
        "host": pending.host,
        "target": portal_agents.probe_target("codex", asdict(pending.instance)),
        "items": [{
            "layer": "mcp",
            "action": "replace",
            "name": "jiuwen-memory",
            "path": str(home.root.parent / "codex" / "config.toml"),
        }],
        "replacement_token": "b" * 64,
        "operation": "restore",
        "install_id": pending.install_id,
        "variant": "",
    }
    monkeypatch.setattr(
        portal_agents,
        "restore_replacement_confirmation",
        lambda _home, current: confirmation if current.install_id == pending.install_id else None,
    )
    manager = PortalAgentConnections(
        home,
        lambda *_: True,
        stopping=threading.Event(),
        worker_generation=lambda: "generation",
    )

    status = manager.request({}, None)

    assert status["confirmation"] == confirmation
    assert "replacement_required" in status["issues"]
    assert status["swarm_pending"] == [{
        "host": pending.host,
        "target": pending.install_id,
        "state": "cleanup",
    }]


def test_recovery_rechecks_client_and_supports_operator_opt_out(home, monkeypatch):
    record, _ = _install(home)
    operator = PortalAgentConnections(
        home, lambda user, _: user == "op", stopping=threading.Event(),
        worker_generation=lambda: generation,
    )
    consent = {"action": "set_restore", "target": record.install_id, "swarm_restore": True}
    generation = ""
    with pytest.raises(ValidationError):
        operator.request(consent, "op")
    generation = "first"
    (home.run_dir / _SWARM_SESSION).write_text('{"generation":"first"}', encoding="utf-8")
    with file_lock(home.run_dir / "swarm-worker.lock"):
        _check_recovery(home, monkeypatch, operator, record, consent)


def _check_recovery(home, monkeypatch, operator, record, consent):
    with pytest.raises(PermissionDeniedError):
        operator.request(consent, "client")
    with pytest.raises(ValidationError):
        portal_action({**consent, "swarm_restore": "false"})
    assert operator.request(consent, "op")["swarm_restore"] == [record.install_id]
    assert not _suspend_clients(home)
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(home.root.parent / "another-client"))
    _restore_clients(home, threading.Event())
    status = operator.request({}, "op")
    assert status["swarm_pending"] == [
        {"host": record.host, "target": record.install_id, "state": "restore_failed"}
    ]
    assert not operator.request({**consent, "swarm_restore": False}, "op")["swarm_pending"]
    assert "swarm_pending" not in operator.request({}, "client")


def test_preflight_fails_closed_and_still_cleans_other_hosts(home, monkeypatch):
    first, _ = _install(home)
    second, _ = _install(home, "hermes")
    revoke = _revoke_install_token

    def fail_one(directory, client):
        if client.install_id == first.install_id:
            raise OSError("test revocation failure")
        revoke(directory, client)

    monkeypatch.setattr(install, "_revoke_install_token", fail_one)
    with pytest.raises(ConflictError):
        _suspend_clients(home, before_start=True)
    assert _load_install(home, first.install_id).swarm_pending == "cleanup"
    assert _load_install(home, second.install_id).swarm_pending == "paused"


@pytest.mark.parametrize(
    ("consented", "state", "saved"),
    [
        (True, "complete", True), (True, "partial", True),
        (False, "complete", False), (True, "incomplete", False),
    ],
)
def test_only_successful_selected_connection_saves_consent(
    home, running, monkeypatch, consented, state, saved
):
    record, _ = _install(home)
    instance = {"config_root": record.instance.config_root}
    found = scan.ProbeResult("codex", instance, (), (), (), "found")
    target = portal_agents.probe_target("codex", instance)
    outcome = scan.ConnectOutcome("key", "codex", record.install_id, state)
    monkeypatch.setattr(portal_agents, "probe_all", lambda _: scan.ScanReport([found], [], []))
    monkeypatch.setattr(portal_agents, "connect_results", lambda *a, **kw: [outcome])
    portal_agents.run_action(home, "connect", target, swarm_restore=consented)
    assert _load_install(home, record.install_id).swarm_restore is saved


def _codex_before_stop(home):
    root = home.root.parent / "codex"
    (root / "config.toml").write_text('model = "keep"\n', encoding="utf-8")
    record, _ = _install(home)
    launch = _host_install(home, record)
    spec = install.HOSTS.get("codex")
    assert spec is not None
    entries = spec.mcp_writer().merge(launch) + spec.skill_writer().merge(launch)
    entries.extend(spec.hook_writer().merge(launch))
    return _update_record(home, record, hooks=True, entries=[_entry_record(e) for e in entries])


@pytest.mark.parametrize("action", ["disconnect", "exit_with_restore", "exit_without_restore"])
def test_codex_releases_skill_with_disconnected_legacy_owner(home, action):
    record = _codex_before_stop(home)
    root = home.root.parent / "codex"
    directory = root / "skills" / "jiuwen-memory"
    marker = directory / ".jiuwen-memory.json"
    old_id = "codex-1111111111111111"
    _update_record(
        home, replace(record, install_id=old_id),
        state=install.STATE_DISCONNECTED, entries=[], worker_scoped=False,
    )
    manifest = json.loads(marker.read_bytes())
    manifest.get("install_ids").append(old_id)
    marker.write_text(json.dumps(manifest), encoding="utf-8")
    restore = action == "exit_with_restore"
    _set_restore(home, record.install_id, restore)

    if action == "disconnect":
        assert not install.disconnect(home, record.install_id)
    else:
        assert not _suspend_clients(home)

    assert not directory.exists()
    assert (root / "config.toml").read_text(encoding="utf-8").strip() == 'model = "keep"'
    current = _load_install(home, record.install_id)
    assert current.swarm_restore == restore
    assert current.swarm_pending == ("" if action == "disconnect" else "paused")


@pytest.mark.parametrize("blocked", ["instance", "sync", "config"])
def test_shutdown_waits_for_temporary_lock_and_releases_it(home, runtime, monkeypatch, blocked):
    local, server = runtime
    waiting = ExitStack()
    sleeps = []

    def stop():
        record = _codex_before_stop(home)
        server.key = record.install_id
        _set_restore(home, record.install_id, True)
        if blocked == "instance":
            with install.lock_instances(home, (record.instance,)):
                pass
            path = next(home.run_dir.glob("agent-*.lock"))
        elif blocked == "sync":
            path = home.installs_dir / record.install_id / "sync.lock"
        else:
            path = home.root.parent / "codex" / "config.toml.lock"
        waiting.enter_context(file_lock(path))
        local.request_stop()

    def release(interval):
        sleeps.append(interval)
        waiting.close()

    monkeypatch.setattr(locks, "time", SimpleNamespace(monotonic=time.monotonic, sleep=release))
    server.start.side_effect = stop
    with waiting:
        assert local.serve() == 0
    assert len(sleeps) == 1
    assert _read(home, "swarm-result.json").get("pending") == []
    paused = _load_install(home, server.key)
    assert paused.swarm_pending == "paused" and paused.swarm_restore and not paused.entries


@pytest.mark.parametrize("blocked", ["read", "replace", "skill", "manifest", "hooks", "edited"])
def test_shutdown_rechecks_codex_ownership_after_sharing_violation(home, monkeypatch, blocked):
    record = _codex_before_stop(home)
    root = home.root.parent / "codex"
    config = root / "config.toml"
    skill = root / "skills" / "jiuwen-memory" / "SKILL.md"
    marker = skill.with_name(".jiuwen-memory.json")
    hooks = root / "hooks.json"
    targets = {
        "read": (Path, "read_bytes", config), "replace": (os, "replace", config),
        "skill": (Path, "unlink", skill), "manifest": (Path, "unlink", marker),
        "hooks": (Path, "read_text", hooks), "edited": (os, "replace", config),
    }
    owner, name, target = targets.get(blocked)
    original = getattr(owner, name)
    waits = []
    edited = config.read_text(encoding="utf-8").replace("command =", 'extra = "custom"\ncommand =')

    def once(*args, **kwargs):
        if args[-1] == target and not waits:
            error = PermissionError("sharing violation")
            error.winerror = 32
            raise error
        return original(*args, **kwargs)

    def release(interval):
        waits.append(interval)
        if blocked == "edited":
            config.write_text(edited, encoding="utf-8")

    monkeypatch.setattr(owner, name, once)
    monkeypatch.setattr(locks, "time", SimpleNamespace(monotonic=time.monotonic, sleep=release))
    with _cleanup_window(time.monotonic() + 2):
        pending = _suspend_clients(home)
    assert len(waits) == 1
    assert not skill.exists() and not marker.exists() and not hooks.exists()
    current = _load_install(home, record.install_id)
    if blocked == "edited":
        assert pending == [record.install_id] and current.swarm_pending == "cleanup"
        assert config.read_text(encoding="utf-8") == edited
    else:
        assert not pending and current.swarm_pending == "paused" and not current.swarm_restore
        assert config.read_text(encoding="utf-8").strip() == 'model = "keep"'


def _swarm_client(home, monkeypatch, host, variant, *, hooks=False):
    profile = variant if host in {"hermes", "dsh"} else ""
    edition = variant if host == "workbuddy" else ""
    directory = "codebuddy" if edition == "enterprise" else host
    root = home.root.parent / directory
    root.mkdir(exist_ok=True)
    monkeypatch.setenv(f"JIUWEN_{directory.upper()}_HOME", str(root))
    if profile:
        (root / "profiles" / profile).mkdir(parents=True)
    ref = install.InstanceRef(
        host, str(root), profile=profile, edition=edition, scope="user" if edition else "",
    )
    record = install.step_install_id(
        home, host, capture=None, project="default", org="local", instance=ref,
        worker_scoped=True, hooks=hooks, profile=profile, edition=edition, scope=ref.scope,
    )
    token = install.step_token(home, record)
    return _update_record(home, record, state=install.STATE_CONNECTED), token


def test_restore_checks_retired_hooks_before_rotating_token(home, monkeypatch):
    record, token = _swarm_client(home, monkeypatch, "codex", "")
    client = _prepare_restore(home, record, monkeypatch)
    old = replace(_host_install(home, record), install_id="codex-0000000000000000")
    install.HOSTS["codex"].mcp_writer().merge(old)
    hooks = Path(record.instance.config_root) / "hooks.json"
    hooks.write_text('{"hooks": null}', encoding="utf-8")

    assert not _restore_clients(home, threading.Event())
    client.assert_not_called()
    secret = home.installs_dir / record.install_id / "token"
    assert secret.read_text(encoding="utf-8").strip() == token
    hooks.unlink()
    assert record.install_id in _restore_clients(home, threading.Event())


@pytest.mark.parametrize(("host", "variant"), [
    ("codex", ""), ("hermes", "default"), ("hermes", "work"), ("dsh", "web"), ("dsh", "desktop"),
    ("workbuddy", "community"), ("workbuddy", "enterprise"),
])
@pytest.mark.parametrize("change", ["unchanged", "edited", "removed", "renamed"])
def test_swarm_rechecks_mcp_after_sharing_violation(home, monkeypatch, host, variant, change):
    record, _ = _swarm_client(home, monkeypatch, host, variant)
    entries = install.HOSTS[host].mcp_writer().merge(_host_install(home, record))
    _update_record(home, record, entries=[_entry_record(e) for e in entries])
    path = entries[0].path
    field = b"jiuwen-memory" if change == "renamed" else b"jiuwen_memory_adapter.continuity.mcp"
    edited = path.read_bytes().replace(field, b"custom_mcp")
    assert b"custom_mcp" in edited
    unrelated = {"codex": b"other = true", "dsh": b"- name: other\n"}.get(host, b'{"other": true}')
    method = "read_text" if host == "hermes" else "read_bytes"
    read = getattr(Path, method)
    waits = []

    def busy_once(file, *args, **kwargs):
        if file == path and not waits:
            error = PermissionError("sharing violation")
            error.winerror = 32
            raise error
        return read(file, *args, **kwargs)

    def release(interval):
        waits.append(interval)
        if change in {"edited", "renamed"}:
            path.write_bytes(edited)
        elif change == "removed":
            path.write_bytes(unrelated)

    monkeypatch.setattr(Path, method, busy_once)
    monkeypatch.setattr(locks, "time", SimpleNamespace(monotonic=time.monotonic, sleep=release))
    with _cleanup_window(time.monotonic() + 2):
        pending = _suspend_clients(home)
    assert len(waits) == 1
    current = _load_install(home, record.install_id)
    if change in {"edited", "renamed"}:
        assert pending == [record.install_id] and current.swarm_pending == "cleanup"
        assert path.read_bytes() == edited
        path.write_bytes(unrelated)
        assert not _suspend_clients(home, retry_only=True)
        current = _load_install(home, record.install_id)
    else:
        assert not pending
    assert current.swarm_pending == "paused" and not current.entries
    if change != "unchanged":
        assert path.read_bytes() == unrelated


def _prepare_restore(home, record, monkeypatch):
    install.step_connector(home, record)
    _set_restore(home, record.install_id, True)
    assert not _suspend_clients(home)
    host = record.host
    found = scan.ProbeResult(host, asdict(record.instance), (), (), (), "found")
    spec = install.HOSTS[host]
    monkeypatch.setitem(install.HOSTS, host, replace(spec, probe=lambda view: [found]))
    monkeypatch.setattr(_swarm_connections, "live_discovery", lambda _: object())
    client = Mock()
    client.return_value.post.return_value = (200, {})
    monkeypatch.setattr(_swarm_connections, "ServiceClient", client)
    monkeypatch.setattr(install, "check_bridge", lambda *_: None)
    return client


def test_manual_disconnect_continues_past_busy_skill_manifest(home, monkeypatch):
    record = _codex_before_stop(home)
    root = home.root.parent / "codex"
    marker = root / "skills/jiuwen-memory/.jiuwen-memory.json"
    original = marker.read_bytes()
    read_text = Path.read_text

    def busy_manifest(path, *args, **kwargs):
        if path == marker:
            error = PermissionError("manifest in use")
            error.winerror = 32
            raise error
        return read_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", busy_manifest)
        kept = install.disconnect(home, record.install_id)
    assert kept and all(entry.layer == "skill" for entry in kept)
    assert "jiuwen-memory" not in (root / "config.toml").read_text(encoding="utf-8")
    assert not (root / "hooks.json").exists()
    assert marker.read_bytes() == original
    assert _load_install(home, record.install_id).state == install.STATE_DISCONNECTED
    assert not install.disconnect(home, record.install_id)


@pytest.mark.parametrize("scenario", ["released", "busy", "denied", "invalid"])
def test_restore_retries_busy_shared_skill_manifest(home, monkeypatch, scenario):
    record, token = _swarm_client(home, monkeypatch, "dsh", "desktop")
    peer, _ = _swarm_client(home, monkeypatch, "dsh", "web")
    host_install = _host_install(home, peer)
    entries = [
        *install.HOSTS["dsh"].mcp_writer().merge(host_install),
        *skill_module.MemorySkillWriter.merge(host_install),
    ]
    _update_record(home, peer, worker_scoped=False, entries=[_entry_record(e) for e in entries])
    client = _prepare_restore(home, record, monkeypatch)
    root = Path(record.instance.config_root)
    marker = root / "skills/jiuwen-memory/.jiuwen-memory.json"
    original = marker.read_bytes()
    skill = marker.with_name("SKILL.md")
    content = skill.read_bytes()
    peer_config = root / "profiles/web/cordis.patch.yml"
    peer_content = peer_config.read_bytes()
    desktop_config = root / "profiles/desktop/cordis.patch.yml"
    if scenario == "invalid":
        marker.write_bytes(b"invalid json")
    read_text = Path.read_text
    attempts = []

    def read_manifest(path, *args, **kwargs):
        if path == marker:
            attempts.append(path)
            if scenario != "invalid" and (scenario != "released" or len(attempts) == 1):
                error = PermissionError("manifest in use")
                error.winerror = 5 if scenario == "denied" else 32
                raise error
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_manifest)
    stopping = Mock(spec=threading.Event)
    stopping.is_set.return_value = False
    stopping.wait.return_value = False
    restored = _restore_clients(home, stopping)
    if scenario == "released":
        assert record.install_id in restored
        assert stopping.wait.call_count == 1
        client.assert_called_once()
        assert set(json.loads(marker.read_bytes())["install_ids"]) == {
            peer.install_id, record.install_id,
        }
        assert _load_install(home, record.install_id).state == install.STATE_CONNECTED
    else:
        assert not restored
        client.assert_not_called()
        assert len(attempts) == (3 if scenario == "busy" else 1)
        assert stopping.wait.call_count == (2 if scenario == "busy" else 0)
        assert _load_install(home, record.install_id).swarm_pending == "restore_failed"
        assert not desktop_config.exists()
        secret = home.installs_dir / record.install_id / "token"
        assert secret.read_text(encoding="utf-8").strip() == token
        assert marker.read_bytes() == (b"invalid json" if scenario == "invalid" else original)
    assert skill.read_bytes() == content
    assert peer_config.read_bytes() == peer_content
    assert _load_install(home, peer.install_id).state == install.STATE_CONNECTED


@pytest.mark.parametrize(("host", "variant", "filename", "content"), [
    ("codex", "", "config.toml", "[[["),
    ("codex", "", "config.toml", '[mcp_servers.jiuwen-memory]\ncommand = "custom"'),
    ("codex", "", "hooks.json", '{"hooks": null}'),
    ("hermes", "default", "config.yaml", "mcp_servers: null"),
    ("hermes", "default", "config.yaml", "mcp_servers: {}\nmcpServers: {jiuwen-memory: {}}"),
    ("dsh", "web", "profiles/web/cordis.patch.yml", "{}"),
    ("workbuddy", "community", "mcp.json", '{"mcpServers":null}'),
    ("workbuddy", "enterprise", "mcp.json", '{"mcpServers":{},"mcpServers":{}}'),
    ("codex", "", "config.toml", None),
    ("hermes", "work", "profiles/work/config.yaml", None),
    ("dsh", "desktop", "profiles/desktop/cordis.patch.yml", None),
    ("workbuddy", "community", "mcp.json", None),
])
def test_restore_checks_config_before_rotating_revoked_token(
    home, monkeypatch, host, variant, filename, content,
):
    record, token = _swarm_client(home, monkeypatch, host, variant, hooks=filename == "hooks.json")
    path = Path(record.instance.config_root) / filename
    if content is None:
        # A client can flush a renamed copy from its cache after shutdown.
        entries = install.HOSTS[host].mcp_writer().merge(_host_install(home, record))
        _update_record(home, record, entries=[_entry_record(e) for e in entries])
        content = path.read_text(encoding="utf-8").replace("jiuwen-memory", "custom")
        assert "custom" in content
    client = _prepare_restore(home, record, monkeypatch)
    path.write_text(content, encoding="utf-8")
    assert not _restore_clients(home, threading.Event())
    client.assert_not_called()
    expected = "paused" if host == "codex" and content.startswith(
        "[mcp_servers.jiuwen-memory]"
    ) else "restore_failed"
    assert _load_install(home, record.install_id).swarm_pending == expected
    assert path.read_text(encoding="utf-8") == content
    secret = home.installs_dir / record.install_id / "token"
    assert secret.read_text(encoding="utf-8").strip() == token
    path.unlink()
    assert record.install_id in _restore_clients(home, threading.Event())
    assert secret.read_text(encoding="utf-8").strip() != token


@pytest.mark.parametrize(("scenario", "attempts", "waits"), [
    ("released", 2, 1), ("busy", 3, 2), ("stopping", 1, 1),
    ("denied", 1, 0), ("permission", 1, 0), ("invalid", 1, 0), ("conflict", 1, 0),
])
def test_restore_retries_only_busy_preflight(home, monkeypatch, scenario, attempts, waits):
    record, token = _install(home)
    client = _prepare_restore(home, record, monkeypatch)
    error = PermissionError("access denied")
    if scenario in {"released", "busy", "stopping"}:
        error.winerror = 32
    elif scenario == "denied":
        error.winerror = 5
    elif scenario == "invalid":
        error = ValueError("invalid configuration")
    elif scenario == "conflict":
        error = ConflictError(message="configuration changed")
    check = Mock(side_effect=[error] * (3 if scenario == "busy" else 1) + [None])
    monkeypatch.setattr(_swarm_connections, "replacement_check", check)
    stopping = Mock(spec=threading.Event)
    stopping.is_set.return_value = False
    stopping.wait.return_value = scenario == "stopping"
    restored = _restore_clients(home, stopping)
    assert check.call_count == attempts
    assert stopping.wait.call_count == waits
    if scenario == "released":
        assert record.install_id in restored
        client.assert_called_once()
    else:
        assert not restored
        client.assert_not_called()
        secret = home.installs_dir / record.install_id / "token"
        assert secret.read_text(encoding="utf-8").strip() == token


def _share_codex_skill(home, record):
    peer = replace(_host_install(home, record), install_id="codex-2222222222222222")
    return peer, skill_module.MemorySkillWriter.merge(peer)


@pytest.mark.parametrize("scenario", ["original", "updated", "changed_digest", "changed_owners"])
def test_startup_finishes_interrupted_skill_removal(home, monkeypatch, scenario):
    record = _codex_before_stop(home)
    _set_restore(home, record.install_id, True)
    directory = home.root.parent / "codex" / "skills" / "jiuwen-memory"
    marker = directory / ".jiuwen-memory.json"
    if scenario in {"updated", "changed_owners"}:
        source = home.root.parent / "updated.md"
        source.write_text("new shared Skill version", encoding="utf-8")
        with monkeypatch.context() as patch:
            patch.setattr(skill_module, "_source_path", lambda: source)
            peer, entries = _share_codex_skill(home, record)
        assert not skill_module.MemorySkillWriter.rollback(peer, entries)
        assert (directory / "SKILL.md").read_bytes() == source.read_bytes()
    original = Path.unlink

    def blocked(path, **kwargs):
        if path == marker:
            raise PermissionError("manifest in use")
        return original(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", blocked)
        assert _suspend_clients(home) == [record.install_id]
    assert not (directory / "SKILL.md").exists() and marker.is_file()
    changed = scenario.startswith("changed")
    if changed:
        manifest = json.loads(marker.read_bytes())
        if scenario == "changed_digest":
            manifest["content_digest"] = "0" * 64
        else:
            manifest.get("install_ids").append("codex-3333333333333333")
        marker.write_text(json.dumps(manifest), encoding="utf-8")
    before = marker.read_bytes()
    pending = _suspend_clients(home, before_start=True)
    assert pending == ([record.install_id] if changed else [])
    assert marker.exists() == directory.exists() == changed
    if changed:
        assert marker.read_bytes() == before
    else:
        paused = _load_install(home, record.install_id)
        assert paused.swarm_restore and paused.swarm_pending == "paused" and not paused.entries


@pytest.mark.parametrize("peer_stays", [True, False])
def test_cleanup_rechecks_shared_version_after_busy_body(home, monkeypatch, peer_stays):
    record = _codex_before_stop(home)
    body = home.root.parent / "codex" / "skills" / "jiuwen-memory" / "SKILL.md"
    marker = body.with_name(".jiuwen-memory.json")
    original = Path.unlink

    def blocked(path, **kwargs):
        if path == target:
            raise PermissionError("busy")
        return original(path, **kwargs)

    target = body
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", blocked)
        assert _suspend_clients(home) == [record.install_id]
    assert body.is_file()
    source = home.root.parent / "updated.md"
    source.write_text("updated by peer", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(skill_module, "_source_path", lambda: source)
        peer, entries = _share_codex_skill(home, record)
    if not peer_stays:
        assert not skill_module.MemorySkillWriter.rollback(peer, entries)
        target = marker
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", blocked)
            assert _suspend_clients(home, before_start=True) == [record.install_id]
        assert not body.exists() and marker.exists()
    assert not _suspend_clients(home, before_start=True)
    assert _load_install(home, record.install_id).swarm_pending == "paused"
    if peer_stays:
        assert json.loads(marker.read_bytes()).get("install_ids") == [peer.install_id]
        assert body.read_bytes() == source.read_bytes()
    else:
        assert not marker.exists()


def test_cleanup_checkpoint_failure_keeps_body_until_retry(home, monkeypatch):
    record = _codex_before_stop(home)
    body = home.root.parent / "codex" / "skills" / "jiuwen-memory" / "SKILL.md"
    marker = body.with_name(".jiuwen-memory.json")
    before = body.read_bytes(), marker.read_bytes()

    def fail_checkpoint(directory, item, **changes):
        if "entries" in changes:
            raise PermissionError("install record busy")
        return _update_record(directory, item, **changes)

    with monkeypatch.context() as patch:
        patch.setattr(install, "_update_record", fail_checkpoint)
        assert _suspend_clients(home) == [record.install_id]
    assert (body.read_bytes(), marker.read_bytes()) == before
    assert not _suspend_clients(home, before_start=True)
    assert not body.parent.exists()


@pytest.mark.parametrize("change", ["none", "body", "bad_manifest", "missing_body"])
def test_shared_skill_release_survives_mcp_write_failure(home, monkeypatch, change):
    record = _codex_before_stop(home)
    _set_restore(home, record.install_id, True)
    peer, entries = _share_codex_skill(home, record)
    body = entries[0].path
    marker = body.with_name(".jiuwen-memory.json")
    config = home.root.parent / "codex" / "config.toml"
    with monkeypatch.context() as patch:
        patch.setattr(codex_module, "_save_config", Mock(side_effect=PermissionError("MCP busy")))
        assert _suspend_clients(home) == [record.install_id]
    assert json.loads(marker.read_bytes()).get("install_ids") == [peer.install_id]
    assert "jiuwen-memory" in config.read_text(encoding="utf-8")
    if change == "body":
        body.write_text("user edits", encoding="utf-8")
    elif change == "bad_manifest":
        marker.write_text("{}", encoding="utf-8")
    elif change == "missing_body":
        body.unlink()
    before = marker.read_bytes(), body.read_bytes() if body.exists() else None

    pending = _suspend_clients(home, before_start=True)
    assert config.read_text(encoding="utf-8").strip() == 'model = "keep"'
    assert before == (marker.read_bytes(), body.read_bytes() if body.exists() else None)
    current = _load_install(home, record.install_id)
    if change == "none":
        assert not pending and current.swarm_pending == "paused" and not current.entries
        assert skill_module.MemorySkillWriter.verify(peer)
        resume = Mock()
        monkeypatch.setattr(_swarm_connections, "_resume", resume)
        _restore_clients(home, threading.Event())
        resume.assert_called_once()
    else:
        assert pending == [record.install_id] and current.swarm_pending == "cleanup"


def test_permanent_lock_uses_one_budget_and_cleanup_resumes_at_start(home, monkeypatch):
    record = _codex_before_stop(home)
    other, _ = _install(home, "hermes")
    now = 0.0

    def advance(interval):
        nonlocal now
        now += interval

    monkeypatch.setattr(locks, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    with file_lock(home.installs_dir / record.install_id / "sync.lock"):
        with file_lock(home.installs_dir / other.install_id / "sync.lock"):
            with _cleanup_window(0.06):
                assert set(_suspend_clients(home)) == {record.install_id, other.install_id}
    assert now == pytest.approx(0.06)
    assert _load_install(home, record.install_id).swarm_pending == "cleanup"
    assert not _suspend_clients(home, before_start=True)
    assert _load_install(home, record.install_id).swarm_pending == "paused"


def test_shutdown_retry_uses_time_left_after_drain(home, runtime, monkeypatch):
    local, server = runtime
    now = 100.0
    waiting = ExitStack()

    def advance(interval):
        nonlocal now
        now += interval

    def stop():
        record, _ = _install(home)
        server.key = record.install_id
        waiting.enter_context(file_lock(home.installs_dir / server.key / "sync.lock"))
        local.request_stop()
        # Simulate a slow drain before the cleanup phase requests stop again.
        advance(28.95)

    clock = SimpleNamespace(monotonic=lambda: now, sleep=advance, time=time.time)
    monkeypatch.setattr(locks, "time", clock)
    monkeypatch.setattr(service_module, "time", clock)
    server.start.side_effect = stop
    with waiting:
        assert local.serve() == 0
    assert now == pytest.approx(129.0)
    assert _read(home, "swarm-result.json").get("pending") == [server.key]


def test_locked_client_is_revoked_and_can_be_retried_by_operator(home, running):
    record, token = _install(home)
    key = record.install_id
    with file_lock(home.installs_dir / key / "sync.lock"):
        assert _suspend_clients(home) == [key]
        store = LocalTokenStore(_token_db(home, _settings(home)))
        try:
            assert store.resolve(token) is None
        finally:
            store.close()
    operator = PortalAgentConnections(
        home, lambda *_: True, stopping=threading.Event(), worker_generation=lambda: "first",
    )
    assert operator.request({}, "op")["swarm_pending"][0]["state"] == "cleanup"
    operator.request({"action": "retry_swarm"}, "op")
    deadline = time.monotonic() + 5
    while operator.busy and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not operator.busy
    assert not operator.request({}, "op")["swarm_pending"]
    assert _load_install(home, key).swarm_pending == "paused"


@pytest.mark.parametrize("restored", [True, False])
def test_portal_scan_retries_pending_cleanup_from_current_config(
    home, running, monkeypatch, restored,
):
    record = _codex_before_stop(home)
    config = home.root.parent / "codex" / "config.toml"
    original = config.read_bytes()
    config.write_text(
        original.decode("utf-8").replace(
            'args = ["-m", "jiuwen_memory_adapter.continuity.mcp"]',
            'args = ["-m", "changed.mcp"]',
        ),
        encoding="utf-8",
    )
    assert _suspend_clients(home) == [record.install_id]
    if restored:
        config.write_bytes(original)
    snapshot = {
        "at": time.time_ns(),
        "instances": [{
            "host": "codex",
            "instance": asdict(record.instance),
            "state": "found",
        }],
    }

    def run(_args, *, stdout, **_kwargs):
        stdout.write(json.dumps({"snapshot": snapshot, "issues": []}).encode())

    monkeypatch.setattr(portal_agents.subprocess, "run", run)
    monkeypatch.setattr("threading.Thread.start", lambda worker: worker.run())
    manager = PortalAgentConnections(
        home, lambda *_: True, stopping=threading.Event(), worker_generation=lambda: "first",
    )

    status = manager.request({"action": "scan"}, "op")

    card = next(client for client in status["clients"] if client["host"] == "codex")
    current = _load_install(home, record.install_id)
    if restored:
        assert not status["swarm_pending"]
        assert card["status"] != "cleanup"
        assert current.swarm_pending == "paused" and not current.entries
    else:
        assert status["swarm_pending"][0]["state"] == "cleanup"
        assert card["status"] == "cleanup"
        assert current.swarm_pending == "cleanup" and current.entries


def test_portal_scan_restores_only_an_explicitly_enabled_connection(
    home, running, monkeypatch,
):
    record = _codex_before_stop(home)
    _set_restore(home, record.install_id, True)
    config = home.root.parent / "codex" / "config.toml"
    original = config.read_bytes()
    config.write_text(
        original.decode("utf-8").replace(
            'args = ["-m", "jiuwen_memory_adapter.continuity.mcp"]',
            'args = ["-m", "changed.mcp"]',
        ),
        encoding="utf-8",
    )
    assert _suspend_clients(home) == [record.install_id]
    config.write_bytes(original)
    snapshot = {
        "at": time.time_ns(),
        "instances": [{
            "host": "codex",
            "instance": asdict(record.instance),
            "state": "found",
        }],
    }
    resumed = []

    def resume(_home, current, _stopping, *, replacement_token=""):
        assert not replacement_token
        resumed.append(current.install_id)
        current = _update_record(
            home, current, state=install.STATE_CONNECTED,
            mcp_check=VERIFIED, swarm_pending="", entries=[], worker_scoped=True,
            bridge_interpreter=sys.executable,
        )
        entries = install.HOSTS["codex"].mcp_writer().merge(_host_install(home, current))
        _update_record(home, current, entries=[_entry_record(entry) for entry in entries])

    def run(_args, *, stdout, **_kwargs):
        stdout.write(json.dumps({"snapshot": snapshot, "issues": []}).encode())

    monkeypatch.setattr(_swarm_connections, "_resume", resume)
    monkeypatch.setattr(portal_agents.subprocess, "run", run)
    monkeypatch.setattr("threading.Thread.start", lambda worker: worker.run())
    manager = PortalAgentConnections(
        home, lambda *_: True, stopping=threading.Event(), worker_generation=lambda: "first",
    )

    status = manager.request({"action": "scan"}, "op")

    assert resumed == [record.install_id]
    assert not status["swarm_pending"]
    current = _load_install(home, record.install_id)
    assert current.state == install.STATE_CONNECTED
    assert install.current_config_matches(home, current, current.instance)
    card = next(client for client in status["clients"] if client["host"] == "codex")
    assert card["status"] == "connected"


@pytest.mark.parametrize("invalid_output", [False, True])
def test_failed_portal_scan_does_not_retry_cleanup(home, running, monkeypatch, invalid_output):
    record = _codex_before_stop(home)
    config = home.root.parent / "codex" / "config.toml"
    original = config.read_bytes()
    config.write_text(
        original.decode("utf-8").replace(
            'args = ["-m", "jiuwen_memory_adapter.continuity.mcp"]',
            'args = ["-m", "changed.mcp"]',
        ),
        encoding="utf-8",
    )
    assert _suspend_clients(home) == [record.install_id]
    config.write_bytes(original)

    def run(_args, *, stdout, **_kwargs):
        if invalid_output:
            stdout.write(b'{"issues": [], "snapshot": {}}')
            return
        raise OSError("scan failed")

    monkeypatch.setattr(portal_agents.subprocess, "run", run)
    monkeypatch.setattr("threading.Thread.start", lambda worker: worker.run())
    manager = PortalAgentConnections(
        home, lambda *_: True, stopping=threading.Event(), worker_generation=lambda: "first",
    )

    status = manager.request({"action": "scan"}, "op")

    assert status["swarm_pending"][0]["state"] == "cleanup"
    assert _load_install(home, record.install_id).swarm_pending == "cleanup"


def test_scan_cleanup_does_not_resume_other_paused_clients(home, running, monkeypatch):
    pending = _codex_before_stop(home)
    other, _ = _install(home, "hermes")
    _set_restore(home, other.install_id, True)
    _update_record(
        home, other, state=install.STATE_DISCONNECTED, worker_scoped=False,
        swarm_pending="paused", entries=[],
    )
    _update_record(home, pending, swarm_pending="cleanup")
    resumed = []
    monkeypatch.setattr(_swarm_connections, "_resume", lambda _, item, stop: resumed.append(item))
    monkeypatch.setattr(
        portal_agents.subprocess, "run",
        lambda *args, stdout, **kwargs: stdout.write(
            json.dumps({"snapshot": {"at": time.time_ns(), "instances": []}, "issues": []}).encode()
        ),
    )
    monkeypatch.setattr("threading.Thread.start", lambda worker: worker.run())
    manager = PortalAgentConnections(
        home, lambda *_: True, stopping=threading.Event(), worker_generation=lambda: "first",
    )

    manager.request({"action": "scan"}, "op")

    assert not resumed
    assert _load_install(home, other.install_id).swarm_pending == "paused"
    assert _load_install(home, pending.install_id).swarm_pending == "paused"


def test_current_config_matches_each_recorded_codex_layer(home):
    record = _codex_before_stop(home)
    root = home.root.parent / "codex"
    config = root / "config.toml"
    skill = root / "skills" / "jiuwen-memory" / "SKILL.md"
    hooks = root / "hooks.json"

    assert install.current_config_matches(home, record, record.instance)

    original = config.read_bytes()
    config.write_text(
        original.decode("utf-8").replace(
            'args = ["-m", "jiuwen_memory_adapter.continuity.mcp"]',
            'args = ["-m", "changed.mcp"]',
        ),
        encoding="utf-8",
    )
    assert not install.current_config_matches(home, record, record.instance)
    config.write_bytes(original)

    original = skill.read_bytes()
    skill.write_bytes(original + b"\nchanged\n")
    assert not install.current_config_matches(home, record, record.instance)
    skill.write_bytes(original)

    original = hooks.read_bytes()
    hooks.write_text(
        original.decode("utf-8").replace(record.install_id, "codex-other"),
        encoding="utf-8",
    )
    assert not install.current_config_matches(home, record, record.instance)
    hooks.write_bytes(original)
    assert install.current_config_matches(home, record, record.instance)


def test_portal_scans_report_current_configuration(home, running, monkeypatch):
    record = _codex_before_stop(home)
    record = _update_record(home, record, mcp_check=VERIFIED)
    config = home.root.parent / "codex" / "config.toml"
    original = config.read_text(encoding="utf-8")
    snapshot = {
        "at": time.time_ns(),
        "instances": [{"host": "codex", "instance": asdict(record.instance), "state": "found"}],
    }

    def run(_args, *, stdout, **_kwargs):
        snapshot["at"] = time.time_ns()
        stdout.write(json.dumps({"snapshot": snapshot, "issues": []}).encode())

    monkeypatch.setattr(portal_agents.subprocess, "run", run)
    monkeypatch.setattr("threading.Thread.start", lambda worker: worker.run())
    manager = PortalAgentConnections(
        home, lambda *_: True, stopping=threading.Event(), worker_generation=lambda: "first",
    )

    def scan_card():
        status = manager.request({"action": "scan"}, "op")
        return next(client for client in status["clients"] if client["host"] == "codex")

    assert scan_card()["status"] == "connected"
    config.write_text(original + '\na = "1"\n', encoding="utf-8")
    changed = scan_card()
    assert changed["status"] == "not_connected" and changed["issue"] == "config_changed"
    config.write_text(original, encoding="utf-8")
    restored = scan_card()
    assert restored["status"] == "connected" and "issue" not in restored


def test_does_not_suspend_preexisting_installations(home):
    permanent, token = _install(home, "hermes")
    permanent = _update_record(home, permanent, worker_scoped=False)
    temporary, _ = _install(home)
    with pytest.raises(ConflictError):
        _set_restore(home, permanent.install_id, True)
    assert not _suspend_clients(home)
    assert _load_install(home, temporary.install_id).swarm_pending == "paused"
    assert _load_install(home, permanent.install_id) == permanent
    store = LocalTokenStore(_token_db(home, _settings(home)))
    try:
        assert store.resolve(token).actor == permanent.actor
    finally:
        store.close()


def test_host_adapters_and_legacy_ensure_never_start_a_service(home, monkeypatch):
    import io

    from jiuwen_memory_adapter.continuity.mcp import _connect
    from jiuwen_memory_adapter.hermes.provider import JiuwenMemoryProvider

    codex, _ = _install(home)
    hermes, _ = _install(home, "hermes")
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(home.root))
    monkeypatch.setenv("JIUWEN_MEMORY_INSTALL", codex.install_id)
    monkeypatch.delenv("JIUWEN_MEMORY_HTTP_URL", raising=False)
    monkeypatch.setattr(discovery, "_start_locked", lambda *_: pytest.fail("unexpected startup"))
    payload = io.BytesIO(b'{"prompt":"hello","session_id":"test","turn_id":"1"}')
    with io.TextIOWrapper(payload, encoding="utf-8") as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        assert cli.main(["service", "ensure", "--home", str(home.root)]) == 1
        assert cli.main(["service", "status", "--home", str(home.root)]) == 1
        assert cli.main(["hook", "codex", "UserPromptSubmit", "--install", codex.install_id]) == 2
        stdin.seek(0)
        assert cli.main([
            "hook", "codex", "UserPromptSubmit", "--install", codex.install_id, "--non-blocking",
        ]) == 0
    with pytest.raises(discovery.ServiceUnavailable):
        _connect()
    # A previously installed Hermes adapter can call this Python API directly.
    with pytest.raises(discovery.ServiceUnavailable, match="jiuwen-memory service start"):
        discovery.ensure_service(home, timeout=5.0)
    provider = JiuwenMemoryProvider(home=home.root, install_id=hermes.install_id)
    assert provider.prefetch("hello") == ""
    assert not home.discovery_file.exists()


@pytest.mark.parametrize("action", ["start", "restart"])
def test_explicit_service_commands_can_launch(home, monkeypatch, action):
    starts = []

    def launch(directory, _deadline, _timeout):
        starts.append(directory)
        return discovery.Discovery(
            pid=123, port=1234, protocol=1, instance_nonce="test",
            home=directory.canonical, started_at=1.0,
        )

    monkeypatch.setattr(discovery, "_start_locked", launch)
    assert cli.main(["service", action, "--home", str(home.root)]) == 0
    assert starts == [home]


def test_offline_management_does_not_create_credentials_or_start(home, monkeypatch, capsys):
    monkeypatch.setattr(discovery, "_start_locked", lambda *_: pytest.fail("unexpected startup"))
    assert cli.main(["portal", "--home", str(home.root)]) == 1
    assert "jiuwen-memory service start" in capsys.readouterr().err
    result = install.connect(home, "codex", hooks=False, confirm=lambda _text: True)
    assert result.state == "incomplete" and not result.install_id
    assert "jiuwen-memory service start" in result.message
    assert not list(home.installs_dir.glob("*/install.json"))
    assert not list(home.installs_dir.glob("*/token"))
    assert not (home.run_dir / "portal-operator").exists()


def test_worker_exit_fences_delayed_scan_in_same_directory(home, monkeypatch):
    monkeypatch.setenv(_WORKER_CLIENT, "stopped")
    with pytest.raises(discovery.ServiceUnavailable):
        _check_connection(home)
    with pytest.raises(discovery.ServiceUnavailable):
        discovery.ensure_service(home, allow_start=True)


def test_provider_cannot_orphan_a_replacement_if_service_exits_before_worker(home, monkeypatch):
    monkeypatch.setattr(discovery, "_start_locked", lambda *_: pytest.fail("unexpected startup"))
    with file_lock(home.run_dir / "swarm-worker.lock"):
        with pytest.raises(discovery.ServiceUnavailable):
            discovery.ensure_service(home, allow_start=True)
    assert not _swarm_managed(home)


@pytest.mark.parametrize("state", ["paused", "restore_failed"])
def test_persisted_scan_preserves_recovery_consent(home, state):
    record, _ = _install(home)
    _set_restore(home, record.install_id, True)
    assert not _suspend_clients(home)
    paused = _update_record(home, record, swarm_pending=state)
    found = scan.ProbeResult("codex", asdict(record.instance), (), (), (), "found")
    key = scan.instance_key("codex", found.instance)
    grant = scan.ScanGrant(allowed=True, auto_connect=True, included=(key,))
    scan.save_scan_grant(home, grant)
    report = scan.ScanReport([found], [], [])
    selection = scan.classify_and_select(home, report, grant)
    assert selection.connections[0].state == "suspended"
    assert not selection.connections[0].can_include and not selection.candidates
    assert not scan.include_instance(home, key)
    assert scan.load_scan_grant(home) == grant
    assert _load_install(home, record.install_id) == paused and paused.swarm_restore


@pytest.mark.parametrize("fail", [False, True])
def test_unconfirmed_reconnect_preserves_grants_connector_and_revoked_token(
    home, running, monkeypatch, fail,
):
    record, token = _install(home)
    install.step_connector(home, record)
    _update_record(home, record, sync={"interval": 120}, swarm_restore=True)
    assert not _suspend_clients(home)
    key = record.install_id
    paused = _load_install(home, key)
    original = home.service_config.read_bytes()
    monkeypatch.setattr(discovery, "live_discovery", lambda _: object())
    decisions = []

    def confirm(prompt):
        decisions.append(prompt)
        assert _load_install(home, key) == paused
        if fail:
            raise ValueError("confirmation failed")
        return False

    result = install.connect(home, "codex", hooks=False, confirm=confirm)
    assert decisions and result.state == ("incomplete" if fail else "aborted"), result
    assert _load_install(home, key) == paused
    assert home.service_config.read_bytes() == original
    assert (home.installs_dir / key / "token").read_text(encoding="utf-8").strip() == token
    store = LocalTokenStore(_token_db(home, _settings(home)))
    try:
        assert store.resolve(token) is None
    finally:
        store.close()


@pytest.mark.parametrize("pause", [False, True])
def test_sync_revoke_none_does_not_require_a_running_service(home, monkeypatch, pause):
    record, _ = _install(home)
    grant = new_grant([record.instance.config_root], types=None, target_space="default")
    install.set_sync_grant(home, record.install_id, grant)
    if pause:
        assert not _suspend_clients(home)
    monkeypatch.setattr(cli, "ensure_service", lambda *_: pytest.fail("unexpected discovery"))
    assert cli.main(["sync", "revoke", "codex", "--home", str(home.root)]) == 0
    after = _load_install(home, record.install_id)
    assert after.sync["revoked"] and after.sync["version"] == grant.version + 1
    assert bool(after.swarm_pending) == pause


def test_portal_reports_restore_conflict_separately(home, running, monkeypatch):
    record, _ = _install(home)
    instance = {"config_root": record.instance.config_root}
    found = scan.ProbeResult("codex", instance, (), (), (), "found")
    outcome = scan.ConnectOutcome("key", "codex", record.install_id, "complete")
    monkeypatch.setattr(portal_agents, "probe_all", lambda _: scan.ScanReport([found], [], []))
    monkeypatch.setattr(portal_agents, "connect_results", lambda *a, **kw: [outcome])

    def conflict(*args):
        raise ConflictError(message="already locked")

    monkeypatch.setattr(portal_agents, "_set_restore", conflict)
    target = portal_agents.probe_target("codex", instance)
    result = portal_agents.run_action(home, "connect", target, swarm_restore=True)
    assert result["issues"] == ["restore_not_saved"] and result["snapshot"]
    assert _load_install(home, record.install_id) == record


def test_existing_bridge_keeps_its_interpreter_across_cli_processes(home, monkeypatch):
    packaged = str(home.root.parent / "JiuwenSwarm.exe")
    with monkeypatch.context() as worker:
        worker.setattr(sys, "executable", packaged)
        record, _ = _install(home)
        install.HOSTS["codex"].mcp_writer().merge(_host_install(home, record))
    current = _load_install(home, record.install_id)
    assert _configured_bridge(home, current).interpreter == packaged
    # A historical independent install may also name an old Swarm release.
    legacy = _update_record(home, current, worker_scoped=False, bridge_interpreter="")
    home.interpreter_file.write_text(packaged, encoding="utf-8")
    assert _configured_bridge(home, legacy).interpreter == packaged
    assert install.current_config_matches(home, legacy, legacy.instance)
    assert _interpreter(home) == sys.executable
    host = _host_install(home, legacy)
    writer = install.HOSTS["codex"].mcp_writer()
    writer.merge(host)
    assert writer.verify(host) and host.mcp_server()["command"] == sys.executable
    assert not host.owned_mcp_server({**host.mcp_server(), "command": "other.exe"})


@pytest.mark.parametrize("failure", [PermissionError, ValueError])
def test_background_scan_rejects_unreadable_worker_before_saving_results(
    home, monkeypatch, capsys, failure,
):
    grant = scan.ScanGrant(allowed=True, auto_connect=True)
    scan.save_scan_grant(home, grant)
    monkeypatch.setattr(scan, "probe_all", lambda _: scan.ScanReport([], [], []))
    monkeypatch.setattr(_swarm, "_check_connection", Mock(side_effect=failure("private detail")))
    assert cli.main(["scan", "run", "--background", "--home", str(home.root)]) == 1
    message = capsys.readouterr().err
    assert "cannot verify Swarm Worker" in message and "private detail" not in message
    assert not portal_agents.read_snapshot(home)
    assert scan.load_scan_grant(home) == grant


def test_background_worker_exit_does_not_charge_host_for_failure(home, monkeypatch):
    found = scan.ProbeResult("codex", {"config_root": str(home.root.parent / "codex")},
                             (), (), (), "found")
    key = scan.instance_key("codex", found.instance)
    grant = scan.ScanGrant(allowed=True, auto_connect=True, failures={key: 2})
    scan.save_scan_grant(home, grant)
    monkeypatch.setenv(_WORKER_CLIENT, "ended")
    outcomes = scan.connect_results(home, [found], confirm=lambda _: True, background=True)
    assert outcomes[0].state == "skipped"
    assert scan.load_scan_grant(home) == grant


def test_dsh_suspended_profile_needs_an_explicit_reconnect(home, monkeypatch, capsys):
    from jiuwen_memory_entry.local.hosts import dsh

    directory = home.root.parent / "dsh"
    directory.mkdir()
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(directory))
    monkeypatch.setattr(dsh, "profile_names", lambda: ["web"])
    record, _ = _install(home, "dsh", "web")
    assert not _suspend_clients(home)
    args = ["connect", "dsh", "--home", str(home.root)]
    calls = []

    def connect(*args, **options):
        calls.append(options["profile"])
        return install.ConnectResult(record.install_id, "complete")

    monkeypatch.setattr(cli, "connect", connect)
    assert cli.main(args) == 1 and not calls
    assert "connect dsh --profile web" in capsys.readouterr().out
    assert cli.main([*args, "--profile", "web"]) == 0
    assert calls == ["web"]


def test_direct_service_cannot_win_between_check_and_ticket(home, monkeypatch):
    checks = []

    def write(path, data):
        with pytest.raises(ConflictError), file_lock(home.run_dir / "local-server.lock"):
            pytest.fail("direct start obtained the service lock")
        checks.append(path)
        _write_private(path, data)

    def failed_launch(*args, **kwargs):
        raise discovery.ServiceUnavailable("failed launch")

    monkeypatch.setattr(_swarm, "_write_private", write)
    monkeypatch.setattr(_swarm, "_start_locked", failed_launch)
    with ExitStack() as worker, pytest.raises(discovery.ServiceUnavailable, match="failed launch"):
        discovery.ensure_service(home, swarm_worker=worker)
    assert checks == [home.run_dir / _SWARM_SESSION] and not _owner(home)


@pytest.fixture
def runtime(home, running, monkeypatch):
    monkeypatch.setenv(_SWARM_GENERATION, "first")
    local = LocalService(home)
    server = Mock()
    monkeypatch.setattr(local, "_assemble", Mock(side_effect=[server]))
    monkeypatch.setattr(local, "bind_server", lambda _: Mock())
    for method in ("_install_signals", "_start_recovery", "_start_sync_scheduler",
                   "_start_scan_scheduler"):
        monkeypatch.setattr(local, method, lambda: None)
    return local, server


@pytest.mark.parametrize("invalid", [False, True])
def test_reload_drain_detects_worker_loss_without_reassembling(
    home, runtime, monkeypatch, invalid,
):
    local, server = runtime
    local.request_reload()
    calls = []

    def lose_worker():
        calls.append("drain")
        marker = home.run_dir / _SWARM_SESSION
        marker.write_text("[]" if invalid else '{"generation":"new"}', encoding="utf-8")

    monkeypatch.setattr(local, "_drain", lose_worker)
    assert local.serve() == (1 if invalid else 0)
    assert calls == ["drain"]
    server.start.assert_called_once()
    server.close.assert_called_once_with(wait=True)
    outcome = _read(home, "swarm-result.json")
    assert outcome["state"] == ("failed" if invalid else "closed")
    assert ("worker_identity" in outcome["pending"]) == invalid


def test_reload_defers_only_while_swarm_recovery_is_running(home, runtime, monkeypatch):
    local, _ = runtime
    observed = []

    def restore(directory, stopping):
        local.request_reload()
        observed.append((local.reload_deferred(), local.reloading))
        local.request_stop()
        return {}

    monkeypatch.setattr(portal_agents, "_restore_clients", restore)
    assert local.serve() == 0
    assert observed == [(True, False)]
    assert not local.reload_deferred()


def test_dreaming_startup_can_observe_worker_shutdown(home, runtime):
    local, server = runtime

    def wait_for_lease():
        assert server.startup_stop_requested() is False
        local.request_stop()
        assert server.startup_stop_requested() is True

    server.start.side_effect = wait_for_lease
    assert local.serve() == 0
    server.start.assert_called_once()
    assert _read(home, "swarm-result.json").get("state") == "closed"


def test_stop_while_scheduling_restore_never_publishes_ready(home, runtime, monkeypatch):
    local, _ = runtime
    states = []

    def stop_before_ready():
        local.request_stop()
        return True

    def publish(directory, generation, nonce, state, **details):
        states.append(state)

    monkeypatch.setattr(local.agent_connections, "start_scan_schedule", stop_before_ready)
    monkeypatch.setattr(service_module, "_publish_swarm", publish)
    assert local.serve() == 0
    assert states == ["closed"]


def test_shutdown_reaps_concurrent_import_source_queries(home, runtime, monkeypatch):
    local, _ = runtime
    actor = service_module.Scope(org="local", user="portal-operator")
    security = SimpleNamespace(auth=SimpleNamespace(
        actor=actor, role=service_module.Role.USER, delegation_id="",
    ))
    monkeypatch.setattr(portal_agents, "is_operator", lambda *_: True)
    monkeypatch.setattr(local, "token_db", lambda: "unused")
    monkeypatch.setattr(local, "_supports_project_shared_memory", lambda: True)
    targets = []

    def capture_target(_home, target, *_args, **_kwargs):
        targets.append(target)
        return Mock()

    monkeypatch.setattr(portal_imports, "PortalAgentImports", capture_target)
    started = threading.Barrier(3, timeout=3)
    threads = []
    children = []

    def spawn(command, **options):
        assert command[-2] == "sources" and options.get("stdout") == service_module.subprocess.PIPE
        child = Mock(returncode=-1)
        stopped = threading.Event()

        def communicate(timeout):
            started.wait()
            assert stopped.wait(3)
            return b"", None

        def poll():
            return -1 if stopped.is_set() else None

        child.communicate.side_effect = communicate
        child.poll.side_effect = poll
        child.terminate.side_effect = stopped.set
        children.append(child)
        return child

    def start_queries():
        local.agent_import_binding(security)
        for key in ("codex", "hermes"):
            thread = threading.Thread(target=targets[0].source_roots, args=(home, key))
            threads.append(thread)
            thread.start()
        started.wait()
        local.request_stop()
        assert targets[0].source_roots(home, "dsh") is None
        return True

    monkeypatch.setattr(service_module.subprocess, "Popen", spawn)
    monkeypatch.setattr(local.agent_connections, "start_scan_schedule", start_queries)
    try:
        assert local.serve() == 0
    finally:
        for thread in threads:
            thread.join(timeout=4)
            assert not thread.is_alive()
    assert len(children) == 2
    for child in children:
        child.terminate.assert_called_once()


def test_stop_reaps_only_owned_scan_and_portal_children(home, runtime, monkeypatch):
    local, _ = runtime
    scan.save_scan_grant(home, scan.ScanGrant(allowed=True, auto_connect=True))
    children = []
    started = threading.Event()
    stopped = threading.Event()

    def wait_for_stop(**_kwargs):
        return 0 if stopped.wait(2) else -1

    def spawn(command, **options):
        child = Mock()
        child.poll.return_value = None
        children.append(child)
        if "--background" in command:
            child.wait.return_value = 0
        else:
            child.terminate.side_effect = stopped.set
            child.wait.side_effect = wait_for_stop
            started.set()
        return child

    def start_children():
        assert local.scan_tick(time.time())
        local.agent_connections.request({"action": "scan"}, "operator")
        assert started.wait(2)
        local.request_stop()
        assert not local.scan_tick(time.time())
        return True

    monkeypatch.setattr(local.agent_connections, "authorize", lambda *_: True)
    monkeypatch.setattr(local.agent_connections, "operator_homes", False)
    monkeypatch.setattr(local.agent_connections, "start_scan_schedule", start_children)
    monkeypatch.setattr(service_module, "_AGENT_DRAIN_SECONDS", 0)
    monkeypatch.setattr(service_module.subprocess, "Popen", spawn)
    assert local.serve() == 0
    assert len(children) == 2
    for child in children:
        child.terminate.assert_called_once()
        assert child.wait.called
    assert "agent_operations" in _read(home, "swarm-result.json")["pending"]


@pytest.fixture
def standalone(home, monkeypatch):
    stopping = threading.Event()
    local = LocalService(home)
    counted = Mock(wraps=local.in_flight)
    monkeypatch.setattr(local, "in_flight", counted)
    server = _LocalHttpServer(
        SimpleNamespace(settings={}), Mock(), None,
        service=local, portal_sessions=Mock(), stopping=stopping,
    )
    try:
        with local.bind_server(server) as httpd:
            instance = discovery.Discovery(
                os.getpid(), httpd.server_port, 1, local.nonce, home.canonical, 1,
            )
            discovery.write_discovery(home, instance)
            thread = threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            try:
                yield instance, stopping, counted
            finally:
                httpd.shutdown()
                thread.join(timeout=2)
    finally:
        server.close(wait=True)


def test_cli_distinguishes_stopping_from_offline(home, standalone, capsys):
    instance, stopping, _ = standalone
    stopping.set()
    assert cli.main(["service", "status", "--home", str(home.root)]) == 1
    assert f"stopping: pid={instance.pid}" in capsys.readouterr().out
    assert cli.main(["service", "ensure", "--home", str(home.root)]) == 1
    assert "not running" in capsys.readouterr().out


def test_late_health_and_rejected_requests_do_not_extend_drain(home, standalone):
    instance, stopping, counted = standalone
    assert discovery.live_discovery(home) == instance
    counted.assert_called_once()
    stopping.set()
    assert _confirm_stopping(home, instance)
    status, body = ServiceClient(instance, "unused").post("/v1/add", {})
    assert status == 503 and body.get("error") == "Stopping"
    counted.assert_called_once()


@pytest.mark.parametrize("already_stopping", [False, True])
def test_restart_waits_for_storage_even_after_health_turns_503(
    home, standalone, monkeypatch, already_stopping,
):
    instance, stopping, _ = standalone
    if already_stopping:
        stopping.set()
    signal = Mock(side_effect=lambda pid, force: stopping.set())
    monkeypatch.setattr(cli, "_signal_service", signal)
    with ExitStack() as runtime_lock:
        runtime_lock.enter_context(file_lock(home.run_dir / "local-server.lock"))

        def finish(_delay):
            assert stopping.is_set() and discovery.read_discovery(home) == instance
            runtime_lock.close()

        def restart(directory, *, allow_start):
            assert allow_start
            with file_lock(directory.run_dir / "local-server.lock"):
                return replace(instance, instance_nonce="next")

        monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=time.monotonic, sleep=finish))
        monkeypatch.setattr(cli, "ensure_service", restart)
        assert cli.main(["service", "restart", "--home", str(home.root)]) == 0
    if already_stopping:
        signal.assert_not_called()
    else:
        signal.assert_called_once_with(instance.pid, force=False)


def test_draining_standalone_cannot_be_replaced_and_force_needs_identity(
    home, standalone, monkeypatch,
):
    instance, stopping, _ = standalone
    stopping.set()
    args = ["service", "stop", "--force", "--home", str(home.root)]
    with ExitStack() as runtime_lock:
        runtime_lock.enter_context(file_lock(home.run_dir / "local-server.lock"))
        signal = Mock(side_effect=lambda pid, force: runtime_lock.close())
        monkeypatch.setattr(cli, "_signal_service", signal)
        monkeypatch.setattr(discovery, "_launch", lambda *a, **kw: pytest.fail("second launch"))
        assert cli.main(["service", "start", "--home", str(home.root)]) == 1
        assert discovery.read_discovery(home) == instance
        wrong = replace(instance, pid=instance.pid + 1)
        discovery.write_discovery(home, wrong)
        assert cli.main(args) == 1
        signal.assert_not_called()
        assert discovery.read_discovery(home) == wrong
        discovery.write_discovery(home, instance)
        assert cli.main(args) == 0
        signal.assert_called_once_with(instance.pid, force=True)


def test_dead_worker_stopping_service_requires_verified_force(home, monkeypatch):
    instance = discovery.Discovery(41234, 42, 1, "nonce", home.canonical, 1)
    discovery.write_discovery(home, instance)
    (home.run_dir / _SWARM_SESSION).write_text('{"generation":"first"}', encoding="utf-8")
    args = ["service", "stop", "--home", str(home.root)]
    monkeypatch.setattr(cli, "_confirm_stopping", lambda *_: False)
    with file_lock(home.run_dir / "local-server.lock"):
        assert cli.main(args) != 0
        assert cli.main([*args, "--force"]) != 0
        assert discovery.read_discovery(home) == instance
        with file_lock(home.run_dir / "swarm-worker.lock"):
            monkeypatch.setattr(cli, "_confirm_stopping", lambda *_: pytest.fail("Worker active"))
            assert cli.main([*args, "--force"]) != 0


def test_unreadable_worker_record_does_not_revoke_live_connection(home, running, monkeypatch):
    record, token = _install(home)
    monkeypatch.setattr(discovery, "live_discovery", lambda _: object())

    def fail(*args):
        (home.run_dir / _SWARM_SESSION).write_text("[]", encoding="utf-8")
        raise OSError("request failed")

    monkeypatch.setattr(install, "step_token", fail)
    result = install.connect(home, "codex", hooks=False)
    assert result.state == "incomplete" and result.message == "request failed"
    assert _load_install(home, record.install_id) == record
    store = LocalTokenStore(_token_db(home, _settings(home)))
    try:
        assert store.resolve(token).actor == record.actor
    finally:
        store.close()
