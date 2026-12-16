"""Portal import requests preserve authorization and per-source batch outcomes."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import (
    ConflictError,
    LocalTokenStore,
    NotFoundError,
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
from jiuwen_memory_entry.local.hosts.registry import workbuddy_import_projects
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
from jiuwen_memory_entry.local.portal_catalog import (
    ImportSources,
    client_cards,
    import_sources,
    scan_snapshot,
)
from jiuwen_memory_entry.local.portal_imports import (
    PortalAgentImports,
    PortalImportActivity,
    _ImportTask,
)
from jiuwen_memory_entry.local.scan import ProbeResult, ScanReport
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
        self.installs = {}
        self.scans = []
        self.workers = []
        self.engine_options = {}
        self.apply_error = None
        self.apply_report = SyncReport()
        self.target.prepare_home(self.home)
        self.register_token(self.install.install_id)
        monkeypatch.setattr(
            "jiuwen_memory_entry.local.portal_imports._load_install",
            self.load_install,
        )
        monkeypatch.setattr(
            HttpAgentTarget,
            "source_roots",
            lambda *_args: ImportSources((self.root,), ("fact", "session_turn")),
        )
        monkeypatch.setattr(PortalAgentImports, "_load_grant", self.load_grant)
        monkeypatch.setattr(PortalAgentImports, "_save_grant", self.save_grant)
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

    def load_install(self, _home, install_id):
        if install_id == self.install.install_id:
            return self.install
        return self.installs.get(install_id)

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
    def endpoint(
        self, *, authorize=lambda *_: True, activity=None, target=None, **options,
    ):
        imports = PortalAgentImports(
            self.home, target or self.target, SimpleNamespace(receipt_epoch="test"), authorize,
            memory_settings=self.settings, activity=activity, **options,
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
        options = self.request(endpoint, "options", install_id=fields.get("install_id"))
        return self.request(endpoint, "preview", source_id=options["source_id"], **fields)


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    return ImportScenario(tmp_path, monkeypatch)


@pytest.fixture
def workbuddy_sources(scenario, tmp_path, monkeypatch):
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
        lambda *_: ImportSources(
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


def test_queued_import_allows_preview_but_rejects_same_install_duplicate(scenario):
    target = replace(scenario.target, target_install_id="jiuwenswarm-target")
    with scenario.endpoint(target=target) as imports:
        first = scenario.preview(imports, types=["fact"])
        job = scenario.request(imports, "apply", plan_id=first["plan_id"])["job"]
        assert job["state"] == "queued"

        second = scenario.preview(imports, types=["fact"])
        with pytest.raises(AgentImportBusyError) as caught:
            scenario.request(imports, "apply", plan_id=second["plan_id"])
        status, body, _ = error_response(caught.value)
        assert (status, body["error"]) == (409, "AgentImportBusyError")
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


def test_shared_import_requires_confirmation_after_readers_change(scenario):
    readers = [{"scope": {"user": "reader-one"}, "content_role": "contributor"}]
    shared = Scope(org="local", space="default")
    with scenario.endpoint(
        shared_scope=shared,
        readers=lambda _security: list(readers),
    ) as imports:
        options = scenario.request(imports, "options")
        assert options["target"] == {"org": "local", "space": "default"}
        assert options["readers"] == readers
        preview = scenario.preview(imports, types=["fact"])
        assert preview["target"] == options["target"]

        readers.append({"scope": {"user": "reader-two"}, "content_role": "viewer"})
        with pytest.raises(ConflictError, match="readers changed"):
            scenario.request(imports, "apply", plan_id=preview["plan_id"])


def test_shared_import_reprompts_after_readers_change(scenario):
    readers = [{"scope": {"user": "reader-one"}, "content_role": "contributor"}]
    with scenario.endpoint(
        shared_scope=Scope(org="local", space="default"),
        readers=lambda _security: list(readers),
    ) as imports:
        scenario.home.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(scenario.home.data_dir, 0o700)
        first = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=first["plan_id"])
        scenario.workers.pop(0)()
        original_scan = scenario.scan

        def checked_scan(
            security, install, reader, access, grant, *, dry_run, plan, retry_writes,
        ):
            assert scenario.engine_options["grant_check"](grant)
            return original_scan(
                security, install, reader, access, grant,
                dry_run=dry_run, plan=plan, retry_writes=retry_writes,
            )

        scenario.scan = checked_scan
        readers.append({"scope": {"user": "reader-two"}, "content_role": "viewer"})
        second = scenario.preview(imports, types=["fact"])
        assert second["plan_id"]
        assert second["readers"] == readers
        scenario.request(imports, "apply", plan_id=second["plan_id"])
        scenario.workers.pop(0)()

        job = scenario.request(imports, "status", job_id=second["plan_id"])["job"]
        assert job["state"] == "complete"
        assert len(scenario.saved_grants) == 2
        assert scenario.saved_grants[-1].version > scenario.saved_grants[0].version


def test_shared_import_rejects_a_source_installation_from_another_project(scenario):
    with scenario.endpoint(
        shared_scope=Scope(org="local", space="other-project"),
        readers=lambda _security: [],
    ) as imports:
        with pytest.raises(PermissionDeniedError, match="outside the import project"):
            scenario.request(imports, "options")


def test_shared_import_grant_rechecks_the_source_project(scenario):
    shared = Scope(org="local", space="default")
    with scenario.endpoint(
        shared_scope=shared,
        readers=lambda _security: [],
    ) as imports:
        scenario.preview(imports, types=["fact"])
        grant_check = scenario.engine_options["grant_check"]
        assert grant_check(None)

        scenario.install = replace(scenario.install, project="other-project")

        assert not grant_check(None)


def test_shared_import_marks_authorization_change_as_changed(scenario):
    readers = []
    with scenario.endpoint(
        shared_scope=Scope(org="local", space="default"),
        readers=lambda _security: list(readers),
    ) as imports:
        preview = scenario.preview(imports, types=["fact"])
        scenario.home.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(scenario.home.data_dir, 0o700)
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        original_scan = scenario.scan

        def scan(security, install, reader, access, grant, *, dry_run, plan, retry_writes):
            if not dry_run:
                assert not scenario.engine_options["grant_check"](grant)
                return SyncReport(failed=[("", "SyncAuthorizationChanged")])
            return original_scan(
                security, install, reader, access, grant,
                dry_run=dry_run, plan=plan, retry_writes=retry_writes,
            )

        scenario.scan = scan
        readers.append({"scope": {"user": "new-reader"}, "content_role": "viewer"})
        scenario.workers.pop(0)()

        job = scenario.request(imports, "status", job_id=preview["plan_id"])["job"]
        assert job["state"] == "changed"
        assert scenario.request(imports, "options")["job"] is None


def test_shared_retry_preview_rejects_missing_ledger(scenario):
    with scenario.endpoint(
        shared_scope=Scope(org="local", space="default"),
        readers=lambda _security: [],
    ) as imports:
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
        with pytest.raises(AgentImportBusyError):
            second.check_disconnect(scenario.install.install_id)


def test_shared_activity_keeps_same_scope_job_queued(scenario):
    activity = PortalImportActivity()
    with (
        scenario.endpoint(activity=activity) as first,
        scenario.endpoint(activity=activity) as second,
    ):
        preview = scenario.preview(first, types=["fact"])
        scenario.request(first, "apply", plan_id=preview["plan_id"])

        job = second.latest_jobs([scenario.install.install_id])[scenario.install.install_id]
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
                target_install_id=None,
                run=lambda: None,
            ))
    finally:
        activity.close()

    assert len(submitted) == 1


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
        ] == "queued"
        assert second.latest_jobs([scenario.install.install_id]) == {}
        assert second.recent_jobs([scenario.install.install_id]) == []


def test_shared_activity_runs_queued_imports_in_order(scenario, monkeypatch):
    activity = PortalImportActivity()
    queued = []
    for install_id in ("hermes-first", "hermes-second"):
        installed = replace(scenario.install, install_id=install_id, host="hermes")
        scenario.installs[installed.install_id] = installed
        scenario.register_token(installed.install_id)
        queued.append(installed)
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
        for position, installed in enumerate(queued, 2):
            preview = scenario.preview(imports, install_id=installed.install_id, types=["fact"])
            job = scenario.request(
                imports, "apply", install_id=installed.install_id, plan_id=preview["plan_id"],
            )["job"]
            assert (job["state"], job["queue_position"]) == ("queued", position)
            jobs.append(job)
            time.sleep(0.01)
        latest, tasks = imports.job_snapshot(
            [scenario.install.install_id, *(item.install_id for item in queued)],
            limit=1,
        )
        assert [
            (item["state"], item["install_id"], item["queue_position"]) for item in tasks[:3]
        ] == [
            ("running", scenario.install.install_id, 1),
            ("queued", queued[0].install_id, 2),
            ("queued", queued[1].install_id, 3),
        ]
        assert {
            install_id: job["state"] for install_id, job in latest.items()
        } == {
            scenario.install.install_id: "running",
            queued[0].install_id: "queued",
            queued[1].install_id: "queued",
        }
        release.set()
        worker.result(timeout=5)

        first_job = scenario.request(imports, "status", job_id=first_job["job_id"])["job"]
        queued_jobs = [
            scenario.request(
                imports, "status", install_id=installed.install_id, job_id=job["job_id"],
            )["job"]
            for installed, job in zip(queued, jobs, strict=True)
        ]
        assert [first_job["state"], *(job["state"] for job in queued_jobs)] == ["complete"] * 3
        assert order == [scenario.install.install_id, *(item.install_id for item in queued)]


def test_reload_close_waits_for_running_import_and_interrupts_queued(scenario, monkeypatch):
    activity = PortalImportActivity()
    queued = replace(scenario.install, install_id="hermes-wait", host="hermes")
    scenario.installs[queued.install_id] = queued
    scenario.register_token(queued.install_id)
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

        other = scenario.preview(imports, install_id=queued.install_id, types=["fact"])
        pending = scenario.request(
            imports, "apply", install_id=queued.install_id, plan_id=other["plan_id"],
        )["job"]
        close_future = pool.submit(imports.close)

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            pending = scenario.request(
                imports, "status", install_id=queued.install_id, job_id=pending["job_id"],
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


def test_reload_stops_all_targets_before_waiting(scenario, monkeypatch):
    activity = PortalImportActivity()
    queued = replace(scenario.install, install_id="hermes-other", host="hermes")
    scenario.installs[queued.install_id] = queued
    scenario.register_token(queued.install_id)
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

        other = scenario.preview(second, install_id=queued.install_id, types=["fact"])
        pending = scenario.request(
            second, "apply", install_id=queued.install_id, plan_id=other["plan_id"],
        )["job"]
        prepared = activity.prepare_close((first, second))
        close_future = pool.submit(activity.finish_close, prepared)

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            pending = scenario.request(
                second, "status", install_id=queued.install_id, job_id=pending["job_id"],
            )["job"]
            if pending["state"] == "interrupted":
                break
            time.sleep(0.01)
        assert pending["state"] == "interrupted"
        assert not close_future.done()

        release.set()
        worker.result(timeout=5)
        close_future.result(timeout=5)
        assert started == [scenario.install.install_id]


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
        return _ImportTask(plan_id, install_id, "target", None, run)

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


@pytest.mark.parametrize("change,expected", [
    ("revoke", "interrupted"),
    ("egress", "changed"),
])
def test_queued_import_rechecks_when_turn_arrives(scenario, monkeypatch, change, expected):
    activity = PortalImportActivity()
    second = replace(scenario.install, install_id="hermes-import", host="hermes")
    scenario.installs[second.install_id] = second
    scenario.register_token(second.install_id)
    entered = Event()
    release = Event()
    scan = scenario.scan

    def paused_scan(*args, **kwargs):
        if not kwargs["dry_run"] and not entered.is_set():
            entered.set()
            assert release.wait(10)
        return scan(*args, **kwargs)

    with (
        scenario.endpoint(activity=activity) as imports,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        first = scenario.preview(imports, types=["fact"])
        scenario.request(imports, "apply", plan_id=first["plan_id"])
        monkeypatch.setattr(scenario, "scan", paused_scan)
        worker = pool.submit(scenario.workers.pop(0))
        assert entered.wait(5)
        second_preview = scenario.preview(
            imports, install_id=second.install_id, types=["fact"],
        )
        second_job = scenario.request(
            imports, "apply", install_id=second.install_id, plan_id=second_preview["plan_id"],
        )["job"]
        if change == "revoke":
            scenario.revoke_token(second.install_id)
        else:
            scenario.settings["llm"]["default"]["params"]["llm_base_url"] = (
                "https://changed.example/v1"
            )
        release.set()
        worker.result(timeout=5)

        job = scenario.request(
            imports, "status", install_id=second.install_id, job_id=second_job["job_id"],
        )["job"]
        assert job["state"] == expected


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


def test_dsh_web_uses_one_import_target_per_home(scenario, monkeypatch):
    root = scenario.root
    scenario.install = replace(
        scenario.install, host="dsh", instance=InstanceRef("dsh", root, profile="web"),
        mcp_check="verified",
    )
    desktop = replace(
        scenario.install, install_id="desktop",
        instance=InstanceRef("dsh", root, profile="desktop"),
    )
    installs = [scenario.install]
    owner = ProbeResult(
        "dsh", {"config_root": root, "profile": "desktop"},
        (), (root,), ("session_turn",), "found",
    )
    web = replace(owner, instance={"config_root": root, "profile": "web"},
                  memory_roots=(), importable=())
    report = ScanReport([owner, web], [], [])
    monkeypatch.setattr("jiuwen_memory_entry.local.portal_catalog._installs", lambda _: installs)
    monkeypatch.setattr(
        HttpAgentTarget, "source_roots",
        staticmethod(lambda home, install: import_sources(install, report)),
    )
    with scenario.endpoint() as imports:
        preview = scenario.preview(imports, types=["session_turn"])
        assert scenario.scans[-1][0].roots == (root,)
        installs.append(desktop)
        cards = client_cards(scan_snapshot(report), installs)
        web_card = next(c for c in cards if c["variant"] == "web")
        assert web_card["import_target"] == desktop.install_id
        assert web_card["target"] == web_card["verify_target"] == scenario.install.install_id
        restored = next(c for c in client_cards({}, installs) if c["variant"] == "web")
        assert restored["import_target"] == desktop.install_id
        assert scenario.request(imports, "options")["import_target"] == scenario.install.install_id
        scenario.register_token(desktop.install_id)
        with pytest.raises(ConflictError, match="source changed"):
            scenario.request(imports, "apply", plan_id=preview["plan_id"])
        assert not scenario.saved_grants and not scenario.workers

        installs[1] = replace(desktop, mcp_check="mcp_config_changed")
        assert scenario.request(imports, "options")["types"] == ["session_turn"]
        installs.pop()
        report.results.remove(web)
        assert scenario.request(imports, "options")["roots"] == []
        other = replace(
            owner, instance={"config_root": "other", "profile": "desktop"},
            memory_roots=("other",),
        )
        report.results[:] = [web, other]
        assert scenario.request(imports, "options")["types"] == []


@pytest.mark.parametrize("saved_profiles", [("desktop",), ("web",), ()])
def test_dsh_import_options_resolve_live_owner_after_partial_scan(
    scenario, monkeypatch, saved_profiles,
):
    root = scenario.root
    web = replace(
        scenario.install, host="dsh", instance=InstanceRef("dsh", root, profile="web"),
        mcp_check="verified", created_at=2,
    )
    desktop = replace(
        web, install_id="desktop", instance=InstanceRef("dsh", root, profile="desktop"),
        created_at=1,
    )
    installs = {web.install_id: web, desktop.install_id: desktop}
    first = ProbeResult(
        "dsh", {"config_root": root, "profile": "desktop"},
        (), (root,), ("session_turn",), "found",
    )
    second = replace(first, instance={"config_root": root, "profile": "web"})
    live = ScanReport([first, replace(second, memory_roots=(), importable=())], [], [])
    saved = [r for r in live.results if r.instance["profile"] in saved_profiles]
    snapshot = scan_snapshot(ScanReport(saved, [], []))
    cards = client_cards(snapshot, list(installs.values()))
    card = next(c for c in cards if c["variant"] == "web")
    assert card["target"] == card["verify_target"] == web.install_id
    assert not card.get("import_target")
    monkeypatch.setattr("jiuwen_memory_entry.local.portal_catalog._installs",
                        lambda _: list(installs.values()))
    monkeypatch.setattr("jiuwen_memory_entry.local.portal_imports._load_install",
                        lambda _, key: installs.get(key))
    monkeypatch.setattr(
        HttpAgentTarget, "source_roots",
        staticmethod(lambda home, install: import_sources(install, live)),
    )
    with scenario.endpoint() as imports:
        fallback = scenario.request(imports, "options", install_id=card["target"])
        assert fallback["import_target"] == web.install_id
        assert fallback["types"] == ["session_turn"]
        assert fallback["roots"] == [root]
        with pytest.raises(NotFoundError):
            scenario.request(imports, "options", install_id=desktop.install_id)
        scenario.register_token(desktop.install_id)
        options = scenario.request(imports, "options", install_id=card["target"])
        assert options["import_target"] == desktop.install_id
        assert options["types"] == ["session_turn"]
        assert options == scenario.request(imports, "options", install_id=desktop.install_id)
        selection = {"source_id": options["source_id"], "types": ["session_turn"]}
        with pytest.raises(ConflictError, match="source changed"):
            scenario.request(imports, "preview", install_id=web.install_id, **selection)
        preview = scenario.request(imports, "preview", install_id=desktop.install_id, **selection)
        scenario.request(
            imports, "apply", install_id=desktop.install_id, plan_id=preview["plan_id"],
        )
        assert set(scenario.grants) == {desktop.install_id}

        # An older installation record alone cannot own a profile that disappeared.
        live.results[:] = [second]
        remaining = scenario.request(imports, "options", install_id=web.install_id)
        assert remaining["import_target"] == web.install_id
        assert remaining["types"] == ["session_turn"]
        assert remaining["source_id"] != options["source_id"]


@pytest.fixture
def dsh_sources(scenario, monkeypatch):
    scenario.install = replace(
        scenario.install, host="dsh", mcp_check="verified", created_at=2,
        instance=InstanceRef("dsh", scenario.root, profile="web"),
    )
    desktop = replace(
        scenario.install, install_id="desktop", created_at=1,
        instance=InstanceRef("dsh", scenario.root, profile="desktop"),
    )
    sources = ImportSources((scenario.root,), ("session_turn",), ("desktop", "web"))
    monkeypatch.setattr(
        "jiuwen_memory_entry.local.portal_catalog._installs",
        lambda _: [desktop, scenario.install],
    )
    monkeypatch.setattr(
        "jiuwen_memory_entry.local.portal_imports._load_install",
        lambda home, key: desktop if key == "desktop" else scenario.load_install(home, key),
    )
    monkeypatch.setattr(HttpAgentTarget, "source_roots", lambda *_: sources)
    return sources


def test_revoked_dsh_owner_only_changes_on_new_options(scenario, dsh_sources):
    scenario.register_token("desktop")
    with scenario.endpoint() as imports:
        options = scenario.request(imports, "options")
        assert options["import_target"] == "desktop"
        preview = scenario.request(
            imports, "preview", install_id="desktop", source_id=options["source_id"],
            types=["session_turn"],
        )
        scenario.revoke_token("desktop")
        with pytest.raises(NotFoundError):
            scenario.request(imports, "apply", install_id="desktop", plan_id=preview["plan_id"])
        assert not scenario.saved_grants and not scenario.workers
        remaining = scenario.request(imports, "options")
        assert remaining["import_target"] == scenario.install.install_id
        assert remaining["source_id"] != options["source_id"]
        assert remaining["job"] is None
        preview = scenario.preview(imports, types=["session_turn"])
        scenario.request(imports, "apply", plan_id=preview["plan_id"])
        assert set(scenario.grants) == {scenario.install.install_id}
        assert len(scenario.workers) == 1


@pytest.mark.parametrize("same_plan", [True, False])
def test_slow_dsh_probe_allows_other_targets_and_serializes_commit(
    scenario, dsh_sources, monkeypatch, same_plan,
):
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

    monkeypatch.setattr(PortalAgentImports, "_load_grant", load_grant)
    monkeypatch.setattr(PortalAgentImports, "_save_grant", save_grant)
    entered = Event()
    release = Event()
    target = replace(scenario.target, target_install_id="other")

    def pause_first_probe(*_):
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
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
            pool.submit(other.check_disconnect, "unrelated").result(timeout=5)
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


@pytest.mark.parametrize("change", ["revoke", "disconnect", "expire", "owner", "close"])
def test_dsh_apply_rechecks_state_after_probe(scenario, dsh_sources, monkeypatch, change):
    with scenario.endpoint() as imports:
        plan_id = scenario.preview(imports, types=["session_turn"])["plan_id"]

        def change_during_probe(*_):
            if change == "revoke":
                scenario.revoke_token(scenario.install.install_id)
            elif change == "disconnect":
                scenario.install = replace(scenario.install, state=STATE_DISCONNECTED)
            elif change == "expire":
                monkeypatch.setattr("jiuwen_memory_entry.local.portal_imports._PLAN_TTL", -1)
            elif change == "owner":
                scenario.register_token("desktop")
            else:
                imports.close()
            return dsh_sources

        monkeypatch.setattr(HttpAgentTarget, "source_roots", change_during_probe)
        expected = NotFoundError if change in {"revoke", "disconnect"} else ConflictError
        with pytest.raises(expected):
            scenario.request(imports, "apply", plan_id=plan_id)
        assert not scenario.saved_grants and not scenario.workers
        assert not scenario.ledger_path.exists()


def test_shared_dsh_install_offers_the_official_session_source(scenario, monkeypatch):
    scenario.install = replace(
        scenario.install, host="dsh", instance=InstanceRef("dsh", scenario.root, profile="default"),
        entries=[{"value": {"profile": name}} for name in ("desktop", "web", "dsh-tui")],
        mcp_check="verified",
    )
    monkeypatch.setattr("jiuwen_memory_entry.local.portal_catalog._installs",
                        lambda _: [scenario.install])
    monkeypatch.setattr(
        HttpAgentTarget,
        "source_roots",
        lambda *_args: ImportSources(
            (scenario.root,), ("session_turn",), ("desktop", "web"),
        ),
    )
    with scenario.endpoint() as imports:
        options = scenario.request(imports, "options")
        assert options["roots"] == [scenario.root]
        assert options["types"] == ["session_turn"]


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
        plan_id = preview["plan_id"]
        scenario.request(imports, "apply", plan_id=plan_id)
        with sqlite3.connect(scenario.ledger_path) as db:
            db.execute(
                "UPDATE portal_import_job SET state='running', started_at=? WHERE id=?",
                (time.time(), plan_id),
            )
        with closing(SyncLedger(scenario.ledger_path)) as ledger:
            # The older results have the same digest but belong to an earlier import.
            ledger.upsert(install_id, keys["b"], ["old-unit"], "b", 1.0)
            ledger.upsert(install_id, keys["c"], ["old-unit"], "c", 1.0)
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
                    scenario.install.install_id, scenario.root, f"session_turn|session|{name}",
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
