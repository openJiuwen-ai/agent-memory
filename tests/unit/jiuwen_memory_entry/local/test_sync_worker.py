"""Accepted sync work rechecks credentials and preserves plans on lock conflicts."""

import json
from contextlib import closing
from threading import Event
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import (
    ConflictError,
    LocalTokenStore,
    Role,
    Scope,
    Surface,
    ValidationError,
    issue_token,
    new_request_context,
    token_digest,
)
from jiuwen_memory_entry.local.home import MemoryHome
from jiuwen_memory_entry.local.install import Installation, InstanceRef, set_sync_grant
from jiuwen_memory_entry.local.locks import file_lock
from jiuwen_memory_entry.local.service import LocalService
from jiuwen_memory_entry.local.sync.access import SourceAccess
from jiuwen_memory_entry.local.sync.engine import SyncEngine
from jiuwen_memory_entry.local.sync.grant import change_grant, new_grant
from jiuwen_memory_entry.local.sync.ledger import SyncLedger
from jiuwen_memory_entry.local.sync.plan import PLANS, PlanChanged, SyncPlan
from jiuwen_memory_entry.local.sync.readers.hermes import HermesReader
from jiuwen_memory_entry.local.sync.space import space_lock

pytestmark = pytest.mark.unit


class WriteAPI:
    receipt_epoch = "test"

    def __init__(self):
        self.writes = []

    def add(self, text, scope, **kwargs):
        self.writes.append(text)
        return [SimpleNamespace(id=f"u{len(self.writes)}")]

    @staticmethod
    def supports_operation_receipt():
        return False


class WorkerService(LocalService):
    def __init__(self, home, memory_api):
        super().__init__(home)
        self.memory_api = memory_api

    @property
    def api(self):
        return self.memory_api


@pytest.fixture
def worker(tmp_path):
    home = MemoryHome(tmp_path / "home")
    source = tmp_path / "hermes"
    (source / "memories").mkdir(parents=True)
    (source / "memories" / "MEMORY.md").write_text("- first fact\n", encoding="utf-8")
    grant = new_grant([str(source)], types={"fact"}, target_space="s")
    actor = Scope(org="local", agent="hermes-test")
    install = Installation(
        install_id="hermes-test", host="hermes", connector_id="hermes-test",
        actor=actor, project="s", state="connected", sync=grant.as_dict(),
        instance=InstanceRef("hermes", config_root=str(source), profile="default"),
    )
    directory = home.installs_dir / install.install_id
    directory.mkdir(parents=True)
    record = {
        "install_id": install.install_id, "host": install.host, "connector_id": install.install_id,
        "actor": {"org": "local", "agent": install.install_id}, "project": "s",
        "state": "connected", "sync": grant.as_dict(), "instance": {
            "kind": "hermes", "config_root": str(source), "profile": "default",
        },
    }
    (directory / "install.json").write_text(json.dumps(record), encoding="utf-8")
    token = issue_token()
    (directory / "token").write_text(token, encoding="utf-8")
    api = WriteAPI()
    local = WorkerService(home, api)
    with closing(LocalTokenStore(local.token_db())) as store:
        store.register(install.install_id, token_digest(token), actor, Role.USER)
        security = new_request_context(store.resolve(token), surface=Surface.HTTP)
    with closing(SyncLedger(home.data_dir / "local_sync.db")) as ledger:
        preview = SyncEngine(api, ledger).run_scan(
            security, install, HermesReader(), SourceAccess(grant), grant, dry_run=True,
        )
    plan = PLANS.put(SyncPlan(
        install_id=install.install_id, grant_id=grant.grant_id, grant_version=grant.version,
        target_space="s", writes=preview.writes, deletes=frozenset(preview.deletes),
    ))
    try:
        yield SimpleNamespace(
            service=local, api=api, install=install, grant=grant,
            security=security, plan=plan, source=source,
        )
    finally:
        local.sync_tasks.close()
        PLANS.pop(plan.plan_id)


def _run(worker):
    return worker.service.run_sync_task(
        worker.security, worker.install, worker.grant, worker.plan,
    )


@pytest.mark.parametrize("change", [
    "revoke", "rotate", "grant", "disconnect", "missing_install", "missing_grant",
    "revoked_grant", "actor",
])
def test_changed_authorization_prevents_any_worker_write(worker, change):
    if change in {"revoke", "rotate"}:
        with closing(LocalTokenStore(worker.service.token_db())) as store:
            if change == "revoke":
                store.revoke(worker.install.install_id)
            else:
                store.register(
                    worker.install.install_id, token_digest(issue_token()),
                    worker.install.actor, Role.USER,
                )
    else:
        record_path = worker.service.home.installs_dir / worker.install.install_id / "install.json"
        record = json.loads(record_path.read_text(encoding="utf-8"))
        if change == "grant":
            record["sync"] = change_grant(worker.grant, interval=60).as_dict()
        elif change == "missing_grant":
            record.pop("sync")
        elif change == "revoked_grant":
            record["sync"] = change_grant(worker.grant, revoked=True).as_dict()
        elif change == "actor":
            record["actor"]["agent"] = "another-agent"
        else:
            record["state"] = "disconnected"
        record_path.write_text(json.dumps(record), encoding="utf-8")
        if change == "missing_install":
            record_path.unlink()
    check = worker.service.sync_grant_check(worker.install, worker.grant, security=worker.security)
    assert not check()
    if change == "missing_install":
        with pytest.raises(ValidationError, match="install record is missing"):
            _run(worker)
    else:
        result = _run(worker)
        assert result["failed"] == [["", "SyncAuthorizationChanged"]]
    assert worker.api.writes == []
    assert PLANS.get(worker.plan.plan_id) is None


@pytest.mark.parametrize("lock_kind", ["install", "source", "space"])
def test_lock_busy_preserves_plan_and_unlock_allows_same_plan(worker, lock_kind):
    local = worker.service
    if lock_kind == "space":
        lock = space_lock(worker.grant.target_space, local.home.data_dir)
    else:
        path = (
            local.sync_lock_path(worker.install.install_id) if lock_kind == "install"
            else local.sync_source_lock_path(worker.install)
        )
        lock = file_lock(path)
    with lock, pytest.raises(ConflictError):
        _run(worker)
    assert PLANS.get(worker.plan.plan_id) == worker.plan
    assert worker.api.writes == []
    result = _run(worker)
    assert result["added"] == 1 and not result["failed"]
    assert PLANS.get(worker.plan.plan_id) is None
    assert _run(worker)["failed"] == [["", "SyncPlanExpired"]]
    assert len(worker.api.writes) == 1


def test_changed_source_requires_repreview(worker):
    (worker.source / "memories" / "MEMORY.md").write_text("- changed fact\n", encoding="utf-8")
    with pytest.raises(PlanChanged):
        _run(worker)
    assert worker.api.writes == []
    assert PLANS.get(worker.plan.plan_id) is None


def test_each_write_boundary_rechecks_revocation(worker):
    check = worker.service.sync_grant_check(worker.install, worker.grant, security=worker.security)
    assert check()
    with closing(LocalTokenStore(worker.service.token_db())) as store:
        store.revoke(worker.install.install_id)
    assert not check()


def test_accepted_task_revoked_before_worker_execution_does_not_write(worker):
    ready, release = Event(), Event()

    def run(progress):
        ready.set()
        assert release.wait(3)
        return _run(worker)

    manager = worker.service.sync_tasks
    task_id = "a" * 32
    manager.submit(task_id, worker.install.install_id, worker.plan.plan_id, run)
    try:
        assert ready.wait(3)
        with closing(LocalTokenStore(worker.service.token_db())) as store:
            store.revoke(worker.install.install_id)
    finally:
        release.set()
        manager.close()
    task = manager.get(task_id, worker.install.install_id)
    assert task["state"] == "partial"
    assert task["result"]["failed"] == [["", "SyncAuthorizationChanged"]]
    assert not worker.api.writes


def test_grant_change_after_lock_conflict_is_rejected(worker):
    with file_lock(worker.service.sync_lock_path(worker.install.install_id)):
        with pytest.raises(ConflictError):
            _run(worker)
    set_sync_grant(
        worker.service.home, worker.install.install_id,
        change_grant(worker.grant, interval=60),
    )
    assert _run(worker)["failed"] == [["", "SyncAuthorizationChanged"]]
    assert not worker.api.writes
