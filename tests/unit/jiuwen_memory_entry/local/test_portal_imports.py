"""Portal import requests preserve authorization and per-source batch outcomes."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from jiuwen_memory.api import (
    BackendError,
    ConflictError,
    LLMTimeoutError,
    LocalTokenStore,
    PermissionDeniedError,
    Role,
    Scope,
    SpaceUnavailableError,
    Surface,
    ValidationError,
    issue_token,
    new_request_context,
    token_digest,
)
from jiuwen_memory.common.llm.llm_impl import openai_llm  # noqa: F401 - egress registration
from jiuwen_memory_entry.core.error_response import error_response
from jiuwen_memory_entry.local import portal_imports
from jiuwen_memory_entry.local.home import MemoryHome
from jiuwen_memory_entry.local.hosts.registry import workbuddy_import_projects
from jiuwen_memory_entry.local.http_agents import (
    AgentImportBusyError,
    AgentImportReloadingError,
    AgentImportStorageError,
    HttpAgentTarget,
)
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    STATE_DISCONNECTED,
    Installation,
    InstanceRef,
    _write_record,
    disconnect,
)
from jiuwen_memory_entry.local.locks import (
    file_lock,
    initialize_private_directory,
    private_directory,
)
from jiuwen_memory_entry.local.portal_agents import run_action
from jiuwen_memory_entry.local.portal_catalog import (
    ImportSource,
    SourceProbeError,
    client_cards,
    import_sources,
    import_target,
    scan_snapshot,
)
from jiuwen_memory_entry.local.portal_imports import (
    PortalAgentImports,
    PortalImportActivity,
    _ImportTask,
)
from jiuwen_memory_entry.local.scan import HOST_HOME_VARIABLES, ProbeResult, ScanReport
from jiuwen_memory_entry.local.service import LocalService, _LocalAgentImportTarget
from jiuwen_memory_entry.local.sync.engine import SyncEngine
from jiuwen_memory_entry.local.sync.grant import SyncGrant, change_grant
from jiuwen_memory_entry.local.sync.ledger import OutputRow, SourceRow, SyncLedger
from jiuwen_memory_entry.local.sync.model import ImportItem, ItemId, ScanResult, SyncReport
from jiuwen_memory_entry.local.sync.plan import PlanChanged
from tests.unit.jiuwen_memory_entry.local.fixtures import probe_programs

pytestmark = pytest.mark.unit


class _PrivateImportTarget(HttpAgentTarget):
    @property
    def requires_private_import_storage(self) -> bool:
        return True


class _InterceptConnection:
    def __init__(self, connection, error, fail):
        self._connection = connection
        self._error = error
        self._fail = fail

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, exc_type, exc, traceback):
        return self._connection.__exit__(exc_type, exc, traceback)

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def execute(self, sql, *args, **kwargs):
        if self._fail(sql):
            raise self._error
        return self._connection.execute(sql, *args, **kwargs)


def _intercept(connection, error, fail):
    return _InterceptConnection(connection, error, fail)


class _CommitFailingConnection(_InterceptConnection):
    def __init__(self, connection, error, trigger):
        super().__init__(connection, error, lambda _sql: False)
        self._commit_error = error
        self._trigger = trigger
        self._armed = False

    def execute(self, sql, *args, **kwargs):
        result = super().execute(sql, *args, **kwargs)
        if self._trigger(sql):
            self._armed = True
        return result

    def __exit__(self, exc_type, exc, traceback):
        if self._armed:
            self._connection.rollback()
            raise self._commit_error
        return super().__exit__(exc_type, exc, traceback)


def _sqlite_readonly_error(path):
    uri = path.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        try:
            db.execute(
                "INSERT INTO portal_import_grant VALUES ('install', 'target', '{}')"
            )
        except sqlite3.OperationalError as exc:
            return exc
    raise AssertionError("read-only database must reject the write")


def _sqlite_cantopen_error(path):
    uri = path.absolute().as_uri() + "?mode=rw"
    try:
        sqlite3.connect(uri, uri=True).close()
    except sqlite3.OperationalError as exc:
        return exc
    raise AssertionError("missing database must fail to open")


def _private_test_path(path, *, optional=False, directory=False):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        if optional:
            return None
        raise PermissionDeniedError(message="test import path is missing") from None
    expected = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if stat.S_ISLNK(info.st_mode) or not expected:
        raise PermissionDeniedError(message="test import path is not private")
    return path


def _initialize_test_private_directory(path):
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    return path


class ImportScenario:
    """Supply controlled reader and worker results while driving the public request API."""

    def __init__(self, tmp_path, monkeypatch, *, private_home=False, stub_sources=True):
        self.root = str(tmp_path)
        self.home = MemoryHome(tmp_path / "service")
        if private_home and os.name == "nt":
            initialize_private_directory(self.home.root)
            initialize_private_directory(self.home.data_dir)
        self.ledger_path = self.home.data_dir / "portal-import" / "local_sync.db"
        self.target = HttpAgentTarget(port=1234, owner=Scope(org="local", user="owner"))
        self.install = Installation(
            "codex-import", "codex", "connector", self.target.owner, "default",
            state=STATE_CONNECTED, instance=InstanceRef("codex", self.root),
        )
        self.source_key = import_target(self.install.instance)
        self.settings = {"llm": {"default": {"target": "openai", "params": {
            "llm_base_url": "https://model.example/v1",
        }}}}
        self.item_ids = ("fact|memory|fresh",)
        self.preview_counts = {}
        self.saved_grants = []
        self.grants = {}
        self.installs = {}
        self.sources = {
            self.source_key: ImportSource(
                self.source_key, self.install.host, (self.root,), ("fact", "session_turn"),
            ),
        }
        self.scans = []
        self.workers = []
        self.engine_options = {}
        self.apply_error = None
        self.apply_report = SyncReport()
        self.apply_scan = None
        self.load_grant_hook = None
        self.save_grant_hook = None
        self.target.prepare_home(self.home)
        self.register_token(self.install.install_id)
        if stub_sources:
            monkeypatch.setattr(
                HttpAgentTarget,
                "source_roots",
                lambda _target, _home, key, **_kwargs: self.sources.get(key),
            )
        monkeypatch.setattr("jiuwen_memory_entry.local.portal_imports.SyncEngine", self.engine)
        monkeypatch.setattr(
            "jiuwen_memory_entry.local.portal_imports.ThreadPoolExecutor",
            lambda **_: SimpleNamespace(submit=self.submit, shutdown=lambda **_: None),
        )

    def register_token(self, install_id):
        with closing(LocalTokenStore(str(self.home.root / "agent-tokens.db"))) as store:
            token = issue_token()
            token_path = self.home.installs_dir / install_id / "token"
            token_path.parent.mkdir(parents=True)
            token_path.write_text(token, encoding="utf-8")
            store.register(install_id, token_digest(token), self.target.owner, Role.USER)

    def revoke_token(self, install_id):
        with closing(LocalTokenStore(str(self.home.root / "agent-tokens.db"))) as store:
            store.revoke(install_id)

    def add_source(self, label: str, host: str = "hermes") -> str:
        key = hashlib.sha256(label.encode()).hexdigest()
        self.sources[key] = ImportSource(
            key, host, (f"{self.root}/{label}",), ("fact", "session_turn"),
        )
        return key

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

    def scan(
        self, _security, _install, _reader, _access, grant, *, dry_run, plan, retry_writes,
        source_lock_path,
    ):
        if not dry_run:
            assert plan is not None
            self.engine_options["source_lock_path"] = source_lock_path
            if self.apply_error is not None:
                raise self.apply_error
            if self.apply_scan is not None:
                return self.apply_scan(grant)
            return self.apply_report
        self.scans.append((grant, retry_writes))
        pending = retry_writes
        if pending is None:
            pending = {}
            for item_id in self.item_ids:
                pending[self.key(grant, item_id)] = item_id.rsplit("|", 1)[-1]
        report = SyncReport(added=len(pending), **self.preview_counts)
        for item_id in self.item_ids:
            key = self.key(grant, item_id)
            if key in pending:
                report.record_pending(
                    key, pending[key], item_id.partition("|")[0],
                )
        return report

    def key(self, grant, item_id):
        return f"{grant.grant_id}|{grant.target_space}|{self.root}|{item_id}"

    @contextmanager
    def endpoint(
        self, *, authorize=lambda *_: True, activity=None, target=None, api=None, **options,
    ):
        scenario = self

        class ScenarioPortalImports(PortalAgentImports):
            def _load_grant(self, install_id):
                if scenario.load_grant_hook is not None:
                    return scenario.load_grant_hook(self, install_id)
                if self._strict_storage:
                    return super()._load_grant(install_id)
                return scenario.load_grant(install_id)

            def _save_grant(self, install_id, grant, *, expected):
                if scenario.save_grant_hook is not None:
                    return scenario.save_grant_hook(
                        self, install_id, grant, expected=expected,
                    )
                if self._strict_storage:
                    return super()._save_grant(install_id, grant, expected=expected)
                return scenario.save_grant(install_id, grant, expected=expected)

            def prepare_storage_for_test(self):
                super()._prepare_storage()

            def open_db_for_test(self):
                return super()._open_db()

            def open_read_db_for_test(self):
                return super()._open_read_db()

            def pending_grant_for_test(self, plan_id):
                return self._plans[plan_id].grant

            def has_pending_plans_for_test(self):
                return bool(self._plans)

            def target_for_test(self):
                return self._target

        imports = ScenarioPortalImports(
            self.home, target or self.target, api or SimpleNamespace(receipt_epoch="test"),
            authorize,
            memory_settings=self.settings, activity=activity, **options,
        )
        try:
            yield imports
        finally:
            imports.close()

    def request(self, endpoint, action, *, source_key=None, **fields):
        return endpoint.request({
            "action": action, "source_key": source_key or self.source_key, **fields,
        }, None, None)

    def preview(self, endpoint, **fields):
        options = self.request(
            endpoint, "options", source_key=fields.get("source_key"),
        )
        return self.request(endpoint, "preview", source_id=options["source_id"], **fields)


@pytest.fixture(name="scenario")
def _scenario(tmp_path, monkeypatch):
    return ImportScenario(tmp_path, monkeypatch)


@pytest.fixture(name="private_scenario")
def _private_scenario(scenario, monkeypatch):
    monkeypatch.setattr("jiuwen_memory_entry.local.portal_imports._WINDOWS_STORAGE", True)
    monkeypatch.setattr(
        "jiuwen_memory_entry.local.portal_imports.initialize_private_directory",
        _initialize_test_private_directory,
    )
    monkeypatch.setattr(
        "jiuwen_memory_entry.local.portal_imports.verify_private_directory",
        lambda path, optional=False: _private_test_path(
            path, optional=optional, directory=True,
        ),
    )
    monkeypatch.setattr(
        "jiuwen_memory_entry.local.portal_imports.verify_private_file",
        lambda path, optional=False: _private_test_path(path, optional=optional),
    )
    scenario.target = _PrivateImportTarget(
        port=scenario.target.port, owner=scenario.target.owner,
    )
    return scenario


@pytest.fixture(name="workbuddy_sources")
def _workbuddy_sources(scenario, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("JIUWEN_WORKBUDDY_PROJECTS", raising=False)
    root = tmp_path / ".workbuddy"
    root.mkdir()
    project = tmp_path / "WorkBuddy" / "example" / ".workbuddy" / "memory"
    project.mkdir(parents=True)
    extra = tmp_path / "explicit" / ".workbuddy" / "memory"
    extra.mkdir(parents=True)
    scenario.root = str(root)
    scenario.install = replace(
        scenario.install, host="workbuddy",
        instance=InstanceRef("workbuddy", str(root), edition="community", scope="user"),
    )
    monkeypatch.setattr(
        HttpAgentTarget, "source_roots",
        lambda *_, **_kwargs: ImportSource(
            scenario.source_key, "workbuddy",
            (str(root), str(extra)), ("fact", "daily_log"),
            workbuddy_projects=workbuddy_import_projects(root, 10),
        ),
    )
    return root, project, extra


def test_workbuddy_only_grants_selected_roots_and_retries_that_subset(scenario, workbuddy_sources):
    root, project, extra = workbuddy_sources
    with scenario.endpoint() as imports:
        options = scenario.request(imports, "options")
        assert options["roots"] == [str(root), str(extra)]
        choices = {row["path"]: row for row in options["root_choices"]}
        assert not choices[str(root)]["project"]
        assert choices[str(project)]["project"] and choices[str(extra)]["project"]
        project_id = choices[str(project)]["id"]
        for invalid in ([], None, project_id, [str(project)], [project_id, project_id], [{}]):
            with pytest.raises(ValidationError):
                scenario.preview(imports, types=["fact"], root_ids=invalid)
        assert not scenario.scans
        scenario.preview(imports, types=["fact"])
        assert scenario.scans[-1][0].roots == (str(root), str(extra))
        preview = scenario.preview(imports, types=["fact"], root_ids=[project_id])
        assert scenario.scans[-1][0].roots == (str(project),)
        assert not scenario.saved_grants
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        assert scenario.saved_grants[-1].roots == (str(project),)
        scenario.apply_report = SyncReport(unconfirmed=1)
        scenario.workers.pop(0)()
        (project.parents[2] / "later" / ".workbuddy" / "memory").mkdir(parents=True)
        with pytest.raises(ValidationError):
            scenario.preview(imports, retry_job_id=preview["plan_id"], root_ids=[project_id])
        scenario.preview(imports, retry_job_id=preview["plan_id"])
        assert scenario.scans[-1][0].roots == (str(project),)


def test_disappearing_workbuddy_project_invalidates_preview_and_apply(scenario, workbuddy_sources):
    _, project, _ = workbuddy_sources
    with scenario.endpoint() as imports:
        options = scenario.request(imports, "options")
        project_id = next(c["id"] for c in options["root_choices"] if c["path"] == str(project))
        fields = dict(source_id=options["source_id"], types=["daily_log"], root_ids=[project_id])
        preview = scenario.request(imports, "preview", **fields)
        project.rmdir()
        with pytest.raises(ConflictError):
            scenario.request(imports, "preview", **fields)
        with pytest.raises(ConflictError):
            scenario.request(imports, "apply", plan_id=preview["plan_id"])
        assert not scenario.saved_grants and not scenario.workers


def test_other_hosts_reject_workbuddy_source_ids(scenario):
    with scenario.endpoint() as imports:
        assert "root_choices" not in scenario.request(imports, "options")
        with pytest.raises(ValidationError):
            scenario.preview(imports, types=["fact"], root_ids=["a" * 64])
        assert not scenario.scans


def test_workbuddy_discovery_only_offers_direct_or_configured_workspaces(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    default = tmp_path / "WorkBuddy" / "default"
    nested = default / "nested"
    custom = tmp_path / "custom"
    for path in (default, nested, custom):
        (path / ".workbuddy" / "memory").mkdir(parents=True)
    monkeypatch.setenv(
        "JIUWEN_WORKBUDDY_PROJECTS", os.pathsep.join([str(custom), str(custom), "relative"]),
    )
    configured = str(custom / ".workbuddy" / "memory")
    assert workbuddy_import_projects(tmp_path / "other-home", 10) == (configured,)
    home = tmp_path / ".workbuddy"
    assert workbuddy_import_projects(home, 0) == (configured,)
    assert workbuddy_import_projects(home, 10) == (
        configured, str(default / ".workbuddy" / "memory"),
    )


@pytest.mark.parametrize("policy", [None, {}, {"default_space": "own"}])
def test_import_uses_service_experience_policy_and_requires_dialogue_access(scenario, policy):
    if policy is not None:
        scenario.settings["globals"] = {"experience": policy}
    with scenario.endpoint() as imports:
        types = scenario.request(imports, "options")["types"]
        assert "session_turn" in types
        assert ("trajectory" in types) is (policy is not None)
        with pytest.raises(ValidationError):
            scenario.preview(imports, types=["trajectory"])
        if policy is None:
            with pytest.raises(ValidationError):
                scenario.preview(imports, types=["session_turn", "trajectory"])
        else:
            assert scenario.preview(imports, types=["session_turn", "trajectory"])["plan_id"]


@pytest.mark.parametrize("failure", ["truncated", "listing", "project", "missing"])
def test_incomplete_workbuddy_project_scan_preserves_user_root(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("JIUWEN_WORKBUDDY_PROJECTS", raising=False)
    home = tmp_path / ".workbuddy"
    default = tmp_path / "WorkBuddy"
    memory = default / "example" / ".workbuddy" / "memory"
    memory.mkdir(parents=True)
    key = import_target(InstanceRef("workbuddy", str(home), edition="community"))
    report = ScanReport([ProbeResult(
        "workbuddy", {"config_root": str(home), "edition": "community"},
        (), (str(home),), ("fact",), "found",
    )], [], [])
    assert import_sources(key, report).workbuddy_projects == (str(memory),)
    if failure == "missing":
        memory.rmdir()
    elif failure in {"listing", "project"}:
        method, blocked = ("iterdir", default) if failure == "listing" else ("is_dir", memory)
        original = getattr(Path, method)

        def check_path(path):
            if path == blocked:
                raise PermissionError("project unavailable")
            return original(path)

        monkeypatch.setattr(Path, method, check_path)
    source = import_sources(key, report, max_entries=0 if failure == "truncated" else 10)
    assert source.roots == (str(home),) and not source.workbuddy_projects
    assert source.incomplete is (failure != "missing")


def test_queued_import_allows_preview_but_rejects_same_install_duplicate(scenario):
    activity = PortalImportActivity()
    with scenario.endpoint(activity=activity) as imports:
        first = scenario.preview(imports, types=["fact"])
        job = scenario.request(imports, "apply", plan_id=first["plan_id"])["job"]
        assert job["state"] == "queued"

        second = scenario.preview(imports, types=["fact"])
        with pytest.raises(AgentImportBusyError) as caught:
            scenario.request(imports, "apply", plan_id=second["plan_id"])
        status, body, _ = error_response(caught.value)
        assert (status, body["error"]) == (409, "AgentImportBusyError")
        scenario.workers.pop()()
        assert scenario.request(imports, "status")["job"]["state"] == "complete"


@pytest.mark.parametrize("shared", [False, True], ids=["personal", "shared"])
def test_preview_reports_profile_from_frozen_pending_items(scenario, shared):
    scenario.sources[scenario.source_key] = replace(
        scenario.sources[scenario.source_key],
        types=("profile", "fact"),
    )
    scope = Scope(org="local", space="default") if shared else None
    with scenario.endpoint(shared_scope=scope) as imports:
        scenario.item_ids = ("fact|memory|fresh",)
        assert scenario.preview(imports, types=["fact"])["contains_profile"] is False

        scenario.item_ids = ("profile|USER|fresh", "fact|memory|fresh")
        preview = scenario.preview(imports, types=["profile", "fact"])
        assert preview["contains_profile"] is True


def test_shared_import_does_not_expose_a_reader_snapshot(scenario):
    shared = Scope(org="local", space="default")
    with scenario.endpoint(shared_scope=shared) as imports:
        options = scenario.request(imports, "options")
        assert options["target"] == {"org": "local", "space": "default"}
        assert "readers" not in options
        preview = scenario.preview(imports, types=["fact"])
        assert preview["target"] == options["target"]
        assert "readers" not in preview
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        scenario.workers.pop(0)()
        job = scenario.request(imports, "status", job_id=preview["plan_id"])["job"]
        assert job["state"] == "complete"
        assert len(scenario.saved_grants) == 1
        assert "visible_snapshot" not in scenario.saved_grants[0].as_dict()


def test_shared_import_marks_authorization_change_as_changed(scenario):
    allowed = [True]
    with scenario.endpoint(
        authorize=lambda *_: allowed[0],
        shared_scope=Scope(org="local", space="default"),
    ) as imports:
        preview = scenario.preview(imports, types=["fact"])
        scenario.home.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(scenario.home.data_dir, 0o700)
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        original_scan = scenario.scan

        def scan(
            security, install, reader, access, grant, *, dry_run, plan, retry_writes,
            source_lock_path,
        ):
            if not dry_run:
                allowed[0] = False
                assert not scenario.engine_options["grant_check"](grant)
                return SyncReport(failed=[("", "SyncAuthorizationChanged")])
            return original_scan(
                security, install, reader, access, grant,
                dry_run=dry_run, plan=plan, retry_writes=retry_writes,
                source_lock_path=source_lock_path,
            )

        scenario.scan = scan
        scenario.workers.pop(0)()

        allowed[0] = True
        job = scenario.request(imports, "status", job_id=preview["plan_id"])["job"]
        assert job["state"] == "changed"
        assert scenario.request(imports, "options")["job"] is None


def test_shared_retry_preview_rejects_missing_ledger(scenario):
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        options = scenario.request(imports, "options")
        preview = scenario.request(
            imports,
            "preview",
            source_id=options["source_id"],
            types=["fact"],
        )
        scenario.home.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(scenario.home.data_dir, 0o700)
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        scenario.apply_report = SyncReport(unconfirmed=1)
        scenario.workers.pop(0)()

        ledger = scenario.home.data_dir / "local_sync.db"
        assert ledger.is_file()
        ledger.unlink()

        with pytest.raises(ConflictError, match="result changed"):
            scenario.request(
                imports,
                "preview",
                source_id=options["source_id"],
                retry_job_id=preview["plan_id"],
            )


def test_shared_retry_cannot_replace_the_jobs_confirmed_grant(scenario):
    _prepare_shared_home(scenario.home)
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        first = scenario.preview(imports, types=["session_turn"])
        scenario.request(imports, "apply", plan_id=first["plan_id"])
        scenario.apply_report = SyncReport(unconfirmed=1)
        scenario.workers.pop(0)()
        options = scenario.request(imports, "options")
        payload = {"source_id": options["source_id"], "retry_job_id": first["plan_id"]}
        unchanged = scenario.request(imports, "preview", **payload)
        assert unchanged["retry_requires_confirmation"] is False
        scenario.grants[scenario.source_key] = change_grant(
            scenario.saved_grants[-1], types={"fact", "session_turn"},
        )
        with pytest.raises(ConflictError, match="authorization changed"):
            scenario.request(imports, "preview", **payload)


@pytest.mark.parametrize("shared", [False, True], ids=["personal", "shared"])
def test_unconfirmed_retry_reuses_expanded_ordinary_preview_scope(scenario, shared):
    scope = Scope(org="local", space="default") if shared else None
    ledger_path = scenario.home.data_dir / "local_sync.db" if shared else scenario.ledger_path
    namespace = "portal" if shared else ""

    def record_unconfirmed(grant):
        with closing(SyncLedger(ledger_path, namespace=namespace)) as ledger:
            ledger.put_source(SourceRow(
                scenario.source_key, scenario.root, scenario.item_ids[0],
                grant.target_space, "d-1", op_id="op-1",
                grant_id=grant.grant_id, state="unconfirmed", last_seen=time.time(),
            ))
        return SyncReport(unconfirmed=1)

    scenario.apply_scan = record_unconfirmed
    with scenario.endpoint(shared_scope=scope) as imports:
        first = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=first["plan_id"])
        scenario.workers.pop(0)()
        old = scenario.grants[scenario.source_key]

        broad = scenario.preview(imports, types=["fact", "session_turn"])
        candidate = imports.pending_grant_for_test(broad["plan_id"])
        assert candidate.version == old.version + 1
        assert candidate.types == {"fact", "session_turn"}
        assert scenario.grants[scenario.source_key] == old

        options = scenario.request(imports, "options")
        retry = scenario.request(
            imports,
            "preview",
            source_id=options["source_id"],
            reimport_unconfirmed=True,
            plan_id=broad["plan_id"],
        )
        assert retry["plan_id"]
        assert retry["reimport_unconfirmed"] is True
        assert scenario.grants[scenario.source_key] == old

        scenario.request(imports, "apply", plan_id=retry["plan_id"])
        assert scenario.grants[scenario.source_key] == candidate


def test_unconfirmed_retry_rejects_scope_changed_after_ordinary_preview(scenario):
    def record_unconfirmed(grant):
        with closing(SyncLedger(scenario.ledger_path)) as ledger:
            ledger.put_source(SourceRow(
                scenario.source_key, scenario.root, scenario.item_ids[0],
                grant.target_space, "d-1", op_id="op-1",
                grant_id=grant.grant_id, state="unconfirmed", last_seen=time.time(),
            ))
        return SyncReport(unconfirmed=1)

    scenario.apply_scan = record_unconfirmed
    with scenario.endpoint() as imports:
        first = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=first["plan_id"])
        scenario.workers.pop(0)()
        broad = scenario.preview(imports, types=["fact", "session_turn"])
        options = scenario.request(imports, "options")
        scenario.grants[scenario.source_key] = change_grant(
            scenario.grants[scenario.source_key], types={"session_turn"},
        )

        with pytest.raises(ConflictError, match="authorization changed"):
            scenario.request(
                imports,
                "preview",
                source_id=options["source_id"],
                reimport_unconfirmed=True,
                plan_id=broad["plan_id"],
            )


def test_shared_import_activity_queues_a_second_target_manager(scenario):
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
        second_preview = scenario.preview(second, types=["fact"])
        second_job = scenario.request(second, "apply", plan_id=second_preview["plan_id"])["job"]

        assert second_job["state"] == "queued"
        assert scenario.request(second, "status")["job"]["queue_position"] == 1


def test_shared_activity_keeps_same_scope_job_queued(scenario):
    activity = PortalImportActivity()
    with (
        scenario.endpoint(activity=activity) as first,
        scenario.endpoint(activity=activity) as second,
    ):
        preview = scenario.preview(first, types=["fact"])
        scenario.request(first, "apply", plan_id=preview["plan_id"])

        job = second.latest_jobs([scenario.source_key])[scenario.source_key]
        assert job["state"] == "queued"


def test_activity_submits_only_one_drain_while_pending(monkeypatch):
    submitted = []

    class Executor:
        def __init__(self, **_):
            pass

        @staticmethod
        def submit(drain):
            submitted.append(drain)

        @staticmethod
        def shutdown(**_):
            pass

    monkeypatch.setattr(
        "jiuwen_memory_entry.local.portal_imports.ThreadPoolExecutor",
        Executor,
    )
    activity = PortalImportActivity()
    try:
        for index in range(3):
            activity.enqueue(_ImportTask(
                plan_id=f"{index + 1:032x}",
                install_id=f"install-{index}",
                target="target",
                run=lambda: None,
            ))
    finally:
        activity.close()

    assert len(submitted) == 1


def test_reload_pending_blocks_new_imports_before_existing_queue_drains(monkeypatch):
    class Executor:
        def __init__(self, **_):
            pass

        @staticmethod
        def submit(_drain):
            pass

        @staticmethod
        def shutdown(**_):
            pass

    monkeypatch.setattr(
        "jiuwen_memory_entry.local.portal_imports.ThreadPoolExecutor",
        Executor,
    )
    activity = PortalImportActivity()
    try:
        activity.enqueue(_ImportTask(
            plan_id=f"{1:032x}",
            install_id="running",
            target="target",
            run=lambda: None,
        ))
        activity.reload_pending = True
        assert not activity.accepts("another", "target")
        stopped, current = activity.stop_target("target")
        assert len(stopped) == 1 and current is None
        assert not activity.busy()
        assert not activity.accepts("another", "target")
    finally:
        activity.close()


def test_apply_rejects_reload_pending_without_creating_a_job(scenario):
    activity = PortalImportActivity()
    try:
        with scenario.endpoint(activity=activity) as imports:
            plan = scenario.preview(imports, types=["fact"])
            activity.reload_pending = True
            with pytest.raises(AgentImportReloadingError) as caught:
                scenario.request(imports, "apply", plan_id=plan["plan_id"])
            status, body, _ = error_response(caught.value)
            assert (status, body["error"]) == (409, "AgentImportReloadingError")
            assert scenario.request(imports, "status")["job"] is None
            assert not scenario.workers
            assert not scenario.saved_grants
    finally:
        activity.close()


def test_reload_pending_preserves_idempotent_replay_and_busy_priority(scenario):
    activity = PortalImportActivity()
    try:
        with scenario.endpoint(activity=activity) as imports:
            first = scenario.preview(imports, types=["fact"])
            second = scenario.preview(imports, types=["fact"])
            original = scenario.request(imports, "apply", plan_id=first["plan_id"])["job"]
            activity.reload_pending = True

            replay = scenario.request(imports, "apply", plan_id=first["plan_id"])["job"]
            assert replay["job_id"] == original["job_id"]
            with pytest.raises(AgentImportBusyError):
                scenario.request(imports, "apply", plan_id=second["plan_id"])
    finally:
        activity.close()


def test_concurrent_plans_for_the_same_source_enqueue_only_one_job(scenario, monkeypatch):
    probes = Barrier(2, timeout=5)

    def probe(_target, _home, key, **_kwargs):
        probes.wait()
        return scenario.sources[key]

    with scenario.endpoint() as imports, ThreadPoolExecutor(max_workers=2) as pool:
        plans = [scenario.preview(imports, types=["fact"])["plan_id"] for _ in range(2)]
        monkeypatch.setattr(HttpAgentTarget, "source_roots", probe)
        pending = [pool.submit(scenario.request, imports, "apply", plan_id=p) for p in plans]
        busy = [
            task for task in pending if isinstance(task.exception(timeout=10), AgentImportBusyError)
        ]
        assert len(busy) == 1
        winner, = [task.result()["job"] for task in pending if task not in busy]
        assert winner["state"] == "queued"
        assert imports.recent_jobs([scenario.source_key]) == [winner]
        assert len(scenario.saved_grants) == len(scenario.workers) == 1


@pytest.mark.parametrize("error", [RuntimeError, AgentImportBusyError])
def test_failed_enqueue_interrupts_job_without_consuming_plan(scenario, monkeypatch, error):
    def reject(_task):
        raise error()

    if error is RuntimeError:
        monkeypatch.setattr(scenario, "submit", reject)
    activity = PortalImportActivity()
    if error is AgentImportBusyError:
        monkeypatch.setattr(activity, "enqueue", reject)
    with scenario.endpoint(activity=activity) as imports:
        plan_id = scenario.preview(imports, types=["fact"])["plan_id"]
        with pytest.raises(error):
            scenario.request(imports, "apply", plan_id=plan_id)
        job = scenario.request(imports, "status", job_id=plan_id)["job"]
        assert job["state"] == "interrupted"
        assert not activity.busy() and not scenario.workers
        assert imports.has_pending_plans_for_test()
        assert scenario.request(imports, "apply", plan_id=plan_id)["job"] == job


def test_distinct_scopes_use_distinct_job_partitions(scenario):
    activity = PortalImportActivity()
    second_target = replace(scenario.target, write_scope=Scope(org="local", user="other"))
    with (
        scenario.endpoint(activity=activity) as first,
        scenario.endpoint(activity=activity, target=second_target) as second,
    ):
        preview = scenario.preview(first, types=["fact"])
        scenario.request(first, "apply", plan_id=preview["plan_id"])

        assert first.latest_jobs([scenario.source_key])[scenario.source_key][
            "state"
        ] == "queued"
        assert second.latest_jobs([scenario.source_key]) == {}
        assert second.recent_jobs([scenario.source_key]) == []


def test_completed_import_has_no_queue_position_before_worker_returns(scenario, monkeypatch):
    activity = PortalImportActivity()
    enqueue = activity.enqueue
    observed = []

    def capture_completion(task):
        def run():
            task.run()
            # The result is committed, but the FIFO still owns its current task.
            observed.append(scenario.request(imports, "status", job_id=task.plan_id)["job"])
            latest, recent = imports.job_snapshot([scenario.source_key])
            observed.extend([latest[scenario.source_key], recent[0]])

        enqueue(replace(task, run=run))

    monkeypatch.setattr(activity, "enqueue", capture_completion)
    with scenario.endpoint(activity=activity) as imports:
        preview = scenario.preview(imports, types=["fact"])
        queued = scenario.request(imports, "apply", plan_id=preview["plan_id"])["job"]
        assert (queued["state"], queued["queue_position"]) == ("queued", 1)
        scenario.workers.pop()()
        completed = scenario.request(imports, "status")["job"]
        assert (completed["state"], completed["queue_position"]) == ("complete", None)
        assert observed == [completed] * 3


def test_shared_activity_runs_queued_imports_in_order(scenario, monkeypatch):
    activity = PortalImportActivity()
    queued = [scenario.add_source("hermes-first"), scenario.add_source("hermes-second")]
    entered = Event()
    release = Event()
    order = []
    scan = scenario.scan

    def paused_scan(*args, **kwargs):
        if not kwargs["dry_run"]:
            if not entered.is_set():
                entered.set()
                assert release.wait(10)
            order.append(args[1].install_id)
        return scan(*args, **kwargs)

    with (
        scenario.endpoint(activity=activity) as imports,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        first = scenario.preview(imports, types=["fact"])
        first_job = scenario.request(imports, "apply", plan_id=first["plan_id"])["job"]
        monkeypatch.setattr(scenario, "scan", paused_scan)
        worker = pool.submit(scenario.workers.pop(0))
        assert entered.wait(5)
        jobs = []
        for position, source_key in enumerate(queued, 2):
            preview = scenario.preview(imports, source_key=source_key, types=["fact"])
            job = scenario.request(
                imports, "apply", source_key=source_key, plan_id=preview["plan_id"],
            )["job"]
            assert (job["state"], job["queue_position"]) == ("queued", position)
            jobs.append(job)
            time.sleep(0.01)
        latest, tasks = imports.job_snapshot([scenario.source_key, *queued], limit=1)
        assert [
            (item["state"], item["install_id"], item["queue_position"]) for item in tasks[:3]
        ] == [
            ("running", scenario.source_key, 1),
            ("queued", queued[0], 2),
            ("queued", queued[1], 3),
        ]
        assert {
            source_key: job["state"] for source_key, job in latest.items()
        } == {
            scenario.source_key: "running",
            queued[0]: "queued",
            queued[1]: "queued",
        }
        release.set()
        worker.result(timeout=5)

        first_job = scenario.request(imports, "status", job_id=first_job["job_id"])["job"]
        queued_jobs = [
            scenario.request(
                imports, "status", source_key=source_key, job_id=job["job_id"],
            )["job"]
            for source_key, job in zip(queued, jobs, strict=True)
        ]
        assert [first_job["state"], *(job["state"] for job in queued_jobs)] == ["complete"] * 3
        assert order == [scenario.source_key, *queued]


def test_options_show_queue_position_even_if_source_is_unavailable(scenario):
    with scenario.endpoint() as imports:
        plan = scenario.preview(imports, types=["fact"])
        job = scenario.request(imports, "apply", plan_id=plan["plan_id"])["job"]
        assert scenario.request(imports, "options")["job"] == job
        scenario.sources.clear()
        assert scenario.request(imports, "options")["job"] == job


@pytest.mark.parametrize("action", ["preview", "apply"])
def test_local_probe_failure_allows_retrying_the_same_import_request(scenario, action):
    source = json.dumps(asdict(scenario.sources[scenario.source_key])).encode()
    output = source

    def probe(command, **_kwargs):
        return subprocess.CompletedProcess(command, 0, output)

    target = _LocalAgentImportTarget(scenario.target.owner, probe)
    with scenario.endpoint(target=target) as imports:
        options = scenario.request(imports, "options")
        fields = {"source_id": options["source_id"], "types": ["fact"]}
        if action == "apply":
            preview = scenario.request(imports, "preview", **fields)
            fields = {"plan_id": preview["plan_id"]}

        output = b"{}"
        with pytest.raises(ConflictError, match="source changed"):
            scenario.request(imports, action, **fields)

        output = b'{"roots": [], "types": []}'
        with pytest.raises(BackendError) as caught:
            scenario.request(imports, action, **fields)
        status, body, _ = error_response(caught.value)
        assert (status, body["error"], body["retryable"]) == (503, "BackendError", True)
        assert not scenario.saved_grants and not scenario.workers

        output = source
        result = scenario.request(imports, action, **fields)
        if action == "preview":
            assert result["plan_id"]
        else:
            assert result["job"]["job_id"] == fields["plan_id"]
            output = b"invalid"
            assert scenario.request(imports, "options")["job"] == result["job"]


def _local_probe_target(scenario, homes):
    operator = scenario.home.run_dir / "portal-operator"
    operator.mkdir(parents=True)
    (operator / "host-homes.json").write_text(json.dumps(homes), encoding="utf-8")

    def probe(command, **_kwargs):
        with patch.dict(os.environ):
            data = run_action(scenario.home, "sources", command[-1])
        return subprocess.CompletedProcess(command, 0, json.dumps(data).encode())

    return _LocalAgentImportTarget(scenario.target.owner, probe)


@pytest.mark.parametrize("failure", ["read", "truncated"])
def test_incomplete_local_scan_retries_requests_and_interrupts_queue(
    scenario, monkeypatch, failure,
):
    source = ProbeResult(
        "codex", {"config_root": scenario.root}, (), (scenario.root,), ("fact",), "found",
    )
    report = ScanReport([source], [], [])
    monkeypatch.setattr("jiuwen_memory_entry.local.portal_agents.probe_all", lambda _: report)
    target = _local_probe_target(scenario, {})
    with scenario.endpoint(target=target) as imports:
        options = scenario.request(imports, "options")
        fields = {"source_id": options["source_id"], "types": ["fact"]}
        plan_id = scenario.request(imports, "preview", **fields)["plan_id"]
        report.results.clear()
        if failure == "read":
            report.read_failed = True
        else:
            report.truncated.append("entry limit reached")
        for action, payload in (("preview", fields), ("apply", {"plan_id": plan_id})):
            with pytest.raises(BackendError) as caught:
                scenario.request(imports, action, **payload)
            assert error_response(caught.value)[0] == 503
        assert not scenario.workers and not scenario.saved_grants
        report.results.append(source)
        scenario.request(imports, "apply", plan_id=plan_id)
        report.results.clear()
        assert scenario.request(imports, "options")["job"]["state"] == "queued"
        scenario.workers.pop()()
        assert scenario.request(imports, "status", job_id=plan_id)["job"]["state"] == "interrupted"


@pytest.mark.parametrize("endpoint", ["local", "http"])
@pytest.mark.parametrize("failure", ["hermes", "codex", "removed"])
def test_partial_hermes_probe_only_blocks_missing_scope(
    tmp_path, monkeypatch, caplog, endpoint, failure,
):
    scenario = ImportScenario(tmp_path, monkeypatch, stub_sources=False)
    probe_programs(tmp_path, monkeypatch)
    homes = {name: str(tmp_path / name) for name in HOST_HOME_VARIABLES}
    for name, home in homes.items():
        monkeypatch.setenv(name, home)
    hermes = Path(homes["JIUWEN_HERMES_HOME"])
    (hermes / "memories").mkdir(parents=True)
    database = hermes / "state.db"
    database.touch()
    codex = Path(homes["JIUWEN_CODEX_HOME"]) / "config.toml"
    codex.parent.mkdir()
    codex.touch()
    scenario.source_key = import_target(InstanceRef("hermes", str(hermes)))
    target = _local_probe_target(scenario, homes) if endpoint == "local" else scenario.target
    is_file = Path.is_file
    blocked = None

    def check_file(path):
        if path == blocked:
            raise PermissionError(f"cannot read {path}")
        return is_file(path)

    monkeypatch.setattr(Path, "is_file", check_file)
    with scenario.endpoint(target=target) as imports:
        options = scenario.request(imports, "options")
        assert "session_turn" in options["types"]
        fields = {"source_id": options["source_id"], "types": ["session_turn"]}
        plan_id = scenario.request(imports, "preview", **fields)["plan_id"]
        if failure == "removed":
            database.unlink()
        else:
            blocked = database if failure == "hermes" else codex
        if failure == "codex":
            assert scenario.request(imports, "preview", **fields)["plan_id"]
        else:
            assert scenario.request(imports, "options")["types"] == ["fact", "profile"]
            error = BackendError if failure == "hermes" else ConflictError
            for action, payload in (("preview", fields), ("apply", {"plan_id": plan_id})):
                with pytest.raises(error) as caught:
                    scenario.request(imports, action, **payload)
                assert error_response(caught.value)[0] == (503 if failure == "hermes" else 409)
            assert not scenario.saved_grants and not scenario.workers
            blocked = None
            database.touch()
            assert scenario.request(imports, "preview", **fields)["plan_id"]
        scenario.request(imports, "apply", plan_id=plan_id)
        if failure == "hermes":
            blocked = database
        elif failure == "removed":
            database.unlink()
        scenario.workers.pop()()
        job = scenario.request(imports, "status", job_id=plan_id)["job"]
        expected = {"hermes": "interrupted", "codex": "complete", "removed": "changed"}
        assert job["state"] == expected.get(failure)
        if failure == "hermes":
            assert "incomplete source scan" in caplog.text and str(database) not in caplog.text
            with pytest.raises(BackendError):
                scenario.preview(imports, retry_job_id=plan_id)


def test_http_probe_only_rejects_missing_source_on_incomplete_scan(tmp_path, monkeypatch):
    home = MemoryHome(tmp_path)
    report = ScanReport([], [], ["outside scan roots"])
    monkeypatch.setattr("jiuwen_memory_entry.local.scan.probe_all", lambda _: report)
    assert HttpAgentTarget.source_roots(home, "key", raise_on_failure=True) is None
    report.truncated.append("limit reached")
    assert HttpAgentTarget.source_roots(home, "key") is None
    with pytest.raises(SourceProbeError):
        HttpAgentTarget.source_roots(home, "key", raise_on_failure=True)


@pytest.mark.parametrize(("failure", "reason"), [
    ("timeout", "TimeoutExpired"),
    ("stopping", "OSError"),
    ("exit", "exit code 7"),
    ("invalid", "JSON"),
    ("missing_homes", "invalid source response"),
    ("wrong_key", "invalid source response"),
    ("invalid_incomplete", "invalid source fields"),
    ("missing", "source changed"),
])
def test_queued_local_probe_distinguishes_failure_from_missing_source(
    scenario, caplog, failure, reason,
):
    result = json.dumps(asdict(scenario.sources[scenario.source_key])).encode()

    def probe(command, **kwargs):
        if result is None:
            if failure == "timeout":
                raise subprocess.TimeoutExpired("private-command", kwargs["timeout"])
            if failure == "stopping":
                raise OSError("private-path")
            output = {
                "missing": b"{}",
                "missing_homes": b'{"roots": [], "types": []}',
                "wrong_key": b'{"install_id": "private-key"}',
                "invalid_incomplete": json.dumps({
                    **asdict(scenario.sources[scenario.source_key]), "incomplete": "false",
                }).encode(),
            }.get(failure, b"private-output")
            return subprocess.CompletedProcess(command, 7 if failure == "exit" else 0, output)
        return subprocess.CompletedProcess(command, 0, result)

    target = _LocalAgentImportTarget(scenario.target.owner, probe)
    with scenario.endpoint(target=target) as imports:
        plan = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=plan["plan_id"])
        result = None
        assert target.source_roots(scenario.home, scenario.source_key) is None
        scenario.workers.pop()()
        job = scenario.request(imports, "status")["job"]
        assert job["state"] == ("changed" if failure == "missing" else "interrupted")
        assert any(job["job_id"] in line and reason in line for line in caplog.messages)
        assert "private-" not in caplog.text


def test_queued_import_omits_unexpected_error_details(scenario, monkeypatch, caplog):
    def unavailable(*_args, **_kwargs):
        raise OSError("cannot access /private/agent-history")

    with scenario.endpoint() as imports:
        plan = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=plan["plan_id"])
        monkeypatch.setattr(HttpAgentTarget, "source_roots", unavailable)
        scenario.workers.pop()()
        job = scenario.request(imports, "status")["job"]
        assert job["state"] == "interrupted"
        assert any(job["job_id"] in line and "OSError" in line for line in caplog.messages)
        assert "agent-history" not in caplog.text


@pytest.mark.parametrize(("diff", "reason"), [
    (None, "added=1 changed=2 removed=1"),
    ("import preview could not be verified", "import read issues changed"),
    ({"error": "private-text"}, "import plan changed"),
])
def test_import_logs_only_safe_reasons_when_scan_differs(scenario, caplog, diff, reason):
    with scenario.endpoint() as imports:
        plan = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=plan["plan_id"])
        scenario.apply_error = PlanChanged(diff) if diff else PlanChanged(
            added=[scenario.root], changed=["private-item", "private-text"], removed=["private-id"],
        )
        scenario.workers.pop()()
        job = scenario.request(imports, "status")["job"]
        assert job["state"] == "changed"
        assert f"Agent import {job['job_id']} (codex) changed: {reason}" in caplog.messages
        assert scenario.root not in caplog.text and "private-" not in caplog.text


def test_shutdown_during_source_lookup_interrupts_the_import(scenario, monkeypatch):
    with scenario.endpoint() as imports:
        plan = scenario.preview(imports, types=["fact"])
        job = scenario.request(imports, "apply", plan_id=plan.get("plan_id")).get("job")
        closing_import = []

        def interrupted(*_args, **_kwargs):
            closing_import.append(imports.prepare_close())
            return None

        monkeypatch.setattr(HttpAgentTarget, "source_roots", interrupted)
        scenario.workers.pop(0)()
        imports.wait_closed(closing_import.pop())
        result = scenario.request(imports, "status", job_id=job.get("job_id"))
        assert result.get("job").get("state") == "interrupted"


def test_close_waits_for_running_import_and_interrupts_queued(scenario, monkeypatch):
    activity = PortalImportActivity()
    queued = scenario.add_source("hermes-wait")
    entered = Event()
    release = Event()
    scan = scenario.scan

    def paused_scan(*args, **kwargs):
        if not kwargs["dry_run"]:
            entered.set()
            assert release.wait(10)
        return scan(*args, **kwargs)

    with (
        scenario.endpoint(activity=activity) as imports,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        monkeypatch.setattr(scenario, "scan", paused_scan)
        first = scenario.preview(imports, types=["fact"])
        job = scenario.request(imports, "apply", plan_id=first["plan_id"])["job"]
        worker = pool.submit(scenario.workers.pop(0))
        assert entered.wait(5)

        other = scenario.preview(imports, source_key=queued, types=["fact"])
        pending = scenario.request(
            imports, "apply", source_key=queued, plan_id=other["plan_id"],
        )["job"]
        close_future = pool.submit(imports.close)

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            pending = scenario.request(
                imports, "status", source_key=queued, job_id=pending["job_id"],
            )["job"]
            if pending["state"] == "interrupted":
                break
            time.sleep(0.01)
        assert pending["state"] == "interrupted"
        assert not close_future.done(), "reload close must wait for the running import"

        release.set()
        worker.result(timeout=5)
        close_future.result(timeout=5)
        assert scenario.request(imports, "status", job_id=job["job_id"])["job"]["state"] in {
            "complete", "partial", "interrupted",
        }


def test_close_stops_all_targets_before_waiting(scenario, monkeypatch):
    activity = PortalImportActivity()
    queued = scenario.add_source("hermes-other")
    other_target = replace(
        scenario.target,
        write_scope=Scope(org="local", space="other-target", user="owner", agent="main"),
    )
    entered = Event()
    release = Event()
    started = []
    scan = scenario.scan

    def paused_scan(*args, **kwargs):
        if not kwargs["dry_run"]:
            started.append(args[1].install_id)
            if not entered.is_set():
                entered.set()
                assert release.wait(10)
        return scan(*args, **kwargs)

    with (
        scenario.endpoint(activity=activity) as first,
        scenario.endpoint(activity=activity, target=other_target) as second,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        monkeypatch.setattr(scenario, "scan", paused_scan)
        preview = scenario.preview(first, types=["fact"])
        scenario.request(first, "apply", plan_id=preview["plan_id"])
        worker = pool.submit(scenario.workers.pop(0))
        assert entered.wait(5)

        other = scenario.preview(second, source_key=queued, types=["fact"])
        pending = scenario.request(
            second, "apply", source_key=queued, plan_id=other["plan_id"],
        )["job"]
        prepared = activity.prepare_close((first, second))
        close_future = pool.submit(activity.finish_close, prepared)

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            pending = scenario.request(
                second, "status", source_key=queued, job_id=pending["job_id"],
            )["job"]
            if pending["state"] == "interrupted":
                break
            time.sleep(0.01)
        assert pending["state"] == "interrupted"
        assert not close_future.done()

        release.set()
        worker.result(timeout=5)
        close_future.result(timeout=5)
        assert started == [scenario.source_key]


def test_failed_import_task_does_not_stop_queue():
    activity = PortalImportActivity()
    entered = Event()
    release = Event()
    second_ran = Event()
    third_ran = Event()
    order = []

    def first():
        entered.set()
        assert release.wait(5)
        order.append("first")
        raise RuntimeError("task storage failed")

    def second():
        order.append("second")
        second_ran.set()

    def third():
        order.append("third")
        third_ran.set()

    def task(plan_id, install_id, run):
        return _ImportTask(plan_id, install_id, "target", run)

    try:
        activity.enqueue(task("a" * 32, "first", first))
        assert entered.wait(5)
        activity.enqueue(task("b" * 32, "second", second))
        release.set()
        assert second_ran.wait(5)
        activity.enqueue(task("c" * 32, "third", third))
        assert third_ran.wait(5)
        assert order == ["first", "second", "third"]
    finally:
        activity.close()


def test_manager_restart_interrupts_queued_import_without_running_it(scenario):
    with scenario.endpoint() as imports:
        preview = scenario.preview(imports, types=["fact"])
        job = scenario.request(imports, "apply", plan_id=preview["plan_id"])["job"]
        assert job["state"] == "queued"

    with scenario.endpoint() as resumed:
        job = scenario.request(resumed, "status", job_id=job["job_id"])["job"]
        assert (job["state"], job["unprocessed"]) == ("interrupted", 1)


@pytest.mark.parametrize("change,reason", [
    ("authorize", None),
    ("grant", "Agent import authorization changed"),
    ("egress", "import data destinations changed"),
])
def test_queued_import_rechecks_when_turn_arrives(
    scenario, monkeypatch, caplog, change, reason,
):
    activity = PortalImportActivity()
    second = scenario.add_source("hermes-import")
    target_active = True
    entered = Event()
    release = Event()
    scan = scenario.scan

    def paused_scan(*args, **kwargs):
        if not kwargs["dry_run"] and not entered.is_set():
            entered.set()
            assert release.wait(10)
        return scan(*args, **kwargs)

    def authorize(_security, operation):
        return operation == "read" or target_active

    with (
        scenario.endpoint(activity=activity, authorize=authorize) as imports,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        first = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=first["plan_id"])
        monkeypatch.setattr(scenario, "scan", paused_scan)
        worker = pool.submit(scenario.workers.pop(0))
        assert entered.wait(5)
        second_preview = scenario.preview(
            imports, source_key=second, types=["fact"],
        )
        second_job = scenario.request(
            imports, "apply", source_key=second, plan_id=second_preview["plan_id"],
        )["job"]
        if change == "authorize":
            target_active = False
        elif change == "grant":
            scenario.grants.pop(second)
        else:
            scenario.settings["llm"]["default"]["params"]["llm_base_url"] = (
                "https://changed.example/v1"
            )
        release.set()
        worker.result(timeout=5)

        job = scenario.request(
            imports, "status", source_key=second, job_id=second_job["job_id"],
        )["job"]
        assert job["state"] == ("interrupted" if change == "authorize" else "changed")
        if reason:
            assert f"Agent import {job['job_id']} (hermes) changed: {reason}" in caplog.text
            assert "changed.example" not in caplog.text


def test_import_uses_source_sync_lock(scenario):
    with scenario.endpoint() as imports:
        preview = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        scenario.workers[0]()

    assert scenario.engine_options["lock_path"] == (
        scenario.ledger_path.parent / f"{scenario.source_key}.lock"
    )
    cli_path = LocalService.sync_source_lock_path(
        SimpleNamespace(home=scenario.home), scenario.install,
    )
    assert scenario.engine_options["source_lock_path"] == cli_path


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


def test_shared_import_keeps_portal_import_private_without_hardening_data_dir(
    scenario, monkeypatch,
):
    scenario.home.data_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(scenario.home.data_dir, 0o755)

    def reject_data_dir(path):
        if path == scenario.home.data_dir:
            raise PermissionDeniedError(message="shared Portal directory must be private")
        return private_directory(path)

    monkeypatch.setattr(
        "jiuwen_memory_entry.local.portal_imports.private_directory",
        reject_data_dir,
    )
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        response = scenario.request(imports, "apply", plan_id=preview["plan_id"])

    assert response["job"]["job_id"] == preview["plan_id"], "shared import apply should succeed"
    assert (scenario.home.data_dir / "local_sync.db").is_file(), "shared ledger should be created"
    assert scenario.ledger_path.is_file(), "portal import job db should be created"
    if os.name != "nt":
        assert stat.S_IMODE(scenario.ledger_path.parent.stat().st_mode) & 0o077 == 0, (
            "portal-import directory must remain private"
        )
        assert stat.S_IMODE(scenario.home.data_dir.stat().st_mode) & 0o077 != 0, (
            "data_dir permissions must not be rewritten"
        )


def test_shared_import_still_enforces_portal_import_privacy_and_authorization(
    scenario, monkeypatch,
):
    scenario.home.data_dir.mkdir(parents=True, exist_ok=True)
    portal_dir = scenario.ledger_path.parent

    def reject_portal_dir(path):
        if path == portal_dir:
            raise PermissionDeniedError(message="shared Portal directory must be private")
        return private_directory(path)

    monkeypatch.setattr(
        "jiuwen_memory_entry.local.portal_imports.private_directory",
        reject_portal_dir,
    )
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        with pytest.raises(PermissionDeniedError, match="private"):
            scenario.request(imports, "apply", plan_id=preview["plan_id"])
    assert not (scenario.home.data_dir / "local_sync.db").exists(), "ledger must not be created"
    assert not scenario.ledger_path.exists(), "portal job db must not be created"

    monkeypatch.setattr(
        "jiuwen_memory_entry.local.portal_imports.private_directory",
        private_directory,
    )
    allow_write = True
    with scenario.endpoint(
        authorize=lambda _security, operation: operation == "read" or allow_write,
        shared_scope=Scope(org="local", space="default"),
    ) as imports:
        preview = scenario.preview(imports, types=["fact"])
        allow_write = False
        with pytest.raises(PermissionDeniedError, match="Agent import access denied"):
            scenario.request(imports, "apply", plan_id=preview["plan_id"])
    assert not (scenario.home.data_dir / "local_sync.db").exists(), "ledger must not be created"
    assert not scenario.saved_grants, "grant must not be saved when write authorization fails"


def test_preview_reports_private_storage_failure_without_scanning_or_creating(
    private_scenario, monkeypatch,
):
    scenario = private_scenario

    def deny(path, optional=False):
        assert path == scenario.home.root
        raise PermissionDeniedError(message="Local import directory ACL is not private")

    monkeypatch.setattr("jiuwen_memory_entry.local.portal_imports.verify_private_directory", deny)
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        with pytest.raises(AgentImportStorageError):
            scenario.preview(imports, types=["fact"])

    assert not scenario.scans
    assert not scenario.home.data_dir.exists()
    status, body, _ = error_response(AgentImportStorageError())
    assert status == 403
    assert body["error"] == "AgentImportStorageError"


def test_apply_rechecks_storage_before_creating_a_job(private_scenario, monkeypatch):
    scenario = private_scenario
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])

        def deny(path):
            if path == scenario.home.data_dir:
                raise PermissionDeniedError(
                    message="Local import directory owner is not current user"
                )
            return path

        monkeypatch.setattr(
            "jiuwen_memory_entry.local.portal_imports.initialize_private_directory", deny,
        )
        with pytest.raises(AgentImportStorageError):
            scenario.request(imports, "apply", plan_id=preview["plan_id"])

    assert not scenario.workers
    assert not scenario.grants
    assert not scenario.ledger_path.exists()
    assert not (scenario.home.data_dir / "portal-import").exists()


def test_private_import_creates_files_then_completes(private_scenario):
    scenario = private_scenario
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        applied = scenario.request(imports, "apply", plan_id=preview["plan_id"])
        assert applied["job"]["state"] == "queued"
        scenario.workers.pop(0)()
        second = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=second["plan_id"])
        scenario.workers.pop(0)()
        latest = imports.latest_jobs([scenario.source_key])[scenario.source_key]

    assert latest["state"] == "complete"
    with sqlite3.connect(scenario.ledger_path) as db:
        assert db.execute(
            "SELECT state FROM portal_import_job ORDER BY started_at",
        ).fetchall() == [("complete",), ("complete",)]
    with sqlite3.connect(scenario.home.data_dir / "local_sync.db") as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE name='sync_output'").fetchone()


def test_private_database_queries_do_not_require_or_create_optional_tables(
    private_scenario, monkeypatch,
):
    scenario = private_scenario
    scenario.home.data_dir.mkdir()
    scenario.ledger_path.parent.mkdir()
    with sqlite3.connect(scenario.ledger_path):
        pass
    connect = sqlite3.connect
    statements = []

    def record_connect(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", record_connect)
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        assert imports.job_snapshot([scenario.source_key]) == ({}, [])
        options = scenario.request(imports, "options")
        assert options["job"] is None
        assert scenario.request(imports, "status")["job"] is None

    assert statements
    assert not any("CREATE TABLE" in sql or "INSERT INTO" in sql for sql in statements)
    with connect(scenario.ledger_path) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []


def test_private_requests_map_actual_job_database_errors(
    private_scenario, monkeypatch, tmp_path,
):
    scenario = private_scenario
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        open_error = _sqlite_cantopen_error(tmp_path / "missing.db")

        def cannot_open(*_args, **_kwargs):
            raise open_error

        with monkeypatch.context() as scoped:
            scoped.setattr(sqlite3, "connect", cannot_open)
            assert imports.job_snapshot([scenario.source_key]) == ({}, [])
            options = scenario.request(imports, "options")
            assert options["roots"] == [scenario.root]
            assert options["job"] is None
            with pytest.raises(AgentImportStorageError):
                scenario.request(imports, "status")

        query_error = _sqlite_readonly_error(scenario.ledger_path)
        original_open = imports.open_read_db_for_test

        def query_fails():
            return _intercept(
                original_open(), query_error,
                lambda sql: "FROM portal_import_job" in sql,
            )

        with monkeypatch.context() as scoped:
            scoped.setattr(imports, "_open_read_db", query_fails)
            assert imports.job_snapshot([scenario.source_key]) == ({}, [])
            options = scenario.request(imports, "options")
            assert options["roots"] == [scenario.root]
            assert options["job"] is None
            with pytest.raises(AgentImportStorageError):
                scenario.request(imports, "status")

        job = scenario.request(imports, "status")["job"]
        assert job["state"] == "queued"


def test_private_preview_maps_ledger_query_errors(
    private_scenario, monkeypatch, tmp_path,
):
    scenario = private_scenario
    error = _sqlite_cantopen_error(tmp_path / "missing-ledger.db")

    def fail_query(*_args, **_kwargs):
        raise error

    class FailingLedgerEngine:
        def __init__(self, _api, ledger, **_options):
            self.ledger = ledger

        def run_scan(self, *_args, **_kwargs):
            self.ledger.get_source(
                scenario.install.install_id, scenario.root, "fact|memory|fresh", "default",
            )

    monkeypatch.setattr(SyncLedger, "get_source", fail_query)
    monkeypatch.setattr(portal_imports, "SyncEngine", FailingLedgerEngine)
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        with pytest.raises(AgentImportStorageError) as caught:
            scenario.preview(imports, types=["fact"])
        assert caught.value.__cause__ is error
        assert not imports.has_pending_plans_for_test()


def test_private_preview_surfaces_storage_error_swallowed_by_grant_check(
    private_scenario, monkeypatch,
):
    scenario = private_scenario
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        initial = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=initial["plan_id"])
        error = _sqlite_readonly_error(scenario.ledger_path)
        original_open = imports.open_read_db_for_test
        fail = False

        class GrantCheckEngine:
            def __init__(self, _api, _ledger, **options):
                self.grant_check = options["grant_check"]

            def run_scan(self, *args, **_kwargs):
                nonlocal fail
                fail = True
                try:
                    self.grant_check(args[4])
                except AgentImportStorageError:
                    return SyncReport(failed=(("storage", "SyncAuthorizationChanged"),))
                raise AssertionError("the grant check must reject unreadable storage")

        def fail_grant_read():
            connection = original_open()
            if fail:
                return _intercept(
                    connection, error,
                    lambda sql: "FROM portal_import_grant" in sql,
                )
            return connection

        monkeypatch.setattr(imports, "_open_read_db", fail_grant_read)
        monkeypatch.setattr(portal_imports, "SyncEngine", GrantCheckEngine)
        with pytest.raises(AgentImportStorageError) as caught:
            scenario.preview(imports, types=["fact"])
        assert caught.value.__cause__ is error
        assert not imports.has_pending_plans_for_test()


def test_private_apply_rolls_back_job_when_grant_write_fails(
    private_scenario, monkeypatch,
):
    scenario = private_scenario
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        imports.prepare_storage_for_test()
        error = _sqlite_readonly_error(scenario.ledger_path)
        original_open = imports.open_db_for_test

        def fail_grant_write():
            return _intercept(
                original_open(), error,
                lambda sql: "INSERT INTO portal_import_grant" in sql,
            )

        with monkeypatch.context() as scoped:
            scoped.setattr(imports, "_open_db", fail_grant_write)
            with pytest.raises(AgentImportStorageError) as caught:
                scenario.request(imports, "apply", plan_id=preview["plan_id"])
            assert caught.value.__cause__ is error

        with sqlite3.connect(scenario.ledger_path) as db:
            assert db.execute("SELECT COUNT(*) FROM portal_import_job").fetchone()[0] == 0
            assert db.execute("SELECT COUNT(*) FROM portal_import_grant").fetchone()[0] == 0
        assert not scenario.workers

        applied = scenario.request(imports, "apply", plan_id=preview["plan_id"])
        assert applied["job"]["job_id"] == preview["plan_id"]
        assert len(scenario.workers) == 1
        with sqlite3.connect(scenario.ledger_path) as db:
            assert db.execute("SELECT COUNT(*) FROM portal_import_job").fetchone()[0] == 1
            assert db.execute("SELECT COUNT(*) FROM portal_import_grant").fetchone()[0] == 1


def test_private_apply_maps_commit_failure_and_rolls_back(private_scenario, monkeypatch):
    scenario = private_scenario
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        imports.prepare_storage_for_test()
        error = _sqlite_readonly_error(scenario.ledger_path)
        original_open = imports.open_db_for_test
        monkeypatch.setattr(
            imports,
            "_open_db",
            lambda: _CommitFailingConnection(
                original_open(), error,
                lambda sql: "INSERT INTO portal_import_job" in sql,
            ),
        )
        with pytest.raises(AgentImportStorageError) as caught:
            scenario.request(imports, "apply", plan_id=preview["plan_id"])
        assert caught.value.__cause__ is error
        with sqlite3.connect(scenario.ledger_path) as db:
            assert db.execute("SELECT COUNT(*) FROM portal_import_job").fetchone()[0] == 0
            assert db.execute("SELECT COUNT(*) FROM portal_import_grant").fetchone()[0] == 0
        assert not scenario.workers


def test_private_apply_rolls_back_job_when_authorization_conflicts(private_scenario):
    scenario = private_scenario
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        imports.prepare_storage_for_test()
        pending = imports.pending_grant_for_test(preview["plan_id"])
        conflict = change_grant(pending, roots=("different-root",))
        with sqlite3.connect(scenario.ledger_path) as db:
            db.execute(
                "INSERT INTO portal_import_grant VALUES (?, ?, ?)",
                (
                    scenario.source_key,
                    imports.target_for_test(),
                    json.dumps(conflict.as_dict()),
                ),
            )

        with pytest.raises(ConflictError, match="authorization changed"):
            scenario.request(imports, "apply", plan_id=preview["plan_id"])

        with sqlite3.connect(scenario.ledger_path) as db:
            assert db.execute("SELECT COUNT(*) FROM portal_import_job").fetchone()[0] == 0
            stored = db.execute("SELECT grant FROM portal_import_grant").fetchone()[0]
        assert SyncGrant.from_dict(json.loads(stored)) == conflict
        assert not scenario.workers


def test_private_apply_readback_failure_does_not_enqueue_again(
    private_scenario, monkeypatch,
):
    scenario = private_scenario
    activity = PortalImportActivity()
    with scenario.endpoint(
        activity=activity, shared_scope=Scope(org="local", space="default"),
    ) as imports:
        preview = scenario.preview(imports, types=["fact"])
        imports.prepare_storage_for_test()
        error = _sqlite_readonly_error(scenario.ledger_path)
        original_open = imports.open_read_db_for_test

        def fail_readback():
            connection = original_open()
            if activity.has_job(preview["plan_id"]):
                return _intercept(
                    connection, error,
                    lambda sql: sql.lstrip().startswith("SELECT * FROM portal_import_job"),
                )
            return connection

        with monkeypatch.context() as scoped:
            scoped.setattr(imports, "_open_read_db", fail_readback)
            with pytest.raises(AgentImportStorageError) as caught:
                scenario.request(imports, "apply", plan_id=preview["plan_id"])
            assert caught.value.__cause__ is error
        assert len(scenario.workers) == 1

        applied = scenario.request(imports, "apply", plan_id=preview["plan_id"])
        assert applied["job"]["job_id"] == preview["plan_id"]
        assert applied["job"]["state"] == "queued"
        assert len(scenario.workers) == 1


def test_private_request_keeps_busy_database_error_unchanged(
    private_scenario, monkeypatch,
):
    scenario = private_scenario
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        writer = sqlite3.connect(scenario.ledger_path, timeout=0)
        reader = sqlite3.connect(scenario.ledger_path, timeout=0)
        busy = None
        try:
            writer.execute("BEGIN EXCLUSIVE")
            try:
                reader.execute("SELECT * FROM portal_import_job").fetchone()
            except sqlite3.OperationalError as exc:
                busy = exc
            else:
                raise AssertionError("exclusive writer must block the reader")
        finally:
            reader.close()
            writer.rollback()
            writer.close()
        assert busy is not None
        original_open = imports.open_read_db_for_test
        monkeypatch.setattr(
            imports,
            "_open_read_db",
            lambda: _intercept(
                original_open(), busy,
                lambda sql: "FROM portal_import_job" in sql,
            ),
        )
        with pytest.raises(sqlite3.OperationalError) as caught:
            scenario.request(imports, "status")
        assert caught.value is busy


def test_independent_http_request_does_not_wrap_storage_errors(scenario, monkeypatch):
    with scenario.endpoint() as imports:
        preview = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        error = _sqlite_readonly_error(scenario.ledger_path)
        original_open = imports.open_read_db_for_test
        monkeypatch.setattr(
            imports,
            "_open_read_db",
            lambda: _intercept(
                original_open(), error,
                lambda sql: "FROM portal_import_job" in sql,
            ),
        )
        with pytest.raises(sqlite3.OperationalError) as caught:
            scenario.request(imports, "status")
        assert caught.value is error


def test_private_storage_failure_prevents_initial_recovery_and_database_access(
    private_scenario, monkeypatch,
):
    scenario = private_scenario
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
    assert scenario.ledger_path.is_file()
    connect = sqlite3.connect
    with connect(scenario.ledger_path) as db:
        before = db.execute("SELECT id, state FROM portal_import_job").fetchall()

    def deny(path, optional=False):
        if path == scenario.ledger_path:
            raise PermissionDeniedError(message="test import database is not private")
        return _private_test_path(path, optional=optional)

    def disconnected(*_args, **_kwargs):
        raise AssertionError("storage must be verified before SQLite is opened")

    monkeypatch.setattr(
        "jiuwen_memory_entry.local.portal_imports.verify_private_file", deny,
    )
    monkeypatch.setattr(sqlite3, "connect", disconnected)
    activity = PortalImportActivity()
    imports = PortalAgentImports(
        scenario.home, scenario.target, SimpleNamespace(receipt_epoch="test"),
        lambda *_: True, activity=activity,
        shared_scope=Scope(org="local", space="default"),
    )
    try:
        assert imports.job_snapshot([scenario.source_key]) == ({}, [])
        assert imports.request({
            "action": "options", "source_key": scenario.source_key,
        }, None, None)["job"] is None
        with pytest.raises(AgentImportStorageError):
            imports.request({
                "action": "status", "source_key": scenario.source_key,
            }, None, None)
    finally:
        monkeypatch.setattr(sqlite3, "connect", connect)
        monkeypatch.setattr(
            "jiuwen_memory_entry.local.portal_imports.verify_private_file",
            lambda path, optional=False: _private_test_path(path, optional=optional),
        )
    assert imports.job_snapshot([scenario.source_key]) == ({}, [])
    with pytest.raises(AgentImportStorageError):
        imports.request({"action": "status", "source_key": scenario.source_key}, None, None)
    imports.close()
    imports = PortalAgentImports(
        scenario.home, scenario.target, SimpleNamespace(receipt_epoch="test"),
        lambda *_: True, activity=activity,
        shared_scope=Scope(org="local", space="default"),
    )
    recovered = imports.job_snapshot([scenario.source_key])[0][scenario.source_key]
    assert recovered["state"] == "interrupted"
    with sqlite3.connect(scenario.ledger_path) as db:
        assert db.execute(
            "SELECT id, state FROM portal_import_job",
        ).fetchall() == [(before[0][0], "interrupted")]
    imports.close()


def test_private_import_rejects_parent_before_creating_child(private_scenario, monkeypatch):
    scenario = private_scenario
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        original = portal_imports.verify_private_directory

        def deny_data(path, *, optional=False):
            if path == scenario.home.data_dir:
                raise PermissionDeniedError(message="unsafe parent")
            return original(path, optional=optional)

        monkeypatch.setattr(
            "jiuwen_memory_entry.local.portal_imports.verify_private_directory", deny_data,
        )
        with pytest.raises(AgentImportStorageError):
            scenario.request(imports, "apply", plan_id=preview["plan_id"])
    assert not scenario.ledger_path.parent.exists()
    assert not scenario.workers


def test_private_import_created_ledger_is_initialized_before_recheck(private_scenario, monkeypatch):
    scenario = private_scenario
    shared_db = scenario.home.data_dir / "local_sync.db"
    original = portal_imports.verify_private_file
    deny = False

    def verify(path, *, optional=False):
        if deny and path == shared_db and path.is_file():
            raise PermissionDeniedError(message="simulated post-create failure")
        return original(path, optional=optional)

    monkeypatch.setattr("jiuwen_memory_entry.local.portal_imports.verify_private_file", verify)
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        deny = True
        with pytest.raises(AgentImportStorageError):
            scenario.request(imports, "apply", plan_id=preview["plan_id"])
        deny = False
        assert scenario.preview(imports, types=["fact"])["plan_id"]
    with sqlite3.connect(shared_db) as db:
        assert db.execute(
            "SELECT name FROM sqlite_master WHERE name='sync_ledger'"
        ).fetchone()
    assert not scenario.ledger_path.exists()
    assert not scenario.saved_grants
    assert not scenario.workers


def test_private_job_is_interrupted_when_start_fails(private_scenario, monkeypatch):
    scenario = private_scenario
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        job = scenario.request(imports, "apply", plan_id=preview["plan_id"])["job"]

        def fail_before_running(_job_id):
            current = scenario.request(imports, "status", job_id=job["job_id"])["job"]
            assert current["state"] == "queued"
            assert current["queue_position"] == 1
            raise PermissionDeniedError(message="simulated failure")

        monkeypatch.setattr(imports, "_mark_job_running", fail_before_running)
        scenario.workers.pop(0)()
        result = scenario.request(imports, "status", job_id=job["job_id"])["job"]
        assert result["state"] == "interrupted"
        assert result["queue_position"] is None


def test_private_worker_database_denied_recovers_only_after_restart(private_scenario, monkeypatch):
    scenario = private_scenario
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        job_id = scenario.request(imports, "apply", plan_id=preview["plan_id"])["job"]["job_id"]
        original = portal_imports.verify_private_file
        denied = True

        def verify(path, *, optional=False):
            if denied and path == scenario.ledger_path:
                raise PermissionDeniedError(message="job database unavailable")
            return original(path, optional=optional)

        monkeypatch.setattr(portal_imports, "verify_private_file", verify)
        scenario.workers.pop(0)()
        denied = False
        with pytest.raises(AgentImportStorageError):
            scenario.request(imports, "status", job_id=job_id)
        with sqlite3.connect(scenario.ledger_path) as db:
            assert db.execute(
                "SELECT state FROM portal_import_job WHERE id=?", (job_id,),
            ).fetchone() == ("queued",)

    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as reopened:
        job = scenario.request(reopened, "status", job_id=job_id)["job"]
        assert job["state"] == "interrupted"
        assert job["queue_position"] is None
    assert not scenario.workers


def test_private_readonly_job_database_does_not_look_queued(private_scenario, monkeypatch):
    scenario = private_scenario
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        job_id = scenario.request(imports, "apply", plan_id=preview["plan_id"])["job"]["job_id"]

        def readonly(*_args):
            raise sqlite3.OperationalError("attempt to write a readonly database")

        # Exercise SQLite's actual error code rather than manufacturing an exception.
        def fail_write(*_args):
            with sqlite3.connect(f"file:{scenario.ledger_path}?mode=ro", uri=True) as db:
                db.execute("UPDATE portal_import_job SET state='running'")

        monkeypatch.setattr(imports, "_mark_job_running", readonly)
        monkeypatch.setattr(imports, "_save_result", fail_write)
        scenario.workers.pop(0)()
        with pytest.raises(AgentImportStorageError):
            scenario.request(imports, "status", job_id=job_id)


def test_private_job_query_does_not_access_shared_ledger(private_scenario, monkeypatch):
    scenario = private_scenario
    shared_db = scenario.home.data_dir / "local_sync.db"
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        job = scenario.request(imports, "apply", plan_id=preview["plan_id"])["job"]
        original = portal_imports.verify_private_file

        def deny_ledger(path, *, optional=False):
            if path == shared_db:
                raise PermissionDeniedError(message="shared ledger unavailable")
            return original(path, optional=optional)

        monkeypatch.setattr(
            "jiuwen_memory_entry.local.portal_imports.verify_private_file", deny_ledger,
        )
        assert scenario.request(imports, "status", job_id=job["job_id"])["job"]["state"] == "queued"
        with pytest.raises(AgentImportStorageError):
            scenario.preview(imports, types=["fact"])


def test_private_terminal_result_and_recovery_tolerate_unavailable_ledger(
    private_scenario, monkeypatch,
):
    scenario = private_scenario
    shared_db = scenario.home.data_dir / "local_sync.db"
    original = portal_imports.verify_private_file
    denied = False

    def verify(path, *, optional=False):
        if denied and path == shared_db:
            raise PermissionDeniedError(message="shared ledger unavailable")
        return original(path, optional=optional)

    monkeypatch.setattr(portal_imports, "verify_private_file", verify)
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        first_id = scenario.request(imports, "apply", plan_id=preview["plan_id"])["job"]["job_id"]
        denied = True

        def fail_before_running(_job_id):
            raise PermissionDeniedError(message="simulated start failure")

        monkeypatch.setattr(imports, "_mark_job_running", fail_before_running)
        scenario.workers.pop(0)()
        first = scenario.request(imports, "status", job_id=first_id)["job"]
        assert first["state"] == "interrupted"
        assert first["unconfirmed_count"] is None

        denied = False
        second_preview = scenario.preview(imports, types=["fact"])
        second_id = scenario.request(
            imports, "apply", plan_id=second_preview["plan_id"],
        )["job"]["job_id"]
    with sqlite3.connect(scenario.ledger_path) as db, db:
        row = db.execute(
            "SELECT install_id, target, started_at, manifest, summary "
            "FROM portal_import_job WHERE id=?",
            (second_id,),
        ).fetchone()
        queued_summary = json.loads(row[4])
        queued_summary.pop("unconfirmed_count", None)
        encoded_summary = json.dumps(queued_summary)
        db.execute(
            "UPDATE portal_import_job SET state='queued', summary=? WHERE id=?",
            (encoded_summary, second_id),
        )
        third_id = "b" * 32
        db.execute(
            "INSERT INTO portal_import_job VALUES (?, ?, ?, ?, ?, ?, ?)",
            (third_id, row[0], row[1], row[2] + 1, "queued", row[3], encoded_summary),
        )
    denied = True
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as reopened:
        for job_id in (second_id, third_id):
            recovered = scenario.request(reopened, "status", job_id=job_id)["job"]
            assert recovered["state"] == "interrupted"
            assert recovered["unconfirmed_count"] is None


@pytest.mark.parametrize("shared", [False, True], ids=["personal", "shared"])
def test_private_options_reports_none_when_ledger_is_unavailable_and_recovers(
    private_scenario, monkeypatch, shared,
):
    scenario = private_scenario
    scope = Scope(org="local", space="default") if shared else None
    ledger_path = scenario.home.data_dir / "local_sync.db" if shared else scenario.ledger_path
    namespace = "portal" if shared else ""
    original = portal_imports.verify_private_file
    denied = False

    def verify(path, *, optional=False):
        if denied and path == ledger_path:
            raise PermissionDeniedError(message="ledger unavailable")
        return original(path, optional=optional)

    monkeypatch.setattr(portal_imports, "verify_private_file", verify)

    def record_unconfirmed(grant):
        with closing(SyncLedger(ledger_path, namespace=namespace)) as ledger:
            ledger.put_source(SourceRow(
                scenario.source_key, scenario.root, scenario.item_ids[0],
                grant.target_space, "d-1", op_id="op-1",
                grant_id=grant.grant_id, state="unconfirmed", last_seen=time.time(),
            ))
        return SyncReport(unconfirmed=1)

    scenario.apply_scan = record_unconfirmed
    with scenario.endpoint(shared_scope=scope) as imports:
        preview = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        scenario.workers.pop(0)()
        before = scenario.request(imports, "options")
        assert before["unconfirmed_count"] == 1
        assert before["job"]["unconfirmed"] == 1

        denied = True
        degraded = scenario.request(imports, "options")
        assert degraded["unconfirmed_count"] is None
        if shared:
            assert degraded["job"] is not None and degraded["job"]["unconfirmed"] == 1
        else:
            assert degraded["job"] is None
        with pytest.raises(AgentImportStorageError):
            scenario.request(
                imports, "preview", source_id=degraded["source_id"], reimport_unconfirmed=True,
            )

        denied = False
        restored = scenario.request(imports, "options")
        assert restored["unconfirmed_count"] == 1
        assert restored["job"]["unconfirmed"] == 1


def test_independent_http_import_keeps_original_storage_handling(scenario, monkeypatch):
    monkeypatch.setattr("jiuwen_memory_entry.local.portal_imports._WINDOWS_STORAGE", True)

    def unexpected(*_args, **_kwargs):
        raise AssertionError("independent HTTP Portal must keep its original storage path")

    monkeypatch.setattr(
        "jiuwen_memory_entry.local.portal_imports.verify_private_directory", unexpected,
    )
    with scenario.endpoint() as imports:
        preview = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=preview["plan_id"])

    assert scenario.workers


def test_private_import_does_not_scan_unrelated_lock(private_scenario):
    scenario = private_scenario
    scenario.home.data_dir.mkdir(mode=0o700)
    source_dir = private_directory(scenario.home.data_dir / "source-sync")
    (source_dir / "other-source.lock").symlink_to("missing-target")
    with scenario.endpoint(shared_scope=Scope(org="local", space="default")) as imports:
        preview = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        scenario.workers.pop(0)()
        latest = imports.latest_jobs([scenario.source_key])[scenario.source_key]

    assert latest["state"] == "complete"


def test_only_local_import_target_requests_private_windows_storage(scenario):
    target = _LocalAgentImportTarget(Scope(org="local", space="default"))
    assert target.requires_private_import_storage
    assert not scenario.target.requires_private_import_storage


def test_import_checks_target_authorization_independently_of_source_token(scenario):
    active = True
    with scenario.endpoint(authorize=lambda *_: active) as imports:
        scenario.preview(imports, types=["fact"])
        grant_check = scenario.engine_options["grant_check"]
        scenario.revoke_token(scenario.install.install_id)
        assert grant_check(object())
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


def _prepare_shared_home(home):
    home.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(home.data_dir, 0o700)


def test_shared_import_reuses_operator_without_an_install(tmp_path, monkeypatch):
    scenario = ImportScenario(tmp_path, monkeypatch, private_home=True)
    home = scenario.home
    _prepare_shared_home(home)
    token_db = home.data_dir / "tokens.db"
    operator_actor = Scope(org="local", user="portal-operator")
    checks, configurations, memberships, writes = [], [], [], []

    def open_operator(operator_id, request_id):
        token = issue_token()
        with closing(LocalTokenStore(str(token_db))) as store:
            store.register(operator_id, token_digest(token), operator_actor, Role.USER)
            auth = store.resolve(token)
        assert auth is not None
        return new_request_context(
            auth, surface=Surface.HTTP, request_id=request_id,
            attributes={"request_marker": request_id},
        )

    def check_write(scope, *, security):
        checks.append((scope, security))

    def read_configuration(*, security):
        configurations.append(security)
        return {"fields": []}

    original_scan = scenario.scan

    def capture_scan(security, *args, **kwargs):
        if not kwargs["dry_run"]:
            writes.append(security)
        return original_scan(security, *args, **kwargs)

    scenario.scan = capture_scan
    service = LocalService(home, space_maintenance=SimpleNamespace(
        ensure_contributor=lambda *args: memberships.append(args),
    ))
    service.settings["local"] = {"default_space": "my-space"}
    monkeypatch.setattr(service, "_server", SimpleNamespace(
        configuration=SimpleNamespace(read=read_configuration),
        api=SimpleNamespace(
            check_write=check_write,
            supports_project_shared_memory=lambda: True,
            receipt_epoch="test",
        ),
    ))
    monkeypatch.setattr(_LocalAgentImportTarget, "source_roots", staticmethod(
        lambda _home, key, **_kwargs: scenario.sources.get(key),
    ))
    first = open_operator("portal-operator", "first")
    manager, write_security, scope = service.agent_import_binding(first)
    assert scope == Scope(org="local", space="my-space")
    base = {"source_key": scenario.source_key}
    options = manager.request(
        {**base, "action": "options"}, write_security, scope, management_security=first,
    )
    assert configurations[-1] is first

    preview = manager.request(
        {**base, "action": "preview", "source_id": options["source_id"], "types": ["fact"]},
        write_security, scope,
    )
    assert not memberships and not checks
    manager.request(
        {**base, "action": "apply", "plan_id": preview["plan_id"]},
        write_security, scope,
    )
    second = open_operator("portal-operator:another-portal", "second")
    assert service.agent_import_binding(second) == (manager, second, scope)
    assert service.agent_import_binding(open_operator("harness-install", "agent")) is None
    scenario.workers.pop(0)()
    job = manager.request({**base, "action": "status"}, second, scope)["job"]
    assert job["state"] == "complete"
    assert memberships == [("local", "my-space", operator_actor)]
    assert checks == [(scope, first)]
    assert configurations and all(entry is first for entry in configurations)
    assert writes == [first]
    assert not (home.run_dir / "portal-import").exists()
    manager.close()


def test_local_import_uses_saved_operator_homes_for_stable_sources(tmp_path, monkeypatch):
    probe_programs(tmp_path, monkeypatch)
    home = MemoryHome(tmp_path / "service")
    home.data_dir.mkdir(parents=True)
    token_db = home.data_dir / "tokens.db"
    saved = {name: str(tmp_path / name) for name in HOST_HOME_VARIABLES}
    codex = Path(saved["JIUWEN_CODEX_HOME"])
    codex.mkdir()
    (codex / "config.toml").write_text('model = "keep"\n', encoding="utf-8")
    dsh = Path(saved["JIUWEN_DSH_HOME"])
    operator = home.run_dir / "portal-operator"
    operator.mkdir(parents=True)
    (operator / "host-homes.json").write_text(json.dumps(saved), encoding="utf-8")

    owner = Scope(org="local", user="owner")
    target = _write_registered_install(home, "codex-source", owner, token_db)
    _write_record(home, replace(target, instance=InstanceRef("codex", str(codex))))
    for order, profile in enumerate(("web", "desktop"), start=1):
        (dsh / "profiles" / profile).mkdir(parents=True)
        actor = Scope(org="local", user=profile)
        source = _write_registered_install(home, profile, actor, token_db)
        _write_record(home, replace(
            source, host="dsh", instance=InstanceRef("dsh", str(dsh), profile=profile),
            mcp_check="verified", created_at=order,
        ))

    codex_key = import_target(InstanceRef("codex", str(codex)))
    dsh_key = import_target(InstanceRef("dsh", str(dsh), profile="web"))

    def probe(memory, source_key, **_kwargs):
        # Run the real worker in process with the resident's stale environment.
        stale = {name: str(tmp_path / "stale" / name) for name in HOST_HOME_VARIABLES}
        with patch.dict(os.environ, stale):
            result = run_action(memory, "sources", source_key)
            return ImportSource(**result) if result else None

    monkeypatch.setattr(_LocalAgentImportTarget, "source_roots", staticmethod(probe))
    local = _LocalAgentImportTarget(Scope(org="local", space=target.project))
    imports = PortalAgentImports(home, local, None, lambda _, op: op == "read")

    def options(key):
        return imports.request({"action": "options", "source_key": key}, None, None)

    with closing(imports):
        facts = options(codex_key)
        assert facts["roots"] == [str(codex)] and "fact" in facts["types"]
        shared = options(dsh_key)
        assert shared["roots"] == [os.path.normcase(str(dsh))]
        assert shared["types"] == ["session_turn"]

        with closing(LocalTokenStore(str(token_db))) as store:
            store.revoke("web")
        assert options(dsh_key) == shared


def test_import_rejects_wrong_scope_and_unauthorized_operation(scenario):
    with scenario.endpoint(authorize=lambda _security, operation: operation == "read") as imports:
        payload = {"action": "options", "source_key": scenario.source_key}
        with pytest.raises(PermissionDeniedError, match="different memory scope"):
            imports.request(payload, None, Scope(org="local", user="other"))
        assert scenario.request(imports, "options")["source_id"]
        with pytest.raises(PermissionDeniedError, match="access denied"):
            scenario.preview(imports, types=["fact"])
    assert not scenario.scans and not scenario.saved_grants


def test_dsh_sources_use_one_key_per_root_regardless_of_connections(scenario):
    root = scenario.root
    web = replace(
        scenario.install, host="dsh", instance=InstanceRef("dsh", root, profile="web"),
        mcp_check="verified", created_at=2,
    )
    desktop = replace(
        web, install_id="desktop", instance=InstanceRef("dsh", root, profile="desktop"),
        created_at=1,
    )
    first = ProbeResult(
        "dsh", {"config_root": root, "profile": "desktop"},
        (), (root,), ("session_turn",), "found",
    )
    second = replace(first, instance={"config_root": root, "profile": "web"})
    live = ScanReport([first, replace(second, memory_roots=(), importable=())], [], [])
    key = import_target(InstanceRef("dsh", root, profile="desktop"))
    for installs in ([], [web], [desktop, web], [replace(web, state=STATE_DISCONNECTED)]):
        cards = client_cards(scan_snapshot(live), installs)
        assert [c["import_target"] for c in cards if c["host"] == "dsh"] == [key, key]
        assert all(c["history_importable"] for c in cards if c["host"] == "dsh")
    source = ImportSource(key, "dsh", (os.path.normcase(root),), ("session_turn",))
    assert import_sources(key, live) == source
    assert import_sources(key, ScanReport([second], [], [])) == source
    assert import_sources(key, ScanReport([], [], [])) is None


def test_suspected_history_does_not_expose_or_resolve_import(scenario):
    result = ProbeResult(
        "hermes",
        {"config_root": scenario.root, "profile": "default"},
        (scenario.root,),
        (scenario.root,),
        ("fact",),
        "suspected",
        blocker="client_not_installed",
    )
    report = ScanReport([result], [], [])
    key = import_target(InstanceRef("hermes", scenario.root, profile="default"))

    card = next(
        card for card in client_cards(scan_snapshot(report), [])
        if card["host"] == "hermes"
    )

    assert not card["history_importable"]
    assert import_sources(key, report) is None


def test_duplicate_import_sources_hide_entry_and_are_rejected(scenario):
    first = ProbeResult(
        "hermes",
        {"config_root": scenario.root, "profile": "default"},
        (scenario.root,),
        (scenario.root,),
        ("fact",),
        "found",
    )
    report = ScanReport([first, replace(first)], [], [])
    key = import_target(InstanceRef("hermes", scenario.root, profile="default"))

    card = next(
        card for card in client_cards(scan_snapshot(report), [])
        if card["host"] == "hermes"
    )

    assert not card["history_importable"]
    assert import_sources(key, report) is None


def test_legacy_snapshot_without_state_keeps_unique_import_entry(scenario):
    instance = {"config_root": scenario.root, "profile": "default"}
    entry = {"host": "hermes", "instance": instance, "importable": True}
    legacy = {"at": 1, "instances": [entry]}

    cards = client_cards(legacy, [])
    card = next(item for item in cards if item["host"] == "hermes")

    assert card["history_importable"]
    duplicate = {"at": 2, "instances": [entry, {**entry, "state": "found"}]}
    duplicate_cards = client_cards(duplicate, [])
    assert len([item for item in duplicate_cards if item["host"] == "hermes"]) == 1
    assert not next(
        item for item in duplicate_cards if item["host"] == "hermes"
    )["history_importable"]
    for state in ("suspected", None, "unknown"):
        explicit = {"at": 3, "instances": [{**entry, "state": state}]}
        card = next(item for item in client_cards(explicit, []) if item["host"] == "hermes")
        assert not card["history_importable"]


def test_dsh_not_ready_profile_shares_a_unique_found_history_source(scenario):
    root = scenario.root
    found = ProbeResult(
        "dsh",
        {"config_root": root, "profile": "desktop"},
        (root,),
        (root,),
        ("session_turn",),
        "found",
    )
    suspect = replace(
        found,
        instance={"config_root": root, "profile": "web"},
        state="suspected",
        blocker="client_not_installed",
    )
    report = ScanReport([found, suspect], [], [])
    key = import_target(InstanceRef("dsh", root, profile="web"))

    cards = [card for card in client_cards(scan_snapshot(report), []) if card["host"] == "dsh"]

    assert len(cards) == 2
    assert all(card["history_importable"] for card in cards)
    assert import_sources(key, report) == ImportSource(
        key, "dsh", (os.path.normcase(root),), ("session_turn",),
    )


def test_dsh_import_normalizes_probe_roots_before_key_comparison(tmp_path):
    from jiuwen_memory_entry.local.hosts.dsh import canonical_config_root

    root = tmp_path / "dsh"
    root.mkdir()
    root_key = canonical_config_root(str(root))
    alias = str(root / "missing" / "..")
    key = import_target(InstanceRef("dsh", root_key, profile="desktop"))
    result = ProbeResult(
        "dsh",
        {"config_root": alias, "profile": "desktop"},
        (),
        (alias,),
        ("session_turn",),
        "found",
    )

    assert import_target(InstanceRef("dsh", alias, profile="desktop")) == key
    assert import_sources(key, ScanReport([result], [], [])) == ImportSource(
        key,
        "dsh",
        (root_key,),
        ("session_turn",),
    )


def test_project_workbuddy_install_uses_the_discovered_source_key(scenario):
    project_install = replace(
        scenario.install,
        install_id="workbuddy-project",
        host="workbuddy",
        instance=InstanceRef(
            "workbuddy",
            scenario.root,
            edition="community",
            scope="project",
            project_root="/workspace/example",
        ),
    )
    report = ScanReport(
        [
            ProbeResult(
                "workbuddy",
                {
                    "config_root": scenario.root,
                    "edition": "community",
                    "scope": "user",
                    "project_root": "",
                },
                (),
                (scenario.root,),
                ("fact",),
                "found",
            ),
        ],
        [],
        [],
    )
    discovered = InstanceRef(
        "workbuddy",
        scenario.root,
        edition="community",
        scope="user",
    )
    key = import_target(discovered)

    cards = client_cards(scan_snapshot(report), [project_install])
    installed = next(
        card for card in cards
        if card["host"] == "workbuddy" and card["target"] == "workbuddy-project"
    )

    assert installed["import_target"] == key
    assert installed["history_importable"]
    assert import_sources(key, report) == ImportSource(
        key, "workbuddy", (scenario.root,), ("fact",),
    )


def test_source_without_importable_history_hides_import_entry():
    report = ScanReport(
        [
            ProbeResult(
                "workbuddy",
                {
                    "config_root": "/workspace/.workbuddy",
                    "edition": "community",
                    "scope": "user",
                    "project_root": "",
                },
                ("/workspace/WorkBuddy.exe",),
                (),
                (),
                "found",
            ),
        ],
        [],
        [],
    )

    card = next(
        card for card in client_cards(scan_snapshot(report), [])
        if card["host"] == "workbuddy" and card["found"]
    )

    assert card["import_target"] == import_target(
        InstanceRef("workbuddy", "/workspace/.workbuddy", edition="community"),
    )
    assert not card["history_importable"]


@pytest.fixture(name="dsh_sources")
def _dsh_sources(scenario, monkeypatch):
    sources = ImportSource(scenario.source_key, "dsh", (scenario.root,), ("session_turn",))
    monkeypatch.setattr(HttpAgentTarget, "source_roots", lambda *_, **_kwargs: sources)
    return sources


@pytest.mark.parametrize("case", ["same_plan", "same_plan_probe_failure", "other_target"])
def test_slow_dsh_probe_allows_other_targets_and_serializes_commit(
    scenario, dsh_sources, monkeypatch, case,
):
    same_plan = case != "other_target"
    activity = PortalImportActivity()
    grants = {}
    saved = []

    def load_grant(manager, install_id):
        return grants.get((manager, install_id))

    def save_grant(manager, install_id, grant, *, expected):
        key = (manager, install_id)
        assert grants.get(key) == expected
        saved.append(grant)
        grants[key] = grant

    scenario.load_grant_hook = load_grant
    scenario.save_grant_hook = save_grant
    entered = Event()
    release = Event()
    target = replace(scenario.target, write_scope=Scope(org="local", user="other"))

    def pause_first_probe(*_, **_kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
            if case == "same_plan_probe_failure":
                raise SourceProbeError("source probe failed: TimeoutExpired")
        return dsh_sources

    with (
        scenario.endpoint(activity=activity) as imports,
        scenario.endpoint(activity=activity, target=target) as other,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        plan_id = scenario.preview(imports, types=["session_turn"])["plan_id"]
        monkeypatch.setattr(HttpAgentTarget, "source_roots", pause_first_probe)
        apply_plan = partial(scenario.request, imports, "apply", plan_id=plan_id)
        first = pool.submit(apply_plan)
        try:
            assert entered.wait(5)
            if same_plan:
                second = pool.submit(apply_plan).result(timeout=5)
            else:
                pending = pool.submit(scenario.preview, other, types=["session_turn"])
                other_id = pending.result(timeout=5)["plan_id"]
                scenario.request(other, "apply", plan_id=other_id)
        finally:
            release.set()
        if same_plan:
            assert first.result(timeout=5) == second
        else:
            first_job = first.result(timeout=5)["job"]
            other_job = scenario.request(other, "status")["job"]
            assert (first_job["state"], other_job["state"]) == ("queued", "queued")
        assert len(saved) == (1 if same_plan else 2)


@pytest.mark.parametrize("change", ["source_gone", "expire", "close"])
def test_dsh_apply_rechecks_state_after_probe(scenario, dsh_sources, monkeypatch, change):
    with scenario.endpoint() as imports:
        plan_id = scenario.preview(imports, types=["session_turn"])["plan_id"]

        def change_during_probe(*_, **_kwargs):
            if change == "source_gone":
                return None
            if change == "expire":
                monkeypatch.setattr("jiuwen_memory_entry.local.portal_imports._PLAN_TTL", -1)
            else:
                imports.close()
            return dsh_sources

        monkeypatch.setattr(HttpAgentTarget, "source_roots", change_during_probe)
        with pytest.raises(ConflictError):
            scenario.request(imports, "apply", plan_id=plan_id)
        assert not scenario.saved_grants and not scenario.workers
        assert not scenario.ledger_path.exists()


@pytest.mark.parametrize(("fields", "message"), [
    ({"action": "unknown"}, "unknown Agent import action"),
    ({"action": "options", "roots": ["override"]}, "unexpected Agent import fields"),
    ({"action": "options", "target": {"org": "other", "space": "other"}}, "unexpected"),
    ({"action": "options", "scope": {"org": "other"}}, "unexpected"),
    ({"action": "options", "security": "caller"}, "unexpected"),
    ({"action": "options", "write_security": "caller"}, "unexpected"),
])
def test_import_rejects_invalid_request_before_scanning(scenario, fields, message):
    with scenario.endpoint() as imports, pytest.raises(ValidationError, match=message):
        imports.request({"source_key": scenario.source_key, **fields}, None, None)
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


def test_apply_keeps_concurrent_install_change_when_grant_save_conflicts(scenario):
    path = scenario.home.installs_dir / scenario.install.install_id / "install.json"
    changed = replace(scenario.install, project="changed-by-another-operation")
    changed_payload = json.dumps(asdict(changed))

    def save_grant(_imports, _install_id, _grant, *, expected):
        path.write_text(changed_payload, encoding="utf-8")
        raise ConflictError(message="Agent import authorization changed")

    scenario.save_grant_hook = save_grant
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
    install_id = scenario.source_key
    scenario.item_ids = tuple(f"fact|memory|{marker}" for marker in "abcde")
    scenario.preview_counts = dict(blocked=2, skipped=2, previously_without_output=2)
    # Let the private-directory helper assign the ledger directory's Windows owner.
    scenario.ledger_path.parent.parent.mkdir(parents=True, exist_ok=True)
    private_directory(scenario.ledger_path.parent)
    with scenario.endpoint() as imports:
        preview = scenario.preview(imports, types=["fact"])
        grant, _ = scenario.scans[-1]
        keys = {marker: scenario.key(grant, f"fact|memory|{marker}") for marker in "abcde"}
        plan_id = preview["plan_id"]
        scenario.request(imports, "apply", plan_id=plan_id)
        with sqlite3.connect(scenario.ledger_path) as db:
            db.execute(
                "UPDATE portal_import_job SET state='running', started_at=? WHERE id=?",
                (time.time(), plan_id),
            )
        with closing(SyncLedger(scenario.ledger_path)) as ledger:
            # The older results have the same digest but belong to an earlier import.
            ledger.upsert(install_id, keys["c"], ["old-unit"], "c", 1.0)
            # A legacy writer could commit the output list and stop before finalizing b.
            ledger.upsert(install_id, keys["b"], ["partial-unit"], "b", time.time())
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
        job = scenario.request(resumed, "status", job_id=plan_id)["job"]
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
        assert scenario.request(resumed, "status", job_id=plan_id)["job"] == job


def test_service_shutdown_keeps_only_confirmed_retryable_failures(scenario):
    install_id = scenario.source_key
    scenario.item_ids = (
        "fact|memory|done",
        "fact|memory|failed",
        "fact|memory|writing",
        "fact|memory|unstarted",
    )

    with scenario.endpoint() as imports:
        preview = scenario.preview(imports, types=["fact"])
        assert preview["truncated"] == 0
        grant, _ = scenario.scans[-1]
        keys = {
            name: scenario.key(grant, f"fact|memory|{name}")
            for name in ("done", "failed", "writing", "unstarted")
        }

        def stop_after_progress(current_grant):
            now = time.time()
            with closing(SyncLedger(scenario.ledger_path)) as ledger:
                ledger.upsert(install_id, keys["done"], ["done-unit"], "done", now)
                for name, state in (("failed", "retryable"), ("writing", "writing")):
                    ledger.put_source(SourceRow(
                        install_id, scenario.root, f"fact|memory|{name}",
                        current_grant.target_space, name, op_id=name,
                        grant_id=current_grant.grant_id,
                        grant_version=current_grant.version,
                        state=state, last_seen=now,
                    ))
            imports.prepare_close()
            assert scenario.engine_options["grant_check"](current_grant) is False
            return SyncReport(
                added=1,
                failed=[("", "SyncAuthorizationChanged")],
                truncated=["source exceeds read limit", "sync authorization changed"],
                truncated_sources={"source exceeds read limit"},
            )

        scenario.apply_scan = stop_after_progress
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        scenario.workers.pop(0)()
        job = scenario.request(imports, "status", job_id=preview["plan_id"])["job"]

        assert job["state"] == "interrupted"
        assert (job["added"], job["failed"], job["unconfirmed"], job["unprocessed"]) == (
            1, 1, 1, 1,
        )
        assert (job["processed"], job["truncated"], job["retryable"]) == (3, 1, 1)

    scenario.apply_scan = None
    with scenario.endpoint() as resumed:
        retry = scenario.preview(resumed, retry_job_id=preview["plan_id"])
        assert retry["added"] == 1
        assert scenario.scans[-1][1] == {keys["failed"]: "failed"}


def test_service_shutdown_does_not_count_report_only_failure(scenario):
    scenario.item_ids = ("fact|memory|unstarted",)

    with scenario.endpoint() as imports:
        preview = scenario.preview(imports, types=["fact"])
        assert preview["truncated"] == 0
        grant, _ = scenario.scans[-1]
        key = scenario.key(grant, "fact|memory|unstarted")

        def stop_with_unrecorded_failure(_current_grant):
            imports.prepare_close()
            assert scenario.engine_options["grant_check"](grant) is False
            return SyncReport(
                failed=[(key, "TimeoutError"), ("", "SyncAuthorizationChanged")],
                truncated=["source exceeds read limit", "sync authorization changed"],
                truncated_sources={"source exceeds read limit"},
            )

        scenario.apply_scan = stop_with_unrecorded_failure
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        scenario.workers.pop(0)()
        job = scenario.request(imports, "status", job_id=preview["plan_id"])["job"]

        assert job["state"] == "interrupted"
        assert (job["failed"], job["retryable"], job["processed"]) == (0, 0, 0)
        assert (job["unprocessed"], job["truncated"]) == (1, 1)


@pytest.mark.parametrize("report_blocked", [0, 1])
def test_service_shutdown_preserves_preview_blocked_without_double_counting(
    scenario, report_blocked,
):
    scenario.item_ids = ("fact|memory|unstarted",)
    scenario.preview_counts = {"blocked": 1}

    with scenario.endpoint() as imports:
        preview = scenario.preview(imports, types=["fact"])
        assert preview["unconfirmed"] == 1
        grant, _ = scenario.scans[-1]

        def stop_with_unconfirmed(_current_grant):
            imports.prepare_close()
            assert scenario.engine_options["grant_check"](grant) is False
            return SyncReport(blocked=report_blocked)

        scenario.apply_scan = stop_with_unconfirmed
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        scenario.workers.pop(0)()
        job = scenario.request(imports, "status", job_id=preview["plan_id"])["job"]

        assert job["state"] == "interrupted"
        assert job["unconfirmed"] == 1


@pytest.mark.parametrize(
    ("preview_sources", "execution_sources", "expected"),
    [
        ((), (), 0),
        (("source-a",), (), 1),
        (("source-a",), ("source-a",), 1),
        (("source-a",), ("source-b",), 2),
        (("source-a", "source-b"), ("source-b", "source-c"), 3),
    ],
    ids=[
        "neither",
        "preview-only",
        "same-source",
        "different-source",
        "overlap",
    ],
)
def test_service_shutdown_preserves_preview_truncation_without_double_counting(
    scenario, preview_sources, execution_sources, expected,
):
    scenario.item_ids = ("fact|memory|unstarted",)
    scenario.preview_counts = {
        "truncated": list(preview_sources),
        "truncated_sources": set(preview_sources),
    }

    with scenario.endpoint() as imports:
        preview = scenario.preview(imports, types=["fact"])
        assert preview["truncated"] == len(set(preview_sources))
        grant, _ = scenario.scans[-1]

        def stop_with_truncation(_current_grant):
            imports.prepare_close()
            assert scenario.engine_options["grant_check"](grant) is False
            return SyncReport(
                truncated=[*execution_sources, "sync authorization changed"],
                truncated_sources=set(execution_sources),
            )

        scenario.apply_scan = stop_with_truncation
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        scenario.workers.pop(0)()
        job = scenario.request(imports, "status", job_id=preview["plan_id"])["job"]

        assert job["state"] == "interrupted"
        assert job["truncated"] == expected
        assert "_truncated_sources" not in job


def test_retry_preview_is_limited_to_safe_failures_from_that_batch(scenario):
    scenario.item_ids = ("session_turn|session|failed", "session_turn|session|unknown")
    with scenario.endpoint() as imports:
        first = scenario.preview(imports, types=["session_turn"])
        scenario.request(imports, "apply", plan_id=first["plan_id"])
        grant = scenario.saved_grants[-1]
        scenario.apply_report = SyncReport(unconfirmed=1)
        scenario.workers.pop(0)()
        with closing(SyncLedger(scenario.ledger_path)) as ledger:
            outcomes = (
                ("failed", "retryable"), ("unknown", "unconfirmed"), ("unrelated", "retryable"),
            )
            for name, state in outcomes:
                ledger.put_source(SourceRow(
                    scenario.source_key, scenario.root, f"session_turn|session|{name}",
                    grant.target_space, name, op_id=name, grant_id=grant.grant_id,
                    grant_version=grant.version, state=state, last_seen=time.time(),
                ))
        stale = scenario.preview(imports, types=["session_turn"])
        scenario.request(imports, "apply", plan_id=stale["plan_id"])
        scenario.apply_error = PlanChanged("test source changed")
        scenario.workers.pop(0)()

        assert scenario.request(imports, "status")["job"]["job_id"] == stale["plan_id"]
        assert scenario.request(imports, "options")["job"]["job_id"] == first["plan_id"]
        scenario.preview(imports, types=["fact"])
        assert scenario.scans[-1][0].version == grant.version + 1
        assert scenario.load_grant(scenario.source_key) == grant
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


def test_space_unavailable_keeps_import_plan_for_retry(scenario):
    available = False

    def prepare_write(_scope, _security):
        if not available:
            raise SpaceUnavailableError("space is not initialized")

    with scenario.endpoint(prepare_write=prepare_write) as imports:
        preview = scenario.preview(imports, types=["fact"])
        with pytest.raises(SpaceUnavailableError) as caught:
            scenario.request(imports, "apply", plan_id=preview["plan_id"])
        status, body, _ = error_response(caught.value, caught.value)
        assert (status, body["error"]) == (400, "SpaceUnavailableError")
        assert not scenario.workers and not scenario.saved_grants
        assert imports.has_pending_plans_for_test()
        available = True
        result = scenario.request(imports, "apply", plan_id=preview["plan_id"])
        assert result["job"]["job_id"] == preview["plan_id"]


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


@pytest.fixture(name="uncertain_import")
def _uncertain_import(scenario, monkeypatch, request):
    """Exercise the actual engine, FIFO callbacks and SQLite with controlled source and API."""
    monkeypatch.setattr(portal_imports, "SyncEngine", SyncEngine)
    items = {"one": "original", "two": "second"}
    writes = []
    receipts = {}
    outcomes = {}
    activity = PortalImportActivity()

    def scan(*_, **__):
        return ScanResult(items=[
            ImportItem(item_id=ItemId("session_turn", "chat", name), text=text)
            for name, text in items.items()
        ])

    def add(text, scope, *, operation_id, **_):
        writes.append((text, operation_id))
        result = outcomes.get(text)
        if isinstance(result, Exception):
            raise result
        if result == "empty":
            return []
        return [SimpleNamespace(
            id=operation_id, content=text, system_metadata={"sync_created_by": operation_id},
        )]

    monkeypatch.setitem(portal_imports.READERS, "codex", lambda: SimpleNamespace(scan=scan))
    api = SimpleNamespace(
        receipt_epoch="epoch", add=add, supports_operation_receipt=lambda: True,
        operation_receipt=lambda op, *_, **__: receipts.get(op),
        receipt_evicted=lambda *_args, **_kwargs: False,
        get=lambda *_args, **_kwargs: SimpleNamespace(lifecycle="active"),
    )
    shared = getattr(request, "param", True)
    scope = Scope(org="local", space="default") if shared else None
    try:
        with scenario.endpoint(
            api=api, shared_scope=scope, activity=activity,
        ) as imports:
            def preview(**fields):
                return scenario.preview(imports, **(fields or {"types": ["session_turn"]}))

            def execute(plan):
                imports.request(
                    {"action": "apply", "source_key": scenario.source_key,
                     "plan_id": plan["plan_id"]},
                    SimpleNamespace(auth=SimpleNamespace(actor=scenario.target.owner)), None,
                )
                scenario.workers.pop(0)()
                return scenario.request(imports, "status", job_id=plan["plan_id"])["job"]

            yield SimpleNamespace(
                items=items, writes=writes, outcomes=outcomes, receipts=receipts,
                preview=preview, execute=execute,
                options=lambda: scenario.request(imports, "options"),
                path=scenario.home.data_dir / "local_sync.db" if shared else scenario.ledger_path,
                api=api, endpoint=imports, activity=activity,
            )
    finally:
        activity.close()


@pytest.mark.parametrize("stage", ["queued", "after_first"])
def test_interrupted_reimport_keeps_untouched_unknowns_available(scenario, uncertain_import, stage):
    case = uncertain_import
    case.outcomes.update(original=RuntimeError(), second=RuntimeError())
    assert case.execute(case.preview())["unconfirmed"] == 2
    case.outcomes.clear()
    plan = case.preview(reimport_unconfirmed=True)
    if stage == "queued":
        scenario.request(case.endpoint, "apply", plan_id=plan["plan_id"])
        case.endpoint.close()
        job = scenario.request(case.endpoint, "status", job_id=plan["plan_id"])["job"]
        remaining = 2
    else:
        add = case.api.add

        def stop_after_add(*args, **kwargs):
            result = add(*args, **kwargs)
            case.endpoint.prepare_close()
            return result

        case.api.add = stop_after_add
        job = case.execute(plan)
        remaining = 1
    assert job["state"] == "interrupted"
    assert (job["added"], job["unprocessed"], job["unconfirmed"]) == (2 - remaining, remaining, 0)
    assert job["unconfirmed_count"] == remaining


def test_ordinary_import_clears_unknown_count_on_receipt_recovery(uncertain_import):
    case = uncertain_import
    case.outcomes["original"] = RuntimeError()
    case.execute(case.preview())
    assert case.options()["unconfirmed_count"] == 1
    case.items["new"] = "new"
    plan = case.preview()
    assert (plan["added"], plan["unconfirmed"], plan["replayed_unconfirmed"]) == (
        2, 0, 1,
    )
    assert "reimport_unconfirmed" not in plan
    case.receipts[case.writes[0][1]] = SimpleNamespace(
        outputs=[{"unit_id": "saved", "created": True}],
    )
    job = case.execute(plan)
    assert [text for text, _ in case.writes] == ["original", "second", "new"]
    assert (job["state"], job["added"], job["unconfirmed"]) == ("complete", 1, 0)
    assert job["unconfirmed_count"] == 0


def test_ordinary_import_replays_unconfirmed_with_new_items_in_one_plan(uncertain_import):
    case = uncertain_import
    case.outcomes.update(original=RuntimeError(), second=RuntimeError())
    case.execute(case.preview())
    case.outcomes.clear()
    case.items["new"] = "new"

    plan = case.preview()

    assert plan["replayed_unconfirmed"] == 2
    assert "reimport_unconfirmed" not in plan
    assert (plan["added"], plan["unconfirmed"]) == (3, 0)
    job = case.execute(plan)
    assert (job["state"], job["added"], job["unconfirmed_count"]) == ("complete", 3, 0)
    assert [text for text, _ in case.writes] == [
        "original", "second", "original", "second", "new",
    ]


def test_ordinary_import_does_not_warn_when_no_unconfirmed_entry_is_planned(
    uncertain_import,
):
    case = uncertain_import
    case.outcomes["original"] = RuntimeError("unknown")
    case.execute(case.preview())
    del case.items["one"]
    case.items["new"] = "new"

    plan = case.preview()

    assert (plan["added"], plan["replayed_unconfirmed"]) == (1, 0)
    assert plan["unconfirmed_unavailable"] == 1
    assert "reimport_unconfirmed" not in plan


def test_unconfirmed_retry_reuses_mixed_ordinary_preview_scope(uncertain_import):
    case = uncertain_import
    case.outcomes.update(original=RuntimeError(), second=RuntimeError())
    case.execute(case.preview())

    ordinary = case.preview()
    scoped = case.preview(
        reimport_unconfirmed=True, plan_id=ordinary["plan_id"],
    )

    assert ordinary["replayed_unconfirmed"] == 2
    assert "reimport_unconfirmed" not in ordinary
    assert (scoped["reimport_unconfirmed"], scoped["replayed_unconfirmed"]) == (True, 2)


def test_explicit_unconfirmed_retry_stays_scoped_while_ordinary_import_is_mixed(
    scenario, uncertain_import,
):
    case = uncertain_import
    case.outcomes["original"] = RuntimeError("unknown")
    assert case.execute(case.preview())["unconfirmed"] == 1
    original_op = case.writes[0][1]
    case.items.update(one="edited", fresh="fresh")
    with closing(SyncLedger(case.path)) as cli:
        cli.put_source(SourceRow(
            scenario.source_key, scenario.root, "session_turn|chat|one", "default",
            "cli", "cli-op", state="writing",
        ))
    assert case.options()["unconfirmed_count"] == 1
    before = case.path.read_bytes()
    plan = case.preview(reimport_unconfirmed=True)
    assert (plan["reimport_unconfirmed"], plan["replayed_unconfirmed"]) == (True, 1)
    assert plan["unconfirmed_kinds"] == ["session_turn"]
    assert (plan["added"], plan["updated"], plan["unconfirmed_changed"]) == (1, 0, 1)
    assert "retry_requires_confirmation" not in plan
    ordinary = case.preview()
    assert (
        ordinary["added"], ordinary["updated"], ordinary["unconfirmed"],
        ordinary["replayed_unconfirmed"],
    ) == (2, 0, 0, 1)
    assert "reimport_unconfirmed" not in ordinary
    assert case.path.read_bytes() == before
    result = case.execute(plan)
    assert (result["state"], result["added"], result["created_memories"]) == ("complete", 1, 1)
    assert [text for text, _ in case.writes] == ["original", "second", "edited"]
    assert case.writes[-1][1] != original_op
    assert case.options()["unconfirmed_count"] == 0
    with closing(SyncLedger(case.path)) as cli:
        assert cli.unconfirmed_ops("default") == ["cli-op"]


def test_reimport_preview_remains_available_while_reload_pending(uncertain_import):
    case = uncertain_import
    case.outcomes["original"] = RuntimeError("unknown")
    case.execute(case.preview())
    ordinary = case.preview()
    case.activity.reload_pending = True

    plan = case.preview(
        reimport_unconfirmed=True, plan_id=ordinary["plan_id"],
    )
    assert plan["plan_id"]
    assert plan["added"] == 1
    assert "readers" not in plan


@pytest.mark.parametrize("change", ["op", "digest", "text", "missing"])
def test_reimport_unconfirmed_rechecks_whole_plan_before_abandon(uncertain_import, change):
    case = uncertain_import
    case.outcomes.update(original=RuntimeError(), second=RuntimeError())
    case.execute(case.preview())
    plan = case.preview(reimport_unconfirmed=True)
    if change in {"op", "digest"}:
        with closing(SyncLedger(case.path, namespace="portal")) as ledger:
            row = ledger.sources_by_op(case.writes[-1][1])[0]
            ledger.put_source(replace(row, **{"op_id" if change == "op" else "digest": "new"}))
    elif change == "missing":
        del case.items["two"]
    elif change == "text":
        case.items["two"] = "changed"
    assert case.execute(plan)["state"] == "changed"
    assert case.options()["unconfirmed_count"] == 2
    assert len(case.writes) == 2


@pytest.mark.parametrize(
    "uncertain_import", [True, False], indirect=True, ids=["shared", "private"],
)
@pytest.mark.parametrize("changed", [False, True])
def test_reimport_unconfirmed_receipt_only_confirms_original_text(uncertain_import, changed):
    case = uncertain_import
    case.outcomes["original"] = RuntimeError()
    case.execute(case.preview())
    if changed:
        case.items["one"] = "edited"
    plan = case.preview(reimport_unconfirmed=True)
    case.receipts[case.writes[0][1]] = SimpleNamespace(
        outputs=[{"unit_id": "saved", "created": True}],
    )
    job = case.execute(plan)
    assert job["state"] == ("changed" if changed else "complete")
    assert len(case.writes) == 2
    assert case.options()["unconfirmed_count"] == 0
    if changed:
        assert case.preview()["updated"] == 1
    else:
        assert (job["recovered"], job["created_memories"], job["unprocessed"]) == (1, 0, 0)


def test_reimport_unconfirmed_reextract_keeps_old_outputs_on_retry_and_empty(uncertain_import):
    case = uncertain_import
    del case.items["two"]
    case.execute(case.preview())
    old = case.writes[0][1]
    case.outcomes["original"] = RuntimeError()
    case.execute(case.preview(reextract="with_output"))
    plan = case.preview(reimport_unconfirmed=True)
    assert (plan["added"], plan["updated"]) == (0, 1)
    case.outcomes["original"] = LLMTimeoutError("timeout", during_extraction=True)
    failed = case.execute(plan)
    assert (failed["retryable"], failed["unconfirmed"]) == (1, 0)
    case.outcomes["original"] = "empty"
    done = case.execute(case.preview(retry_job_id=failed["job_id"]))
    assert done["without_output"] == 1
    with closing(SyncLedger(case.path, namespace="portal")) as ledger:
        assert ledger.sources_by_op(case.writes[-1][1])[0].refs == [old]
        assert ledger.get_output(old).refcount == 1
        assert not ledger.has_unconfirmed_ops("default")


def test_reimport_unconfirmed_missing_source_and_renewed_grant(uncertain_import):
    case = uncertain_import
    case.outcomes.update(original=RuntimeError(), second=RuntimeError())
    case.execute(case.preview())
    del case.items["two"]
    ordinary = case.preview()
    assert ordinary["replayed_unconfirmed"] == 1
    assert "reimport_unconfirmed" not in ordinary
    assert ordinary["added"] == ordinary["unconfirmed_unavailable"] == 1
    case.outcomes.clear()
    assert case.execute(ordinary)["added"] == 1
    assert case.options()["unconfirmed_count"] == 1
    missing = case.preview(reimport_unconfirmed=True)
    assert missing["unconfirmed_unavailable"] == 1 and missing["plan_id"] is None


def test_reimport_unconfirmed_mixed_receipts_and_retry_do_not_count_old_writes(uncertain_import):
    case = uncertain_import
    case.outcomes.update(original=RuntimeError(), second=RuntimeError())
    case.execute(case.preview())
    first, second = (op for _, op in case.writes)
    case.receipts[second] = SimpleNamespace(outputs=[])
    job = case.execute(case.preview(reimport_unconfirmed=True))
    assert job["state"] == "partial"
    assert (job["recovered"], job["unconfirmed"], job["created_memories"]) == (1, 1, 0)
    assert len(case.writes) == 3 and case.writes[-1][1] != first
    assert case.options()["unconfirmed_count"] == 1


def test_reimport_rolls_back_partial_registration_and_resumes_cleanup(uncertain_import):
    case = uncertain_import
    del case.items["two"]
    case.execute(case.preview())
    old = case.writes[0][1]
    case.items["one"] = "replacement"
    # Force a failure after recording outputs, at the last statement of the transaction.
    with closing(sqlite3.connect(case.path)) as db, db:
        db.execute(
            "CREATE TRIGGER stop_finish BEFORE INSERT ON sync_source "
            "WHEN NEW.state='cleanup_pending' BEGIN SELECT RAISE(ABORT, 'stop'); END"
        )
    assert case.execute(case.preview())["unconfirmed"] == 1
    op = case.writes[-1][1]
    with closing(SyncLedger(case.path, namespace="portal")) as ledger:
        source = ledger.sources_by_op(op)[0]
        assert ledger.get_output(op) is None
        assert ledger.get_output(old).refcount == 1
        assert not ledger.pending_for_space("default")
        # Simulate the partial reference a pre-fix writer could leave behind.
        key = f"{source.grant_id}|default|{source.root}|{source.item_id}"
        ledger.put_output(OutputRow("partial", "default", "sync", op, "digest"))
        ledger.add_refs(key, ["partial"])
        ledger.upsert(source.install_id, key, ["partial"], source.digest, time.time())
    with closing(sqlite3.connect(case.path)) as db, db:
        db.execute("DROP TRIGGER stop_finish")
    checked = []

    def record_check(uid, *_args, **_kwargs):
        checked.append(uid)

    case.api.get = record_check
    done = case.execute(case.preview(reimport_unconfirmed=True))
    assert (done["updated"], done["created_memories"], done["unconfirmed"]) == (1, 1, 0)
    assert checked == [old]
    with closing(SyncLedger(case.path, namespace="portal")) as ledger:
        partial_output = ledger.get_output("partial")
        assert partial_output.protected and partial_output.refcount == 0
        assert ledger.get_output(old).refcount == 0
        assert not ledger.pending_for_space("default")
        assert not ledger.has_unconfirmed_ops("default")


@pytest.mark.parametrize("fields", [
    {"reimport_unconfirmed": False},
    {"reimport_unconfirmed": True, "reextract": "with_output"},
    {"reimport_unconfirmed": True, "retry_job_id": "a" * 32},
    {"reimport_unconfirmed": True, "root_ids": ["root"]},
    {"reimport_unconfirmed": True, "types": ["session_turn"]},
])
def test_unconfirmed_preview_rejects_invalid_combinations(scenario, fields):
    with scenario.endpoint() as imports, pytest.raises(ValidationError):
        scenario.preview(imports, **fields)
