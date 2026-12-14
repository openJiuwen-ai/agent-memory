"""Portal import requests preserve authorization and per-source batch outcomes."""

from __future__ import annotations

import json
import os
import stat
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from functools import partial
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import (
    ConflictError,
    LocalTokenStore,
    PermissionDeniedError,
    Role,
    Scope,
    ValidationError,
    issue_token,
    token_digest,
)
from jiuwen_memory.common.llm.llm_impl import openai_llm  # noqa: F401 - egress registration
from jiuwen_memory_entry.core.error_response import error_response
from jiuwen_memory_entry.local.home import MemoryHome
from jiuwen_memory_entry.local.http_agents import AgentImportBusyError, HttpAgentTarget
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    STATE_DISCONNECTED,
    Installation,
    InstanceRef,
    _write_record,
    disconnect,
)
from jiuwen_memory_entry.local.locks import file_lock, private_directory
from jiuwen_memory_entry.local.portal_agents import PortalAgentConnections, run_action
from jiuwen_memory_entry.local.portal_imports import PortalAgentImports, PortalImportActivity
from jiuwen_memory_entry.local.service import _LocalAgentImportTarget
from jiuwen_memory_entry.local.sync.ledger import OutputRow, SourceRow, SyncLedger
from jiuwen_memory_entry.local.sync.model import SyncReport
from jiuwen_memory_entry.local.sync.plan import PlanChanged

pytestmark = pytest.mark.unit


class ImportScenario:
    """Supply controlled reader and worker results while driving the public request API."""

    def __init__(self, tmp_path, monkeypatch):
        self.root = str(tmp_path)
        self.home = MemoryHome(tmp_path / "service")
        self.ledger_path = self.home.data_dir / "portal-import" / "local_sync.db"
        self.target = HttpAgentTarget(port=1234, owner=Scope(org="local", user="owner"))
        self.install = Installation(
            "codex-import", "codex", "connector", self.target.owner, "default",
            state=STATE_CONNECTED, instance=InstanceRef("codex", self.root),
        )
        self.settings = {"llm": {"default": {"target": "openai", "params": {
            "llm_base_url": "https://model.example/v1",
        }}}}
        self.item_ids = ("fact|memory|fresh",)
        self.preview_counts = {}
        self.saved_grants = []
        self.grants = {}
        self.scans = []
        self.workers = []
        self.engine_options = {}
        self.apply_error = None
        self.apply_report = SyncReport()
        self.target.prepare_home(self.home)
        with closing(LocalTokenStore(str(self.home.root / "agent-tokens.db"))) as store:
            token = issue_token()
            token_path = self.home.installs_dir / self.install.install_id / "token"
            token_path.parent.mkdir(parents=True)
            token_path.write_text(token, encoding="utf-8")
            store.register(
                self.install.install_id, token_digest(token), self.target.owner, Role.USER,
            )
        monkeypatch.setattr(
            "jiuwen_memory_entry.local.portal_imports._load_install",
            self.load_install,
        )
        monkeypatch.setattr(
            HttpAgentTarget,
            "source_roots",
            lambda *_args: ((self.root,), ("fact", "session_turn")),
        )
        monkeypatch.setattr(PortalAgentImports, "_load_grant", self.load_grant)
        monkeypatch.setattr(PortalAgentImports, "_save_grant", self.save_grant)
        monkeypatch.setattr("jiuwen_memory_entry.local.portal_imports.SyncEngine", self.engine)
        monkeypatch.setattr(
            "jiuwen_memory_entry.local.portal_imports.ThreadPoolExecutor",
            lambda **_: SimpleNamespace(submit=self.submit, shutdown=lambda **_: None),
        )

    def load_install(self, _home, install_id):
        return self.install if install_id == self.install.install_id else None

    def load_grant(self, install_id):
        return self.grants.get(install_id)

    def save_grant(self, install_id, grant, *, expected):
        assert self.grants.get(install_id) == expected
        self.saved_grants.append(grant)
        self.grants[install_id] = grant

    def submit(self, callback, *args):
        self.workers.append(partial(callback, *args))

    def engine(self, _api, _ledger, *, retry_writes, reextract, **_options):
        assert reextract is None
        self.engine_options = _options
        return SimpleNamespace(run_scan=partial(self.scan, retry_writes=retry_writes))

    def scan(self, _security, _install, _reader, _access, grant, *, dry_run, plan, retry_writes):
        if not dry_run:
            assert plan is not None
            if self.apply_error is not None:
                raise self.apply_error
            return self.apply_report
        self.scans.append((grant, retry_writes))
        pending = retry_writes
        if pending is None:
            pending = {}
            for item_id in self.item_ids:
                pending[self.key(grant, item_id)] = item_id.rsplit("|", 1)[-1]
        return SyncReport(added=len(pending), pending=pending, **self.preview_counts)

    def key(self, grant, item_id):
        return f"{grant.grant_id}|{grant.target_space}|{self.root}|{item_id}"

    @contextmanager
    def endpoint(self, *, authorize=lambda *_: True, activity=None, target=None):
        imports = PortalAgentImports(
            self.home, target or self.target, SimpleNamespace(receipt_epoch="test"), authorize,
            memory_settings=self.settings, activity=activity,
        )
        try:
            yield imports
        finally:
            imports.close()

    def request(self, endpoint, action, *, install_id=None, **fields):
        return endpoint.request({
            "action": action, "install_id": install_id or self.install.install_id, **fields,
        }, None, None)

    def preview(self, endpoint, **fields):
        options = self.request(endpoint, "options")
        return self.request(endpoint, "preview", source_id=options["source_id"], **fields)


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    return ImportScenario(tmp_path, monkeypatch)


def test_running_import_reports_busy_for_a_new_preview_or_confirmation(scenario):
    target = replace(scenario.target, target_install_id="jiuwenswarm-target")
    with scenario.endpoint(target=target) as imports:
        first = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=first["plan_id"])

        with pytest.raises(AgentImportBusyError) as caught:
            scenario.preview(imports, types=["fact"])
        status, body, _ = error_response(caught.value)
        assert (status, body["error"]) == (409, "AgentImportBusyError")
        with pytest.raises(AgentImportBusyError):
            scenario.request(imports, "apply", install_id="another-install", plan_id="a" * 32)
        with pytest.raises(AgentImportBusyError):
            imports.check_disconnect(scenario.install.install_id)
        with pytest.raises(AgentImportBusyError):
            imports.check_disconnect("jiuwenswarm-target")
        imports.check_disconnect("another-install")
        connections = PortalAgentConnections(
            scenario.home, lambda *_: True, http=scenario.target,
            check_disconnect=imports.check_disconnect,
        )
        payload = {"action": "disconnect", "target": scenario.install.install_id}
        with pytest.raises(AgentImportBusyError):
            connections.request(payload, None)


def test_shared_import_activity_blocks_a_second_target_manager(scenario):
    activity = PortalImportActivity()
    second_target = replace(
        scenario.target,
        write_scope=Scope(org="local", space="second-target", user="owner", agent="main"),
    )
    with (
        scenario.endpoint(activity=activity) as first,
        scenario.endpoint(activity=activity, target=second_target) as second,
    ):
        preview = scenario.preview(first, types=["fact"])
        scenario.request(first, "apply", plan_id=preview["plan_id"])

        with pytest.raises(AgentImportBusyError):
            scenario.preview(second, types=["fact"])
        with pytest.raises(AgentImportBusyError):
            second.check_disconnect(scenario.install.install_id)


def test_shared_activity_keeps_same_scope_job_running(scenario):
    activity = PortalImportActivity()
    with (
        scenario.endpoint(activity=activity) as first,
        scenario.endpoint(activity=activity) as second,
    ):
        preview = scenario.preview(first, types=["fact"])
        scenario.request(first, "apply", plan_id=preview["plan_id"])

        job = second.latest_jobs([scenario.install.install_id])[scenario.install.install_id]
        assert job["state"] == "running"


def test_same_scope_installations_use_distinct_job_partitions(scenario):
    activity = PortalImportActivity()
    first_target = replace(scenario.target, target_install_id="jiuwenswarm-first")
    second_target = replace(scenario.target, target_install_id="jiuwenswarm-second")
    with (
        scenario.endpoint(activity=activity, target=first_target) as first,
        scenario.endpoint(activity=activity, target=second_target) as second,
    ):
        preview = scenario.preview(first, types=["fact"])
        scenario.request(first, "apply", plan_id=preview["plan_id"])

        assert first.latest_jobs([scenario.install.install_id])[scenario.install.install_id][
            "state"
        ] == "running"
        assert second.latest_jobs([scenario.install.install_id]) == {}


def test_import_holds_source_and_target_sync_locks(scenario, monkeypatch):
    locked = []

    @contextmanager
    def record_lock(path, **_kwargs):
        locked.append(path.parent.name)
        yield

    monkeypatch.setattr("jiuwen_memory_entry.local.portal_imports.file_lock", record_lock)
    target = replace(scenario.target, target_install_id="jiuwenswarm-target")
    with scenario.endpoint(target=target) as imports:
        preview = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        scenario.workers[0]()

    assert locked == ["jiuwenswarm-target"]
    assert scenario.engine_options["lock_path"] == (
        scenario.home.installs_dir / scenario.install.install_id / "sync.lock"
    )


def test_disconnect_obeys_the_import_lock(tmp_path):
    home = MemoryHome(tmp_path / "service")
    install = Installation(
        "source-install", "codex", "source-install", Scope(org="local"),
        "default", state=STATE_CONNECTED, instance=InstanceRef("codex", str(home.root)),
    )
    _write_record(home, install)
    lock_path = home.installs_dir / install.install_id / "sync.lock"

    with file_lock(lock_path):
        with pytest.raises(ConflictError, match="import or sync is running"):
            disconnect(home, install.install_id)


def test_import_storage_uses_a_dedicated_private_directory(scenario):
    with scenario.endpoint() as imports:
        preview = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=preview["plan_id"])

    assert scenario.ledger_path.parent == scenario.home.data_dir / "portal-import"
    if os.name != "nt":
        mode = stat.S_IMODE(scenario.ledger_path.parent.stat().st_mode)
        assert mode & 0o077 == 0


def test_import_grant_rechecks_source_installation(scenario, monkeypatch):
    checks = 0

    def installation_active(_target, _home, _install_id):
        nonlocal checks
        checks += 1
        return True

    monkeypatch.setattr(HttpAgentTarget, "installation_active", installation_active)

    with scenario.endpoint() as imports:
        scenario.preview(imports, types=["fact"])
        grant_check = scenario.engine_options["grant_check"]
        checks = 0
        assert grant_check(object())
        assert grant_check(object())

    assert checks == 2


def test_import_grant_rejects_an_inactive_source(scenario, monkeypatch):
    active = True

    def installation_active(_target, _home, _install_id):
        return active

    monkeypatch.setattr(HttpAgentTarget, "installation_active", installation_active)

    with scenario.endpoint() as imports:
        scenario.preview(imports, types=["fact"])
        grant_check = scenario.engine_options["grant_check"]
        active = False
        assert not grant_check(object())


def _write_registered_install(home, install_id, actor, token_db):
    install = Installation(
        install_id, "codex", install_id, actor, "default",
        state=STATE_CONNECTED, instance=InstanceRef("codex", str(home.root)),
    )
    _write_record(home, install)
    token = issue_token()
    token_path = home.installs_dir / install_id / "token"
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(token, encoding="utf-8")
    with closing(LocalTokenStore(str(token_db))) as store:
        store.register(install_id, token_digest(token), actor, Role.USER)
    return install


@pytest.mark.parametrize("invalidate", ["revoke", "disconnect", "project"])
def test_local_target_revalidates_binding_on_each_check(tmp_path, invalidate):
    home = MemoryHome(tmp_path / "service")
    home.data_dir.mkdir(parents=True, exist_ok=True)
    token_db = home.data_dir / "tokens.db"
    target = _write_registered_install(
        home, "jiuwenswarm-target", Scope(org="local", user="owner"), token_db,
    )
    source = _write_registered_install(
        home, "codex-source", Scope(org="local", user="source"), token_db,
    )
    validator = _LocalAgentImportTarget(
        replace(target.actor, space=target.project), str(token_db), target.install_id,
    )

    assert validator.installation_active(home, source.install_id)
    if invalidate == "revoke":
        with closing(LocalTokenStore(str(token_db))) as store:
            store.revoke(target.install_id)
    elif invalidate == "disconnect":
        _write_record(home, replace(target, state=STATE_DISCONNECTED))
    else:
        _write_record(home, replace(target, project="changed"))
    assert not validator.installation_active(home, source.install_id)


def test_import_rejects_wrong_scope_and_unauthorized_operation(scenario):
    with scenario.endpoint(authorize=lambda _security, operation: operation == "read") as imports:
        payload = {"action": "options", "install_id": scenario.install.install_id}
        with pytest.raises(PermissionDeniedError, match="different memory scope"):
            imports.request(payload, None, Scope(org="local", user="other"))
        assert scenario.request(imports, "options")["source_id"]
        with pytest.raises(PermissionDeniedError, match="access denied"):
            scenario.preview(imports, types=["fact"])
    assert not scenario.scans and not scenario.saved_grants


def test_shared_dsh_install_offers_the_official_session_source(scenario, monkeypatch):
    scenario.install = replace(
        scenario.install, host="dsh", instance=InstanceRef("dsh", scenario.root, profile="default"),
        entries=[{"value": {"profile": name}} for name in ("desktop", "web", "dsh-tui")],
    )
    monkeypatch.setattr(
        HttpAgentTarget,
        "source_roots",
        lambda *_args: ((scenario.root,), ("session_turn",)),
    )
    with scenario.endpoint() as imports:
        options = scenario.request(imports, "options")
        assert options["roots"] == [scenario.root]
        assert options["types"] == ["session_turn"]


@pytest.mark.parametrize(("fields", "message"), [
    ({"action": "unknown"}, "unknown Agent import action"),
    ({"action": "options", "roots": ["override"]}, "unexpected Agent import fields"),
])
def test_import_rejects_invalid_request_before_scanning(scenario, fields, message):
    with scenario.endpoint() as imports, pytest.raises(ValidationError, match=message):
        imports.request({"install_id": scenario.install.install_id, **fields}, None, None)
    assert not scenario.scans and not scenario.ledger_path.exists()


def test_import_rejects_stale_source_and_expired_plan(scenario, monkeypatch):
    with scenario.endpoint() as imports:
        with pytest.raises(ConflictError, match="source changed"):
            scenario.request(imports, "preview", source_id="stale", types=["fact"])
        assert not scenario.scans
        preview = scenario.preview(imports, types=["fact"])
        monkeypatch.setattr("jiuwen_memory_entry.local.portal_imports._PLAN_TTL", -1)
        with pytest.raises(ConflictError, match="plan expired"):
            scenario.request(imports, "apply", plan_id=preview["plan_id"])
    assert not scenario.saved_grants and not scenario.workers and not scenario.ledger_path.exists()


def test_apply_keeps_concurrent_install_change_when_grant_save_conflicts(
    scenario, monkeypatch,
):
    path = scenario.home.installs_dir / scenario.install.install_id / "install.json"
    changed = replace(scenario.install, project="changed-by-another-operation")
    changed_payload = json.dumps(asdict(changed))

    def save_grant(_imports, _install_id, _grant, *, expected):
        path.write_text(changed_payload, encoding="utf-8")
        raise ConflictError(message="Agent import authorization changed")

    monkeypatch.setattr(PortalAgentImports, "_save_grant", save_grant)
    with scenario.endpoint() as imports:
        preview = scenario.preview(imports, types=["fact"])
        with pytest.raises(ConflictError, match="authorization changed"):
            scenario.request(imports, "apply", plan_id=preview["plan_id"])
    assert path.read_text(encoding="utf-8") == changed_payload
    assert not scenario.workers


def test_disconnect_worker_reports_busy_for_locked_install(scenario):
    install_id = scenario.install.install_id
    path = scenario.home.installs_dir / install_id / "install.json"
    path.write_text(json.dumps(asdict(scenario.install)), encoding="utf-8")
    with file_lock(path.with_name("sync.lock")):
        result = run_action(scenario.home, "disconnect", install_id, scenario.target)
    assert result["issues"] == ["agent_import_busy"]
    assert scenario.target.installation_active(scenario.home, install_id)


def test_import_restart_distinguishes_completed_failed_unconfirmed_and_unprocessed(scenario):
    install_id = scenario.install.install_id
    scenario.item_ids = tuple(f"fact|memory|{marker}" for marker in "abcde")
    scenario.preview_counts = dict(blocked=2, skipped=2, previously_without_output=2)
    scenario.ledger_path.parent.mkdir(parents=True, mode=0o700)
    private_directory(scenario.ledger_path.parent)
    with scenario.endpoint() as imports:
        preview = scenario.preview(imports, types=["fact"])
        grant, _ = scenario.scans[-1]
        keys = {marker: scenario.key(grant, f"fact|memory|{marker}") for marker in "abcde"}
        with closing(SyncLedger(scenario.ledger_path)) as ledger:
            # The older results have the same digest but belong to an earlier import.
            ledger.upsert(install_id, keys["b"], ["old-unit"], "b", 1.0)
            ledger.upsert(install_id, keys["c"], ["old-unit"], "c", 1.0)
            scenario.request(imports, "apply", plan_id=preview["plan_id"])
            ledger.upsert(install_id, keys["a"], ["first-unit"], "a", time.time())
            ledger.upsert(install_id, keys["e"], [], "e", time.time())
            ledger.put_source(SourceRow(
                install_id=install_id, root=scenario.root, item_id="fact|memory|a",
                target_space=grant.target_space, digest="a", op_id="succeeded",
                grant_id=grant.grant_id, state="ok", last_seen=time.time(),
            ))
            ledger.put_output(OutputRow("first-unit", grant.target_space, "sync", "succeeded", "a"))
            ledger.put_output(OutputRow("reused-unit", grant.target_space, "external", "", "b"))
            ledger.put_source(SourceRow(
                install_id=install_id, root=scenario.root, item_id="fact|memory|b",
                target_space=grant.target_space, digest="b", op_id="lost-result",
                grant_id=grant.grant_id, state="writing", last_seen=time.time(),
            ))
            ledger.put_source(SourceRow(
                install_id=install_id, root=scenario.root, item_id="fact|memory|d",
                target_space=grant.target_space, digest="d", op_id="retryable-failure",
                grant_id=grant.grant_id, state="retryable", last_seen=time.time(),
            ))
        running = imports.latest_jobs([install_id])[install_id]
        assert (running["unconfirmed"], running["unprocessed"]) == (2, 2)
        assert running["processed"] == 3

    with scenario.endpoint() as resumed:
        job = scenario.request(resumed, "status", job_id=preview["plan_id"])["job"]
        assert job["state"] == "interrupted", job
        assert (job["added"], job["failed"], job["unconfirmed"], job["unprocessed"]) == (
            1, 1, 3, 1,
        ), job
        assert (job["created_memories"], job["retryable"]) == (1, 1)
        assert (job["without_output"], job["previously_without_output"], job["skipped"]) == (
            1, 2, 0,
        )
        with closing(SyncLedger(scenario.ledger_path)) as ledger:
            ledger.upsert(install_id, keys["c"], ["later-unit"], "c", time.time())
        assert scenario.request(resumed, "status", job_id=preview["plan_id"])["job"] == job


def test_retry_preview_is_limited_to_safe_failures_from_that_batch(scenario):
    scenario.item_ids = ("session_turn|session|failed", "session_turn|session|unknown")
    with scenario.endpoint() as imports:
        first = scenario.preview(imports, types=["session_turn"])
        scenario.request(imports, "apply", plan_id=first["plan_id"])
        grant = scenario.saved_grants[-1]
        with closing(SyncLedger(scenario.ledger_path)) as ledger:
            outcomes = (
                ("failed", "retryable"), ("unknown", "unconfirmed"), ("unrelated", "retryable"),
            )
            for name, state in outcomes:
                ledger.put_source(SourceRow(
                    scenario.install.install_id, scenario.root, f"session_turn|session|{name}",
                    grant.target_space, name, op_id=name, grant_id=grant.grant_id,
                    grant_version=grant.version, state=state, last_seen=time.time(),
                ))
        scenario.apply_report = SyncReport(unconfirmed=1)
        scenario.workers.pop(0)()
        stale = scenario.preview(imports, types=["session_turn"])
        scenario.request(imports, "apply", plan_id=stale["plan_id"])
        scenario.apply_error = PlanChanged("test source changed")
        scenario.workers.pop(0)()

        assert scenario.request(imports, "status")["job"]["job_id"] == stale["plan_id"]
        assert scenario.request(imports, "options")["job"]["job_id"] == first["plan_id"]
        scenario.preview(imports, types=["fact"])
        assert scenario.scans[-1][0].version == grant.version + 1
        assert scenario.load_grant(scenario.install.install_id) == grant
        result = scenario.preview(imports, retry_job_id=first["plan_id"])
        assert result["retry_requires_confirmation"] is False
        key = scenario.key(grant, "session_turn|session|failed")
        assert scenario.scans[-1][1] == {key: "failed"}
        scenario.settings["llm"]["default"]["params"]["llm_base_url"] = "https://changed.example/v1"
        result = scenario.preview(imports, retry_job_id=first["plan_id"])
        assert result["retry_requires_confirmation"] is True


def test_readonly_preview_and_apply_destination_check(scenario):
    with scenario.endpoint() as imports:
        first = scenario.preview(imports, types=["fact"])
        assert first["plan_id"] and not scenario.saved_grants and not scenario.ledger_path.exists()

        scenario.settings["llm"]["default"]["params"]["llm_base_url"] = "https://changed.example/v1"
        with pytest.raises(ConflictError, match="destinations changed"):
            scenario.request(imports, "apply", plan_id=first["plan_id"])
        assert not scenario.saved_grants and not scenario.ledger_path.exists()

        accepted = scenario.preview(imports, types=["fact"])
        job = scenario.request(imports, "apply", plan_id=accepted["plan_id"])["job"]
        assert job["job_id"] == accepted["plan_id"]
        (grant,) = scenario.saved_grants
        assert grant.types == frozenset({"fact"})


def test_disconnect_uses_the_import_lock_without_revoking_an_active_install(tmp_path, monkeypatch):
    home = MemoryHome(tmp_path / "service")
    target = HttpAgentTarget(port=1234, owner=Scope(org="local", user="owner"))
    install_id = "dsh-import"
    lock = home.installs_dir / install_id / "sync.lock"
    lock.parent.mkdir(parents=True)
    monkeypatch.setattr(
        "jiuwen_memory_entry.local.http_agents._load_install",
        lambda *_: SimpleNamespace(install_id=install_id),
    )
    with file_lock(lock), pytest.raises(AgentImportBusyError):
        target.disconnect(home, install_id)
    assert not (home.root / "agent-tokens.db").exists()


def test_revoked_install_token_is_not_active(tmp_path):
    home = MemoryHome(tmp_path / "service")
    target = HttpAgentTarget(port=1234, owner=Scope(org="local", user="owner"))
    target.prepare_home(home)
    install_id = "dsh-import"
    token = issue_token()
    token_path = home.installs_dir / install_id / "token"
    token_path.parent.mkdir(parents=True)
    token_path.write_text(token, encoding="utf-8")
    with closing(LocalTokenStore(str(home.root / "agent-tokens.db"))) as store:
        store.register(install_id, token_digest(token), target.owner, Role.USER)
        assert target.installation_active(home, install_id)
        store.revoke(install_id)
        assert not target.installation_active(home, install_id)
