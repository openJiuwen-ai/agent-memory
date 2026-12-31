"""Source governance through the public API: dynamic quarantine blocks reads per range."""

# 白盒夹具：这些用例直接读写被测对象的私有成员来注入故障/断言内部阶段，
# 属于测试专用手法，不在生产代码里开放测试钩子。
# pylint: disable=protected-access

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import pytest
import yaml

from jiuwen_memory.api import (
    ConflictError,
    Context,
    ContinuityWrite,
    MemoryRef,
    PermissionDeniedError,
    RelationRecord,
    Scope,
    SpaceMember,
    SpaceSpec,
    TaskRequest,
    assemble_runtime,
)
from jiuwen_memory.common.errors import RelocationInProgressError, ValidationError
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.common.security.types import Role
from tests.support.connector_policies import AllowAllConnectorPolicy
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.unit


class RuntimeFixture(NamedTuple):
    runtime: Any
    api: Any
    project: Any
    owner: Any
    ops: Any
    config: Any


def _security(actor, role=Role.USER):
    return internal_context(ScopedAuthenticator(actor, role=role))


def _runtime(tmp_path, *, write_document=False):
    config = yaml.safe_load(Path("examples/role_memory/server.yaml").read_text())
    for name, spec in config["kv_store"].items():
        spec["params"]["db_path"] = str(tmp_path / f"{name}.db")
    config["permission"]["default"]["params"]["db_path"] = str(tmp_path / "permissions.db")
    if write_document:
        config["globals"]["write_document"] = True
        config["globals"]["watch_document"] = False
        config["globals"]["vector_enabled"] = False
        config["constructor"]["default"] = {"target": "document"}
        config["markdown_store"] = {
            "default": {"target": "local", "params": {"root": str(tmp_path / "docs")}},
        }
        config["shadow_index"] = {
            "default": {
                "target": "sqlite",
                "params": {"db_path": str(tmp_path / "shadow.db")},
            },
        }
        config["store_manager"] = {
            "default": {
                "target": "composite",
                "params": {
                    "domain_stores": {
                        "default": {
                            "kv_store": "default",
                            "shadow_recaller": "shadow",
                            "preferred_retrieval_pipeline": "recall_and_get_rank",
                        },
                    },
                },
            },
        }
        config["recaller"] = {"shadow": {"target": "shadow"}}
    runtime = assemble_runtime(config=config)
    api = runtime.api
    project = Scope(org="demo", space="role-project")
    owner = Scope(org="demo", user="owner")
    ops = Scope(org="demo", user="ops")
    api.create_space(
        SpaceSpec(org="demo", space="role-project", owner=owner),
        security=_security(ops, Role.ADMIN),
    )
    for name, value in config["globals"]["continuity_connectors"].items():
        api.add_space_member(
            "demo",
            "role-project",
            SpaceMember(scope=Scope(**value["actor"])),
            security=_security(owner),
        )
    return RuntimeFixture(runtime, api, project, owner, ops, config)


def test_task_hierarchy_uses_project_read_permission_for_parent(tmp_path):
    runtime, api, project, owner, _ops, _config = _runtime(tmp_path)
    try:
        root = api.continuity_task(
            project, TaskRequest("create", "hierarchy-root", title="Report"),
            security=_security(owner),
        )
        child = api.continuity_task(
            project, TaskRequest(
                "create", "hierarchy-child", title="Chapter", parent_task_id=root["task_id"],
            ),
            security=_security(owner),
        )
        leaf = api.continuity_task(
            project, TaskRequest(
                "create", "hierarchy-leaf", title="Section", parent_task_id=child["task_id"],
            ),
            security=_security(owner),
        )
        details = api.continuity_task(
            project, TaskRequest("get", task_id=leaf["task_id"]), security=_security(owner),
        )
        assert details["parent_task_id"] == child["task_id"]
        assert details["root_task_id"] == root["task_id"]
        outsider = _security(Scope(org="demo", user="outside-project"))
        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project, TaskRequest("get", task_id=root["task_id"]), security=outsider,
            )
        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project, TaskRequest("create", "outsider-child", parent_task_id=root["task_id"]),
                security=outsider,
            )
    finally:
        runtime.close()


def _gov(ops):
    return _security(ops, Role.ADMIN)


def test_bound_agent_can_self_bind_and_close_but_cannot_manage_task_metadata(tmp_path):
    runtime, api, project, owner, _ops, config = _runtime(tmp_path)
    workers = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "permission-task", title="Scoped work"),
            security=_security(owner),
        )
        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "bind",
                    "foreign-bind",
                    task["task_id"],
                    task["revision"],
                    connector_id="workbuddy",
                    context_id="foreign-session",
                ),
                security=_security(workers["hermes"]),
            )
        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "bind",
                    "metadata-bind",
                    task["task_id"],
                    task["revision"],
                    connector_id="workbuddy",
                    context_id="worker-session",
                    title="Changed by worker",
                ),
                security=_security(workers["workbuddy"]),
            )

        bound = api.continuity_task(
            project,
            TaskRequest(
                "bind",
                "self-bind",
                task["task_id"],
                task["revision"],
                connector_id="workbuddy",
                context_id="worker-session",
            ),
            security=_security(workers["workbuddy"]),
        )
        binding_id = bound["task"]["bindings"][-1]["binding_id"]
        bind_request = TaskRequest(
            "bind",
            "self-bind",
            task["task_id"],
            task["revision"],
            connector_id="workbuddy",
            context_id="worker-session",
        )
        api._continuity_connectors["workbuddy"] = {
            **config["globals"]["continuity_connectors"]["workbuddy"],
            "enabled": False,
        }
        replayed_bind = api.continuity_task(
            project, bind_request, security=_security(workers["workbuddy"])
        )
        assert replayed_bind["replayed"] is True
        assert replayed_bind["revision"] == bound["revision"]

        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "close",
                    "foreign-close",
                    task["task_id"],
                    bound["revision"],
                    binding_id=binding_id,
                ),
                security=_security(workers["hermes"]),
            )
        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "close", "unbound-close", task["task_id"], bound["revision"],
                ),
                security=_security(workers["workbuddy"]),
            )
        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "close",
                    "metadata-close",
                    task["task_id"],
                    bound["revision"],
                    binding_id=binding_id,
                    title="Changed while closing",
                ),
                security=_security(workers["workbuddy"]),
            )

        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "close",
                    "disabled-close",
                    task["task_id"],
                    bound["revision"],
                    binding_id=binding_id,
                ),
                security=_security(workers["workbuddy"]),
            )
        api._continuity_connectors["workbuddy"] = {
            **config["globals"]["continuity_connectors"]["workbuddy"],
            "projects": ["other-project"],
        }
        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "close",
                    "uncovered-project-close",
                    task["task_id"],
                    bound["revision"],
                    binding_id=binding_id,
                ),
                security=_security(workers["workbuddy"]),
            )
        api._continuity_connectors["workbuddy"] = {
            **config["globals"]["continuity_connectors"]["workbuddy"],
        }

        close_request = TaskRequest(
            "close",
            "worker-close",
            task["task_id"],
            bound["revision"],
            binding_id=binding_id,
        )
        closed = api.continuity_task(
            project,
            close_request,
            security=_security(workers["workbuddy"]),
        )
        assert closed["task"]["state"] == "closed"
        assert closed["revision"] == bound["revision"] + 1
        api._continuity_connectors["workbuddy"] = {
            **config["globals"]["continuity_connectors"]["workbuddy"],
            "enabled": False,
        }
        replayed_close = api.continuity_task(
            project, close_request, security=_security(workers["workbuddy"])
        )
        assert replayed_close["replayed"] is True
        assert replayed_close["revision"] == closed["revision"]
    finally:
        runtime.close()


def test_bind_connector_validation_distinguishes_failure_reason(tmp_path):
    runtime, api, project, owner, _ops, config = _runtime(tmp_path)
    original = config["globals"]["continuity_connectors"]["workbuddy"]
    connectors = api._continuity_connectors
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "connector-validation"), security=_security(owner)
        )
        checks = (
            ("missing", None, "not configured"),
            ("workbuddy", {**original, "enabled": False}, "disabled"),
            (
                "workbuddy",
                {
                    **original,
                    "actor": {**original["actor"], "org": "other"},
                },
                "organization",
            ),
            ("workbuddy", {**original, "projects": ["other-project"]}, "project"),
        )
        for index, (connector_id, settings, message) in enumerate(checks):
            if settings is not None:
                connectors["workbuddy"] = settings
            with pytest.raises(ValidationError, match=message):
                api.continuity_task(
                    project,
                    TaskRequest(
                        "bind",
                        f"connector-validation-{index}",
                        task["task_id"],
                        task["revision"],
                        connector_id=connector_id,
                        context_id="session",
                    ),
                    security=_security(owner),
                )
    finally:
        runtime.close()


def test_non_owner_connector_and_binding_failures_are_permission_denied(tmp_path):
    runtime, api, project, owner, _ops, config = _runtime(tmp_path)
    worker = Scope(**config["globals"]["continuity_connectors"]["workbuddy"]["actor"])
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "non-owner-errors"), security=_security(owner)
        )
        api._continuity_connectors["hermes"] = {
            **config["globals"]["continuity_connectors"]["hermes"],
            "enabled": False,
        }
        for request in (
            TaskRequest(
                "bind",
                "missing-connector",
                task["task_id"],
                task["revision"],
                connector_id="missing",
                context_id="session",
            ),
            TaskRequest(
                "bind",
                "foreign-disabled-connector",
                task["task_id"],
                task["revision"],
                connector_id="hermes",
                context_id="session",
            ),
            TaskRequest(
                "unbind",
                "missing-binding-unbind",
                task["task_id"],
                task["revision"],
                binding_id="missing",
            ),
            TaskRequest(
                "close",
                "missing-binding-close",
                task["task_id"],
                task["revision"],
                binding_id="missing",
            ),
        ):
            with pytest.raises(PermissionDeniedError):
                api.continuity_task(project, request, security=_security(worker))
    finally:
        runtime.close()


def test_bound_agent_can_unbind_only_its_own_binding(tmp_path):
    runtime, api, project, owner, _ops, config = _runtime(tmp_path)
    workers = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "unbind-task"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest(
                "bind",
                "worker-bind",
                task["task_id"],
                task["revision"],
                connector_id="workbuddy",
                context_id="worker-session",
            ),
            security=_security(workers["workbuddy"]),
        )
        binding_id = bound["task"]["bindings"][-1]["binding_id"]
        background = MemoryRef.of(
            api.add("owner background", project, security=_security(owner))[0]
        )

        for index, metadata in enumerate(
            (
                {"title": "Changed by worker"},
                {"description": "Changed by worker"},
                {"background": [background]},
            )
        ):
            with pytest.raises(PermissionDeniedError):
                api.continuity_task(
                    project,
                    TaskRequest(
                        "unbind",
                        f"metadata-unbind-{index}",
                        task["task_id"],
                        bound["revision"],
                        binding_id=binding_id,
                        **metadata,
                    ),
                    security=_security(workers["workbuddy"]),
                )

        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "unbind",
                    "foreign-unbind",
                    task["task_id"],
                    bound["revision"],
                    binding_id=binding_id,
                    reason="not mine",
                ),
                security=_security(workers["hermes"]),
            )

        unbind_request = TaskRequest(
            "unbind",
            "worker-unbind",
            task["task_id"],
            bound["revision"],
            binding_id=binding_id,
            reason="finished",
        )
        unbound = api.continuity_task(
            project, unbind_request, security=_security(workers["workbuddy"])
        )
        assert unbound["task"]["bindings"][-1]["active"] is False
        api._continuity_connectors["workbuddy"] = {
            **config["globals"]["continuity_connectors"]["workbuddy"],
            "enabled": False,
        }
        replayed_unbind = api.continuity_task(
            project, unbind_request, security=_security(workers["workbuddy"])
        )
        assert replayed_unbind["replayed"] is True
        assert replayed_unbind["revision"] == unbound["revision"]
        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "unbind",
                    "new-request-after-unbind",
                    task["task_id"],
                    unbound["revision"],
                    binding_id=binding_id,
                    reason="again",
                ),
                security=_security(workers["workbuddy"]),
            )
        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "close",
                    "revoked-binding-close",
                    task["task_id"],
                    unbound["revision"],
                    binding_id=binding_id,
                ),
                security=_security(workers["workbuddy"]),
            )
    finally:
        runtime.close()


def test_participant_close_revalidates_binding_at_commit(tmp_path, monkeypatch):
    runtime, api, project, owner, _ops, config = _runtime(tmp_path)
    worker = Scope(**config["globals"]["continuity_connectors"]["workbuddy"]["actor"])
    try:
        task = api.continuity_task(
            project,
            TaskRequest("create", "commit-task", title="Scoped work"),
            security=_security(owner),
        )
        bound = api.continuity_task(
            project,
            TaskRequest(
                "bind", "commit-bind", task["task_id"], task["revision"],
                connector_id="workbuddy", context_id="worker-session",
            ),
            security=_security(worker),
        )
        binding_id = bound["task"]["bindings"][-1]["binding_id"]
        service = api._continuity
        repo = service.repository
        state = {"armed": False, "revoked": False}
        real_task = service.task
        real_get = repo.get

        def armed_task(scope, request, owner_actor, read, *, connector_policy,
                       managing: bool = False):
            if request.request_id == "commit-close":
                state["armed"] = True
            try:
                return real_task(
                    scope, request, owner_actor, read,
                    connector_policy=connector_policy, managing=managing,
                )
            finally:
                state["armed"] = False

        def revoke_during_record_load(scope, kind, key):
            if not state["armed"] or kind != "tasks" or key != task["task_id"]:
                return real_get(scope, kind, key)
            if state["revoked"]:
                return real_get(scope, kind, key)
            state["revoked"] = True
            real_task(
                scope,
                TaskRequest(
                    "unbind", "revoke-first", task["task_id"], bound["revision"],
                    binding_id=binding_id,
                ),
                task["task"]["owner"],
                lambda ref: None,
                connector_policy=AllowAllConnectorPolicy(),
            )
            return real_get(scope, kind, key)

        monkeypatch.setattr(service, "task", armed_task)
        monkeypatch.setattr(repo, "get", revoke_during_record_load)
        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "close", "commit-close", task["task_id"], bound["revision"] + 1,
                    binding_id=binding_id,
                ),
                security=_security(worker),
            )
        monkeypatch.undo()
        record = real_get(project, "tasks", task["task_id"])
        assert record["state"] == "open"
        assert record["revision"] == bound["revision"] + 1
        assert record["bindings"][-1]["active"] is False
        assert set(record["receipts"]) == {"commit-task", "commit-bind", "revoke-first"}
    finally:
        runtime.close()


def test_participant_request_id_reuse_reports_conflict(tmp_path):
    runtime, api, project, owner, _ops, config = _runtime(tmp_path)
    connector_specs = config["globals"]["continuity_connectors"]
    worker = Scope(**connector_specs["workbuddy"]["actor"])
    hermes = Scope(**connector_specs["hermes"]["actor"])
    try:
        task = api.continuity_task(
            project,
            TaskRequest("create", "receipt-conflict", title="Scoped work"),
            security=_security(owner),
        )
        api.continuity_task(
            project,
            TaskRequest(
                "bind", "worker-bind", task["task_id"], task["revision"],
                connector_id="workbuddy", context_id="worker-session",
            ),
            security=_security(worker),
        )
        api._continuity_connectors["workbuddy"] = {
            **connector_specs["workbuddy"],
            "enabled": False,
        }
        with pytest.raises(ConflictError):
            api.continuity_task(
                project,
                TaskRequest(
                    "bind", "worker-bind", task["task_id"], task["revision"],
                    connector_id="workbuddy", context_id="other-session",
                ),
                security=_security(worker),
            )
        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "bind", "worker-bind", task["task_id"], task["revision"],
                    connector_id="hermes", context_id="session",
                ),
                security=_security(hermes),
            )
        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "bind", "worker-bind", task["task_id"], task["revision"],
                    connector_id="workbuddy", context_id="worker-session",
                ),
                security=_security(hermes),
            )
        api._continuity_connectors["workbuddy"] = {
            **connector_specs["workbuddy"],
            "actor": connector_specs["hermes"]["actor"],
        }
        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "bind", "worker-bind", task["task_id"], task["revision"],
                    connector_id="workbuddy", context_id="worker-session",
                ),
                security=_security(worker),
            )
        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "bind", "worker-bind", task["task_id"], task["revision"],
                    connector_id="workbuddy", context_id="worker-session",
                ),
                security=_security(hermes),
            )
        api._continuity_connectors["workbuddy"] = {**connector_specs["workbuddy"]}
    finally:
        runtime.close()


def test_participant_unbind_new_request_after_revocation_is_denied(tmp_path):
    runtime, api, project, owner, _ops, config = _runtime(tmp_path)
    worker = Scope(**config["globals"]["continuity_connectors"]["workbuddy"]["actor"])
    try:
        task = api.continuity_task(
            project,
            TaskRequest("create", "late-task", title="Scoped work"),
            security=_security(owner),
        )
        bound = api.continuity_task(
            project,
            TaskRequest(
                "bind", "late-bind", task["task_id"], task["revision"],
                connector_id="workbuddy", context_id="worker-session",
            ),
            security=_security(worker),
        )
        binding_id = bound["task"]["bindings"][-1]["binding_id"]
        unbound = api.continuity_task(
            project,
            TaskRequest(
                "unbind", "late-unbind", task["task_id"], bound["revision"],
                binding_id=binding_id,
            ),
            security=_security(worker),
        )
        assert unbound["revision"] == bound["revision"] + 1
        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "unbind", "late-again", task["task_id"], bound["revision"],
                    binding_id=binding_id, reason="retry",
                ),
                security=_security(worker),
            )
    finally:
        runtime.close()


def test_participant_bind_without_connector_is_permission_denied(tmp_path):
    runtime, api, project, owner, _ops, config = _runtime(tmp_path)
    worker = Scope(**config["globals"]["continuity_connectors"]["workbuddy"]["actor"])
    try:
        task = api.continuity_task(
            project,
            TaskRequest("create", "empty-connector-task", title="Scoped work"),
            security=_security(owner),
        )
        with pytest.raises(PermissionDeniedError):
            api.continuity_task(
                project,
                TaskRequest(
                    "bind", "empty-connector", task["task_id"], task["revision"],
                    connector_id="", context_id="session",
                ),
                security=_security(worker),
            )
    finally:
        runtime.close()


def test_owner_bind_replay_survives_connector_disable(tmp_path):
    runtime, api, project, owner, _ops, config = _runtime(tmp_path)
    try:
        task = api.continuity_task(
            project,
            TaskRequest("create", "owner-replay", title="Scoped work"),
            security=_security(owner),
        )
        bind_request = TaskRequest(
            "bind", "owner-bind", task["task_id"], task["revision"],
            connector_id="workbuddy", context_id="owner-session",
        )
        bound = api.continuity_task(project, bind_request, security=_security(owner))
        api._continuity_connectors["workbuddy"] = {
            **config["globals"]["continuity_connectors"]["workbuddy"],
            "enabled": False,
        }
        replayed = api.continuity_task(project, bind_request, security=_security(owner))
        assert replayed["replayed"] is True
        assert replayed["revision"] == bound["revision"]
    finally:
        runtime.close()


def test_quarantined_source_is_blocked_without_leaking_to_other_sources(tmp_path):
    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bindings = {}
        for name in actors:
            task = api.continuity_task(
                project,
                TaskRequest(
                    "bind",
                    name,
                    task["task_id"],
                    task["revision"],
                    connector_id=name,
                    context_id="session",
                ),
                security=_security(owner),
            )
            bindings[name] = task["task"]["bindings"][-1]["binding_id"]
        workbuddy_binding = bindings.get("workbuddy")
        hermes_binding = bindings.get("hermes")
        assert workbuddy_binding is not None, "WorkBuddy binding was not registered"
        assert hermes_binding is not None, "Hermes binding was not registered"
        units = api.add(
            "workbuddy fact",
            project,
            security=_security(actors["workbuddy"]),
            continuity=ContinuityWrite(task["task_id"], workbuddy_binding, "wb-event"),
        )
        api.add(
            "hermes fact",
            project,
            security=_security(actors["hermes"]),
            continuity=ContinuityWrite(task["task_id"], hermes_binding, "h-event"),
        )

        wb_ref = MemoryRef.of(units[0])
        reader = _security(actors["hermes"])
        assert api.get(wb_ref.unit_id, wb_ref.scope, security=reader).content == "workbuddy fact"

        # Dynamic quarantine with reason; only the workbuddy range becomes unavailable.
        api.quarantine_source(project, "workbuddy", "injected bad results", security=_gov(ops))
        with pytest.raises(PermissionDeniedError):
            api.get(wb_ref.unit_id, wb_ref.scope, security=reader)
        view = api.search("", Context(project), security=reader, task_id=task["task_id"])
        assert "workbuddy fact" not in str(view.items)
        # Other sources remain readable in the same project.
        assert "hermes fact" in str(view.items)

        # Release restores the source.
        assert api.release_source(project, "workbuddy", security=_gov(ops)) is True
        assert api.get(wb_ref.unit_id, wb_ref.scope, security=reader).content == "workbuddy fact"
    finally:
        runtime.close()


def test_quarantine_entry_is_governed(tmp_path):
    runtime, api, project, owner, ops, _ = _runtime(tmp_path)
    try:
        # A non-governance actor cannot isolate or release a source range.
        with pytest.raises(PermissionDeniedError):
            api.quarantine_source(project, "workbuddy", "reason", security=_security(owner))
        assert api.release_source(project, "workbuddy", security=_gov(ops)) is False
    finally:
        runtime.close()


def test_public_record_derives_and_enforces_source_dependency(tmp_path):
    from unittest.mock import Mock

    from jiuwen_memory.common.type_def import MemoryUnit, Segment

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    try:
        actor = Scope(**config["globals"]["continuity_connectors"]["workbuddy"]["actor"])
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest(
                "bind", "bind", task["task_id"], 1, connector_id="workbuddy", context_id="session"
            ),
            security=_security(owner),
        )
        extractor = Mock()
        extractor.extract.return_value = [
            MemoryUnit(id="proposed", scope=project, segments=[Segment(content="derived fact")])
        ]
        # White-box fixture/fault injection; do not expose a production test API.
        # pylint: disable-next=protected-access
        api._continuity.derivation_extractor = extractor
        # White-box fixture/fault injection; do not expose a production test API.
        # pylint: disable-next=protected-access
        api._continuity.derivation_version = "test/1"
        write = ContinuityWrite(
            task["task_id"], bound["task"]["bindings"][0]["binding_id"], "event"
        )
        first = api.add("source event", project, security=_security(actor), continuity=write)
        output = MemoryRef.of(first[0])
        derived = api.get(output.unit_id, output.scope, security=_security(actor))
        assert derived.content == "source event"
        replay = api.add("source event", project, security=_security(actor), continuity=write)
        assert [u.id for u in replay] == [u.id for u in first]
        extractor.extract.assert_called_once()
        api.quarantine_source(project, "workbuddy", "test quarantine", security=_gov(ops))
        with pytest.raises(PermissionDeniedError):
            api.get(output.unit_id, output.scope, security=_security(actor))
    finally:
        runtime.close()


def test_cross_space_source_quarantine_uses_trusted_recall_origin(tmp_path, monkeypatch):
    from jiuwen_memory.retrieval.types import RetrievalResult, RetrievedItem

    runtime, api, project, owner, ops, _ = _runtime(tmp_path)
    other = Scope(org=project.org, space="other-project")
    try:
        api.create_space(
            SpaceSpec(org=other.org, space=other.space, owner=owner),
            security=_gov(ops),
        )
        api.quarantine_source(project, "workbuddy", "invalid source", security=_gov(ops))

        async def recall(scope, query):
            return RetrievalResult(
                items=[
                    RetrievedItem(
                        unit_id=scope.space,
                        content=scope.space,
                        system_metadata={"continuity_connector": "workbuddy", "space": other.space},
                    )
                ]
            )

        # White-box fixture/fault injection; do not expose a production test API.
        # pylint: disable-next=protected-access
        monkeypatch.setattr(api._queries, "recall", recall)
        result = api.search(
            "evidence",
            Context(
                Scope(org=project.org),
                extensions={
                    "spaces": [project.space, other.space],
                },
            ),
            security=_security(owner),
        )
        assert [item.unit_id for item in result.items] == [other.space]
        assert any(error.error_type == "dependency_check_required" for error in result.errors)
    finally:
        runtime.close()


def test_role_record_persists_event_time(tmp_path):
    runtime, api, project, owner, _, config = _runtime(tmp_path)
    connector, settings = next(iter(config["globals"]["continuity_connectors"].items()))
    actor = Scope(**settings["actor"])
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        task = api.continuity_task(
            project,
            TaskRequest(
                "bind",
                "bind",
                task["task_id"],
                task["revision"],
                connector_id=connector,
                context_id="time-test",
            ),
            security=_security(owner),
        )
        write = ContinuityWrite(task["task_id"], task["task"]["bindings"][0]["binding_id"], "event")
        units = api.add(
            "old observation",
            project,
            security=_security(actor),
            continuity=write,
            event_time=datetime.fromisoformat("2024-02-03T12:00:00+08:00"),
        )
        unit = api.get(units[0].id, project, security=_security(actor))
        assert unit.temporal.t_event == datetime.fromisoformat("2024-02-03T12:00:00+08:00")
    finally:
        runtime.close()


@pytest.mark.parametrize(
    "metadata",
    [
        {"continuity_envelope": '{"occurred_at":"2001-01-01T00:00:00Z"}'},
        {"continuity_envelope": "not json"},
        {"continuity_envelope": '{"occurred_at":1}'},
        {"continuity_envelope": '{"occurred_at":"2001-01-01T00:00:00"}'},
        {"continuity_connector": "workbuddy"},
        {"continuity_kind": "relation"},
        {"continuity_event": "forged"},
        {"continuity_future_reserved": "value"},
    ],
)
@pytest.mark.parametrize("method", ["add", "batch_add"])
def test_public_writes_reject_continuity_metadata(tmp_path, metadata, method):
    from jiuwen_memory.control.types import BatchWriteItem

    runtime, api, project, owner, _, _ = _runtime(tmp_path)
    try:
        with pytest.raises(ValidationError, match="保留"):
            if method == "add":
                api.add("forged", project, system_metadata=metadata, security=_security(owner))
            else:
                api.batch_add(
                    [BatchWriteItem(content="forged")],
                    project,
                    system_metadata=metadata,
                    security=_security(owner),
                )
    finally:
        runtime.close()


def test_explicit_event_time_is_independent_of_message_time(tmp_path):
    runtime, api, project, owner, _, _ = _runtime(tmp_path)
    try:
        event = datetime(2001, 1, 1, tzinfo=UTC)
        message = datetime(2024, 2, 3, tzinfo=UTC)
        unit = api.add(
            "observation", project, event_time=event, occurred_at=message, security=_security(owner)
        )[0]
        assert unit.temporal.t_event == event
        assert unit.temporal.t_message == message
    finally:
        runtime.close()


@pytest.mark.parametrize("value", [1, "2001-01-01", datetime(2001, 1, 1)])
def test_event_time_requires_aware_datetime(tmp_path, value):
    runtime, api, project, owner, _, _ = _runtime(tmp_path)
    try:
        with pytest.raises(ValidationError, match="timezone-aware"):
            api.add("event", project, event_time=value, security=_security(owner))
    finally:
        runtime.close()


def test_batch_item_and_update_cannot_inject_reserved_metadata(tmp_path):
    from jiuwen_memory.control.types import BatchWriteItem, MemoryPatch

    runtime, api, project, owner, _, _ = _runtime(tmp_path)
    try:
        result = api.batch_add(
            [
                BatchWriteItem(content="forged", system_metadata={"continuity_kind": "relation"}),
                BatchWriteItem(content="legitimate"),
            ],
            project,
            security=_security(owner),
        )
        assert result.outcomes[0].error_type == "ValidationError"
        assert not result.outcomes[1].error
        unit = result.outcomes[1].units[0]
        with pytest.raises(ValidationError, match="保留"):
            api.update(
                unit.id,
                project,
                MemoryPatch(system_metadata={"continuity_event": "fake"}),
                security=_security(owner),
            )
    finally:
        runtime.close()


def test_reserved_prefix_check_does_not_crash_on_non_string_key(tmp_path):
    runtime, api, project, owner, _, _ = _runtime(tmp_path)
    try:
        with pytest.raises(ValidationError):
            api.add("invalid", project, system_metadata={1: "value"}, security=_security(owner))
    finally:
        runtime.close()


def test_add_with_continuity_is_idempotent_and_returns_units(tmp_path):

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest(
                "bind",
                "workbuddy",
                task["task_id"],
                task["revision"],
                connector_id="workbuddy",
                context_id="session",
            ),
            security=_security(owner),
        )
        binding_id = bound["task"]["bindings"][-1]["binding_id"]
        continuity = ContinuityWrite(
            task["task_id"],
            binding_id,
            "wb-evt-1",
            kind="result",
            source_locator="jira:WB-101",
        )
        writer = _security(actors["workbuddy"])
        units = api.add(
            "v2 下批量 20 复测通过",
            project,
            security=writer,
            continuity=continuity,
            tags=["duty:testing"],
        )
        assert [u.content for u in units] == ["v2 下批量 20 复测通过"]
        assert units[0].system_metadata["continuity_event"] == "wb-evt-1"
        assert "duty:testing" in (units[0].tags or [])
        # source_locator lands on MemoryUnit.source_ref (S11 5.2 落盘映射).
        assert units[0].source_ref == "jira:WB-101"
        replay = api.add(
            "v2 下批量 20 复测通过",
            project,
            security=writer,
            continuity=continuity,
            tags=["duty:testing"],
        )
        assert [u.id for u in replay] == [u.id for u in units]
        # 改了会改变落盘内容的参数就不是同一请求：必须冲突，不能复用旧回执。
        with pytest.raises(Exception, match="different content"):
            api.add(
                "v2 下批量 20 复测通过",
                project,
                security=writer,
                continuity=continuity,
                tags=["duty:testing"],
                event_time=datetime.fromisoformat("2025-01-01T00:00:00+08:00"),
            )
    finally:
        runtime.close()


def test_add_with_continuity_raises_write_incomplete_on_partial_receipt(tmp_path, monkeypatch):
    from jiuwen_memory.api import WriteIncompleteError

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest(
                "bind",
                "workbuddy",
                task["task_id"],
                task["revision"],
                connector_id="workbuddy",
                context_id="session",
            ),
            security=_security(owner),
        )
        binding_id = bound["task"]["bindings"][-1]["binding_id"]
        continuity = ContinuityWrite(task["task_id"], binding_id, "wb-evt-2")
        original = api._role_writer

        def failing_writer(scope, security, **_kwargs):
            def write(content, metadata):
                raise OSError("content store unavailable")

            return write

        monkeypatch.setattr(api, "_role_writer", failing_writer)
        with pytest.raises(WriteIncompleteError) as raised:
            api.add("lost", project, security=_security(actors["workbuddy"]), continuity=continuity)
        assert raised.value.operation_id
        assert raised.value.status in {"unknown", "partial"}
        assert raised.value.retry_action in {"retry_original_write", "recover_then_retry"}
        monkeypatch.setattr(api, "_role_writer", original)
    finally:
        runtime.close()


@pytest.mark.parametrize("write_document", [False, True])
def test_continuity_add_unknown_retry_recovers_written_body_without_duplicate(
    tmp_path, monkeypatch, write_document,
):
    runtime, api, project, owner, ops, config = _runtime(
        tmp_path, write_document=write_document,
    )
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest(
                "bind",
                "workbuddy",
                task["task_id"],
                task["revision"],
                connector_id="workbuddy",
                context_id="session",
            ),
            security=_security(owner),
        )
        binding_id = bound["task"]["bindings"][-1]["binding_id"]
        continuity = ContinuityWrite(task["task_id"], binding_id, "wb-evt-recover")
        writer = _security(actors["workbuddy"])
        service = api._continuity
        operation_id = api._continuity_operation_id(project, continuity)
        save = service.repository.save

        def fail_partial_save(scope, kind, key, record):
            if kind == "events" and record.get("status") == "partial":
                raise OSError("simulated crash before references were saved")
            save(scope, kind, key, record)

        monkeypatch.setattr(service.repository, "save", fail_partial_save)
        with pytest.raises(OSError):
            api.add("recovered body", project, security=writer, continuity=continuity)
        receipt = service.repository.get(project, "events", operation_id)
        assert receipt["status"] == "unknown"
        assert receipt["refs"] == []
        stored = api.list(
            project,
            security=writer,
            filters={"system_metadata.continuity_operation_id": {"eq": operation_id}},
        ).items
        assert [unit.content for unit in stored] == ["recovered body"]
        markdown = (
            tmp_path / "docs" / stored[0].system_metadata["md_filename"]
            if write_document else None
        )
        if markdown is not None:
            assert not api._queries.supports_exact_metadata_lookup
            assert markdown.read_text(encoding="utf-8").count("recovered body") == 1

        monkeypatch.setattr(service.repository, "save", save)
        units = api.add("recovered body", project, security=writer, continuity=continuity)
        assert [unit.content for unit in units] == ["recovered body"]
        receipt = service.repository.get(project, "events", operation_id)
        assert receipt["status"] == "committed"
        assert len(receipt["refs"]) == 1
        task_state = service.repository.get(project, "tasks", task["task_id"])
        assert len(task_state["background"]) == 1
        revision = task_state["revision"]
        replay = api.add("recovered body", project, security=writer, continuity=continuity)
        assert [unit.id for unit in replay] == [unit.id for unit in units]
        assert service.repository.get(project, "tasks", task["task_id"])["revision"] == revision
        stored = api.list(
            project,
            security=writer,
            filters={"system_metadata.continuity_operation_id": {"eq": operation_id}},
        ).items
        assert len(stored) == 1
        if markdown is not None:
            assert markdown.read_text(encoding="utf-8").count("recovered body") == 1
    finally:
        runtime.close()


def test_continuity_add_non_exact_empty_lookup_does_not_rewrite_document(
    tmp_path, monkeypatch,
):
    from jiuwen_memory.api import WriteIncompleteError

    runtime, api, project, owner, _ops, config = _runtime(
        tmp_path, write_document=True,
    )
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest(
                "bind",
                "workbuddy",
                task["task_id"],
                task["revision"],
                connector_id="workbuddy",
                context_id="session",
            ),
            security=_security(owner),
        )
        continuity = ContinuityWrite(
            task["task_id"], bound["task"]["bindings"][-1]["binding_id"], "wb-evt-no-body",
        )
        writer = _security(actors["workbuddy"])
        service = api._continuity
        operation_id = api._continuity_operation_id(project, continuity)
        original_writer = api._role_writer

        def fail_before_write(*_args, **_kwargs):
            def write_failure(*_write_args):
                raise RuntimeError("write did not start")

            return write_failure

        monkeypatch.setattr(api, "_role_writer", fail_before_write)
        with pytest.raises(WriteIncompleteError) as first:
            api.add("unwritten body", project, security=writer, continuity=continuity)
        assert first.value.retry_action == "recover_then_retry"

        monkeypatch.setattr(api, "_role_writer", original_writer)
        with pytest.raises(WriteIncompleteError) as retried:
            api.add("unwritten body", project, security=writer, continuity=continuity)
        assert retried.value.status == "unknown"
        assert retried.value.retry_action == "recovery_unavailable"
        assert service.repository.get(project, "events", operation_id)["status"] == "unknown"
        assert not api.list(
            project,
            security=writer,
            filters={"system_metadata.continuity_operation_id": {"eq": operation_id}},
        ).items
        assert not list((tmp_path / "docs").rglob("*.md"))
    finally:
        runtime.close()


@pytest.mark.parametrize("write_document", [False, True])
def test_continuity_add_unknown_retry_recovers_split_units_without_duplicate(
    tmp_path, monkeypatch, write_document,
):
    runtime, api, project, owner, ops, config = _runtime(
        tmp_path, write_document=write_document,
    )
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest(
                "bind",
                "workbuddy",
                task["task_id"],
                task["revision"],
                connector_id="workbuddy",
                context_id="session",
            ),
            security=_security(owner),
        )
        continuity = ContinuityWrite(
            task["task_id"], bound["task"]["bindings"][-1]["binding_id"], "wb-evt-split",
        )
        writer = _security(actors["workbuddy"])
        service = api._continuity
        operation_id = api._continuity_operation_id(project, continuity)
        content = "\n\n".join(
            f"paragraph {index} " + "x" * 5000 for index in range(4)
        )
        save = service.repository.save

        def fail_partial_save(scope, kind, key, record):
            if kind == "events" and record.get("status") == "partial":
                raise OSError("simulated crash before references were saved")
            save(scope, kind, key, record)

        monkeypatch.setattr(service.repository, "save", fail_partial_save)
        with pytest.raises(OSError):
            api.add(content, project, security=writer, continuity=continuity)
        receipt = service.repository.get(project, "events", operation_id)
        assert receipt["status"] == "unknown"
        assert receipt["refs"] == []
        stored = api.list(
            project,
            security=writer,
            filters={"system_metadata.continuity_operation_id": {"eq": operation_id}},
        ).items
        assert len(stored) == 4
        assert sorted(unit.system_metadata["_part"] for unit in stored) == [1, 2, 3, 4]
        markdown = (
            tmp_path / "docs" / stored[0].system_metadata["md_filename"]
            if write_document else None
        )
        if markdown is not None:
            assert markdown.read_text(encoding="utf-8").count("paragraph ") == 4

        monkeypatch.setattr(service.repository, "save", save)
        units = api.add(content, project, security=writer, continuity=continuity)
        assert len(units) == 4
        assert "\n\n".join(unit.content for unit in units) == content
        receipt = service.repository.get(project, "events", operation_id)
        assert receipt["status"] == "committed"
        assert len(receipt["refs"]) == 4
        task_state = service.repository.get(project, "tasks", task["task_id"])
        assert len(task_state["background"]) == 4
        revision = task_state["revision"]
        replay = api.add(content, project, security=writer, continuity=continuity)
        assert [unit.id for unit in replay] == [unit.id for unit in units]
        assert service.repository.get(project, "tasks", task["task_id"])["revision"] == revision
        stored = api.list(
            project,
            security=writer,
            filters={"system_metadata.continuity_operation_id": {"eq": operation_id}},
        ).items
        assert len(stored) == 4
        if markdown is not None:
            assert markdown.read_text(encoding="utf-8").count("paragraph ") == 4
    finally:
        runtime.close()


def test_continuity_add_preserves_recovery_conflict_retry_action(tmp_path, monkeypatch):
    from jiuwen_memory.api import WriteIncompleteError

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest(
                "bind",
                "workbuddy",
                task["task_id"],
                task["revision"],
                connector_id="workbuddy",
                context_id="session",
            ),
            security=_security(owner),
        )
        continuity = ContinuityWrite(
            task["task_id"], bound["task"]["bindings"][-1]["binding_id"], "wb-evt-conflict",
        )
        service = api._continuity
        operation_id = api._continuity_operation_id(project, continuity)

        def conflict_record(*_args, **_kwargs):
            return {
                "status": "unknown",
                "operation_id": operation_id,
                "refs": [],
                "retry_action": "recovery_conflict",
            }

        monkeypatch.setattr(service, "record", conflict_record)
        with pytest.raises(WriteIncompleteError) as raised:
            api.add(
                "conflicted body",
                project,
                security=_security(actors["workbuddy"]),
                continuity=continuity,
            )
        assert raised.value.status == "unknown"
        assert raised.value.retry_action == "recovery_conflict"
    finally:
        runtime.close()


def test_event_lookup_pages_and_deduplicates_units(monkeypatch):
    from jiuwen_memory.api.memory_api_impl import continuity_ops as module
    from jiuwen_memory.common.type_def import MemoryUnit

    calls = []
    pages = {
        0: [MemoryUnit(id="u1"), MemoryUnit(id="u2")],
        2: [MemoryUnit(id="u2"), MemoryUnit(id="u3")],
    }

    class _API:
        @staticmethod
        def _continuity_metadata_lookup(
            scope, security, field, value, *, limit, offset=0,
        ):
            calls.append((field, value, limit, offset))
            return pages.get(offset, [])

        _continuity_event_lookup = module.ContinuityOpsMixin._continuity_event_lookup

    monkeypatch.setattr(module, "_CONTINUITY_EVENT_PAGE_SIZE", 2)
    units = _API()._continuity_event_lookup(None, None, "op")
    assert [unit.id for unit in units] == ["u1", "u2", "u3"]
    assert calls == [
        ("continuity_operation_id", "op", 2, 0),
        ("continuity_operation_id", "op", 2, 2),
        ("continuity_operation_id", "op", 2, 4),
    ]


def test_batch_add_with_continuity_is_per_item_idempotent(tmp_path):
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest(
                "bind",
                "workbuddy",
                task["task_id"],
                task["revision"],
                connector_id="workbuddy",
                context_id="session",
            ),
            security=_security(owner),
        )
        binding_id = bound["task"]["bindings"][-1]["binding_id"]
        writer = _security(actors["workbuddy"])
        first = api.batch_add(
            [
                BatchWriteItem(
                    "history 1",
                    project,
                    continuity=ContinuityWrite(task["task_id"], binding_id, "h-1"),
                ),
                BatchWriteItem("plain record", project),
                BatchWriteItem(
                    "history 2",
                    project,
                    continuity=ContinuityWrite(task["task_id"], binding_id, "h-2"),
                ),
            ],
            project,
            security=writer,
        )
        by_index = {outcome.index: outcome for outcome in first.outcomes}
        assert by_index[0].continuity_status == "committed"
        assert by_index[0].operation_id
        assert by_index[1].continuity_status == ""
        assert by_index[2].continuity_status == "committed"
        # Replaying the same events does not duplicate the saved units.
        replay = api.batch_add(
            [
                BatchWriteItem(
                    "history 1",
                    project,
                    continuity=ContinuityWrite(task["task_id"], binding_id, "h-1"),
                ),
                BatchWriteItem(
                    "history 2",
                    project,
                    continuity=ContinuityWrite(task["task_id"], binding_id, "h-2"),
                ),
            ],
            project,
            security=writer,
        )
        assert [outcome.units[0].id for outcome in replay.outcomes] == [
            by_index[0].units[0].id,
            by_index[2].units[0].id,
        ]
    finally:
        runtime.close()


def test_search_with_duty_returns_view_paths_and_meta(tmp_path):

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    try:
        api.continuity_task(project, TaskRequest("create", "create"), security=_security(owner))
        a = api.add("payment timeout", project, security=_security(owner))[0]
        b = api.add("a test method", project, security=_security(owner))[0]
        api.continuity_relation(
            project,
            RelationRecord(
                "r",
                MemoryRef.of(b),
                MemoryRef.of(a),
                "verification_method_for",
                status="confirmed",
                evidence_refs=[MemoryRef.of(b)],
            ),
            0,
            security=_security(owner),
        )
        result = api.search(
            "",
            Context(project),
            security=_security(owner),
            anchor=MemoryRef.of(a),
            duty="testing",
            top_k=5,
        )
        assert result.paths, "职责视图应返回路径"
        assert result.view_meta is not None
        assert result.view_meta["duties"] == ["testing"]
        assert any(item.view for item in result.items)
    finally:
        runtime.close()


def test_search_view_is_rejected_with_cross_space(tmp_path):

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    try:
        with pytest.raises(ValidationError):
            api.search(
                "q",
                Context(project, {"spaces": []}),
                security=_security(owner),
                duty="testing",
            )
    finally:
        runtime.close()


def test_list_filters_quarantined_source_without_failing_the_page(tmp_path):
    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bindings = {}
        for name in ("workbuddy", "hermes"):
            task = api.continuity_task(
                project,
                TaskRequest(
                    "bind",
                    name,
                    task["task_id"],
                    task["revision"],
                    connector_id=name,
                    context_id="session",
                ),
                security=_security(owner),
            )
            bindings[name] = task["task"]["bindings"][-1]["binding_id"]
        api.add(
            "workbuddy fact",
            project,
            security=_security(actors["workbuddy"]),
            continuity=ContinuityWrite(
                task["task_id"], bindings.get("workbuddy", ""), "wb-1"
            ),
        )
        api.add(
            "hermes fact",
            project,
            security=_security(actors["hermes"]),
            continuity=ContinuityWrite(
                task["task_id"], bindings.get("hermes", ""), "h-1"
            ),
        )

        api.quarantine_source(project, "workbuddy", "injected bad results", security=_gov(ops))

        # One quarantined source no longer fails the whole page: it is filtered before
        # pagination, and count reflects the filtered page.
        page = api.list(project, security=_security(actors["hermes"]))
        contents = [unit.content for unit in page.items]
        assert "hermes fact" in contents
        assert "workbuddy fact" not in contents
        assert page.count == len(contents)

        api.release_source(project, "workbuddy", security=_gov(ops))
        restored = api.list(project, security=_security(actors["hermes"]))
        assert "workbuddy fact" in [unit.content for unit in restored.items]
    finally:
        runtime.close()


def test_list_without_continuity_filters_before_pagination(tmp_path, monkeypatch):
    runtime, api, project, owner, _ops, config = _runtime(tmp_path)
    workbuddy = Scope(**config["globals"]["continuity_connectors"]["workbuddy"]["actor"])
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        task = api.continuity_task(
            project,
            TaskRequest(
                "bind",
                "bind",
                task["task_id"],
                task["revision"],
                connector_id="workbuddy",
                context_id="session",
            ),
            security=_security(owner),
        )
        binding_id = task["task"]["bindings"][-1]["binding_id"]
        ordinary = []
        for index in range(3):
            ordinary.append(
                api.add(f"ordinary {index}", project, security=_security(owner))[0].content
            )
            if index < 2:
                api.add(
                    f"continuity {index}",
                    project,
                    security=_security(workbuddy),
                    continuity=ContinuityWrite(
                        task["task_id"], binding_id, f"event-{index}",
                    ),
                )

        monkeypatch.setattr(api, "_continuity", None)
        monkeypatch.setattr(api, "_continuity_connectors", {})

        first = api.list(project, security=_security(owner), offset=0, limit=2)
        second = api.list(project, security=_security(owner), offset=2, limit=2)
        contents = [unit.content for unit in (*first.items, *second.items)]

        assert first.count == 3
        assert second.count == 3
        assert len(first.items) == 2
        assert len(second.items) == 1
        assert sorted(contents) == sorted(ordinary)
        assert not any(content.startswith("continuity ") for content in contents)
    finally:
        runtime.close()


def test_list_drops_entries_whose_dependency_evidence_changed(tmp_path, monkeypatch):
    """`list` must not hand back a conclusion `get` already refuses to read."""
    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        evidence = api.add(
            "evidence", project, security=wb,
            continuity=ContinuityWrite(task["task_id"], binding, "e-1"),
        )[0]
        conclusion = api.add(
            "conclusion", project, security=wb,
            continuity=ContinuityWrite(
                task["task_id"], binding, "e-2",
                evidence_refs=[MemoryRef.of(evidence)],
            ),
        )[0]
        assert "conclusion" in [u.content for u in api.list(project, security=wb).items]
        personal = api.search(
            "evidence conclusion", Context(extensions={"personal": {}}), security=wb,
        )
        assert [hit.item.unit_id for hit in personal.items] == [evidence.id]

        # Revise the evidence: its digest changes, so the conclusion's dependency is stale.
        from jiuwen_memory.api import MemoryPatch

        api.update(
            evidence.id, project, MemoryPatch(content="evidence v2"), security=wb,
        )
        with pytest.raises(Exception):
            api.get(conclusion.id, project, security=wb)
        assert "conclusion" not in [u.content for u in api.list(project, security=wb).items]
    finally:
        runtime.close()


def test_view_path_honours_caller_filters(tmp_path):
    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    try:
        api.continuity_task(project, TaskRequest("create", "create"), security=_security(owner))
        anchor = api.add(
            "payment timeout", project, security=_security(owner), tags=["billing"],
        )[0]
        result = api.search(
            "", Context(project), security=_security(owner),
            anchor=MemoryRef.of(anchor), duty="testing",
            filters={"tags": {"eq": "security"}},
        )
        ids = [item.unit_id for item in result.items]
        assert anchor.id not in ids, "filtered-out anchor must not leak through the view path"
    finally:
        runtime.close()


def test_add_with_continuity_forwards_user_metadata_and_rejects_infer(tmp_path):
    from jiuwen_memory.api import ValidationError as ApiValidationError

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        units = api.add(
            "with metadata", project, security=wb,
            continuity=ContinuityWrite(task["task_id"], binding, "m-1"),
            user_metadata={"origin": "ticket"}, tags=["duty:testing"],
        )
        assert units[0].user_metadata["origin"] == "ticket"
        assert units[0].tags and "duty:testing" in units[0].tags
        with pytest.raises(ApiValidationError):
            api.add(
                "bad", project, security=wb,
                continuity=ContinuityWrite(task["task_id"], binding, "m-2"),
                system_metadata={"infer": "true"},
            )
    finally:
        runtime.close()


def _continuity_only_runtime(tmp_path):
    """Minimal continuity-mode runtime: no graph store / role_view / relation keys."""
    from jiuwen_memory.config import Config

    config = Config.from_dict(
        {
            "engine": {
                "default": {
                    "target": "cloud",
                    "params": dict.fromkeys(
                        ("ingestor", "retriever", "evolver", "index_builder",
                         "classifier", "scheduler", "policy"),
                        "default",
                    ),
                }
            },
            "authorizer": {
                "default": {"target": "space_aware", "params": {"delegate": "standard"}},
                "standard": {
                    "target": "standard",
                    "params": {"grant_store": "default", "delegation_store": "default"},
                },
            },
            "kv_store": {
                "default": {
                    "target": "sqlite",
                    "params": {"db_path": str(tmp_path / "mem.db"), "fixed_path": True},
                },
                "registry": {
                    "target": "sqlite",
                    "params": {"db_path": str(tmp_path / "registry.db"), "fixed_path": True},
                },
            },
            "continuity": {
                "default": {
                    "target": "local",
                    "params": {
                        "mode": "continuity",
                        "single_writer": True,
                        "registry_store": "registry",
                    },
                }
            },
            "globals": {
                "continuity_connectors": {
                    "workbuddy": {
                        "actor": {
                            "org": "demo", "space": "", "user": "workbuddy",
                            "agent": "", "session": "",
                        },
                        "projects": ["role-project"],
                        "enabled": True,
                    }
                }
            },
            "permission": {
                "default": {
                    "target": "sqlite",
                    "params": {"db_path": str(tmp_path / "permissions.db")},
                }
            },
        }
    )
    return assemble_runtime(config=config)


def test_continuity_mode_search_restores_task_background(tmp_path):
    runtime = _continuity_only_runtime(tmp_path)
    api = runtime.api
    project, owner = Scope(org="demo", space="role-project"), Scope(org="demo", user="owner")
    wb = Scope(org="demo", user="workbuddy")
    try:
        api.create_space(
            SpaceSpec(org="demo", space="role-project", owner=owner),
            security=_security(owner, Role.ADMIN),
        )
        api.add_space_member(
            "demo", "role-project", SpaceMember(scope=wb), security=_security(owner),
        )
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        api.add(
            "background fact", project, security=_security(wb),
            continuity=ContinuityWrite(task["task_id"], binding, "bg-1"),
        )
        result = api.search(
            "", Context(project), security=_security(owner), task_id=task["task_id"],
        )
        assert "background fact" in [item.content for item in result.items]
        assert result.view_meta["mode"] == "continuity"
        # 只给 task_id、不要求职责时不需要关系扩展，因此不应声明该缺口。
        assert not any(g["code"] == "relation_expansion_disabled" for g in result.gaps)
        styled = api.search(
            "", Context(project), security=_security(owner),
            task_id=task["task_id"], duty="diagnosis",
        )
        assert any(g["code"] == "relation_expansion_disabled" for g in styled.gaps)
    finally:
        runtime.close()


def test_batch_continuity_propagates_relocation_in_progress(tmp_path, monkeypatch):
    """搬迁中是可重试故障，batch_add 必须上抛，不能按单条 rejected 吞掉。"""
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])

        def boom(*args, **kwargs):
            raise RelocationInProgressError("u-1")

        monkeypatch.setattr(api._continuity, "record_batch", boom)
        with pytest.raises(RelocationInProgressError):
            api.batch_add(
                [
                    BatchWriteItem(
                        "body",
                        project,
                        continuity=ContinuityWrite(task["task_id"], binding, "b-1"),
                    )
                ],
                project,
                security=wb,
            )
    finally:
        runtime.close()


def test_batch_continuity_stops_after_failure_when_continue_on_error_is_false(tmp_path):
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        result = api.batch_add(
            [
                BatchWriteItem("bad", project,
                               continuity=ContinuityWrite(task["task_id"], "missing", "b-1")),
                BatchWriteItem("good", project,
                               continuity=ContinuityWrite(task["task_id"], binding, "b-2")),
            ],
            project, security=wb, continue_on_error=False,
        )
        by_index = {outcome.index: outcome for outcome in result.outcomes}
        assert by_index[0].error_type
        assert by_index[1].error_type == "Skipped"
        assert by_index[1].units == []
        assert "good" not in [u.content for u in api.list(project, security=wb).items]
    finally:
        runtime.close()


def test_batch_mixes_ordinary_and_continuity_in_input_order(tmp_path, monkeypatch):
    """Side effects follow input order across the two batch paths."""
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])

        trace: list[str] = []
        inside_continuity = [False]
        original_aligned = api._commands.batch_write_aligned
        original_batch = api._continuity_batch

        async def spy_aligned(*args, **kwargs):
            # 接续项的正文批写走同一命令端口，不算一次独立的普通项批次。
            if not inside_continuity[0]:
                trace.append("ordinary")
            return await original_aligned(*args, **kwargs)

        def spy_batch(entries, **kwargs):
            trace.append("continuity")
            inside_continuity[0] = True
            try:
                return original_batch(entries, **kwargs)
            finally:
                inside_continuity[0] = False

        # White-box fixture/fault injection; do not expose a production test API.
        # pylint: disable-next=protected-access
        api._commands.batch_write_aligned = spy_aligned
        api._continuity_batch = spy_batch
        try:
            api.batch_add(
                [
                    BatchWriteItem("first ordinary", project),
                    BatchWriteItem(
                        "then continuity", project,
                        continuity=ContinuityWrite(task["task_id"], binding, "order-1"),
                    ),
                    BatchWriteItem("last ordinary", project),
                ],
                project, security=wb,
            )
        finally:
            api._commands.batch_write_aligned = original_aligned
            api._continuity_batch = original_batch
        # 顺序是被测性质：普通项先落、接续批随后、最后一个普通项最后。接续批的正文写入
        # 复用同一命令端口，会在其后追加 ordinary 记录，故只断言前三个与批次数。
        assert trace[:3] == ["ordinary", "continuity", "ordinary"], trace
        assert trace.count("continuity") == 1, trace
    finally:
        runtime.close()


def test_batch_keeps_every_index_when_a_middle_item_fails(tmp_path):
    """A mid-batch failure must still return one outcome per input index."""
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        result = api.batch_add(
            [
                BatchWriteItem("ok ordinary", project),
                BatchWriteItem("bad ordinary", project,
                               system_metadata={"continuity_event": "fake"}),
                BatchWriteItem(
                    "later continuity", project,
                    continuity=ContinuityWrite(task["task_id"], binding, "order-3"),
                ),
            ],
            project, security=wb, continue_on_error=False,
        )
        by_index = {outcome.index: outcome for outcome in result.outcomes}
        assert sorted(by_index) == [0, 1, 2]
        assert not by_index[0].error
        assert by_index[1].error_type == "ValidationError"
        assert by_index[2].error_type == "Skipped"
        assert "ok ordinary" in [
            unit.content for unit in api.list(project, security=wb).items
        ]
        assert "later continuity" not in [
            unit.content for unit in api.list(project, security=wb).items
        ]
    finally:
        runtime.close()


def test_relation_revision_requires_submitter_or_governance(tmp_path):
    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        a = api.add("payment timeout", project, security=_security(owner))[0]
        b = api.add("a test method", project, security=_security(owner))[0]
        relation = RelationRecord(
            "r", MemoryRef.of(b), MemoryRef.of(a), "verification_method_for",
            status="confirmed", evidence_refs=[MemoryRef.of(b)],
        )
        api.continuity_relation(project, relation, 0, security=_security(owner))
        head = api._role_service(project).relation_head(project, "r")
        assert head.get("connector") == "", "project-owner submissions carry no connector"
        # A legacy head without a connector is governance-only, even for the endpoints owner.
        revised = RelationRecord(
            "r", MemoryRef.of(b), MemoryRef.of(a), "verification_method_for",
            status="confirmed", evidence_refs=[MemoryRef.of(b)], revision=2,
        )
        with pytest.raises(PermissionDeniedError):
            api.continuity_relation(project, revised, 1, security=_security(actors["workbuddy"]))
    finally:
        runtime.close()


def test_relation_with_unavailable_connector_is_unresolvable(tmp_path):
    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    try:
        a = api.add("cause", project, security=_security(owner))[0]
        b = api.add("effect", project, security=_security(owner))[0]
        relation = RelationRecord(
            "r2", MemoryRef.of(b), MemoryRef.of(a), "supports",
            status="confirmed", evidence_refs=[MemoryRef.of(b)],
        )
        api.continuity_relation(project, relation, 0, security=_security(owner))
        service = api._role_service(project)
        head = service.relation_head(project, "r2")
        head["connector"] = "workbuddy"
        service.repository.save(project, "relations", "r2", head)
        assert service.resolve_edge(project, "r2", lambda ref: None).relation_id == "r2"

        # Disabling the submitting connector makes the relation unusable, indistinguishably
        # from a missing relation (D3). The gate reads the injected connector config.
        service.connectors["workbuddy"]["enabled"] = False
        with pytest.raises(Exception):
            service.resolve_edge(project, "r2", lambda ref: None)
        coverage = api.continuity_recover(project, security=_security(owner))
        assert "reference_unavailable" in (coverage.get("gaps") or [])
    finally:
        runtime.close()


def test_continuity_batch_writes_bodies_and_index_in_one_call(tmp_path):
    """性能护栏：一次 batch_add 里的接续项只触发一次正文批写与一次索引构建。"""
    from jiuwen_memory.api import BatchWriteItem
    from jiuwen_memory.control.types import BatchWriteOutcome, BatchWriteResult

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])

        body_calls: list[int] = []
        index_calls: list[int] = []
        original_write = api._commands.batch_write
        builder = api._queries._engine._index
        original_build = builder.build
        original_grouped = builder.build_grouped

        async def counting_write(items, **kwargs):
            body_calls.append(len(items))
            return await original_write(items, **kwargs)

        def counting_build(units, **kwargs):
            index_calls.append(len(units))
            return original_build(units, **kwargs)

        def counting_build_grouped(units, **kwargs):
            index_calls.append(len(units))
            return original_grouped(units, **kwargs)

        # White-box fixture/fault injection; do not expose a production test API.
        # pylint: disable-next=protected-access
        api._commands.batch_write = counting_write
        builder.build = counting_build
        builder.build_grouped = counting_build_grouped
        try:
            result = api.batch_add(
                [
                    BatchWriteItem(
                        f"body {index}", project,
                        continuity=ContinuityWrite(task["task_id"], binding, f"perf-{index}"),
                    )
                    for index in range(4)
                ],
                project, security=wb,
            )
        finally:
            api._commands.batch_write = original_write
            builder.build = original_build
            builder.build_grouped = original_grouped
        assert all(outcome.continuity_status == "committed" for outcome in result.outcomes)
        # 正文只经命令端口调用一次，且这一次携带全部条目（不退回逐条 write）。
        assert body_calls == [4], f"expected one batched body write, got {body_calls}"
        # 引擎按条目建索引（既有行为），护栏是「每个条目恰好一次、没有重复建」。
        assert sum(index_calls) == 4 and len(index_calls) <= 4, index_calls
        assert isinstance(result, BatchWriteResult) and all(
            isinstance(outcome, BatchWriteOutcome) for outcome in result.outcomes
        )
    finally:
        runtime.close()


def test_batch_and_single_continuity_writes_match_on_marks_source_ref_and_audit(tmp_path):
    """批量导入与单条 add 写出的条目必须在作者标记、source_ref、审计上完全一致。"""
    from jiuwen_memory.api import BatchWriteItem
    from jiuwen_memory.common.security import principal

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])

        single = api.add(
            "single body", project, security=wb,
            continuity=ContinuityWrite(
                task["task_id"], binding, "parity-1", source_locator="jira:PARITY-1"
            ),
        )[0]
        batched = api.batch_add(
            [
                BatchWriteItem(
                    "batch body", project,
                    continuity=ContinuityWrite(
                        task["task_id"], binding, "parity-2", source_locator="jira:PARITY-2"
                    ),
                )
            ],
            project, security=wb,
        ).outcomes[0].units[0]

        for unit in (single, batched):
            assert principal.AUTHOR_PRINCIPAL in unit.system_metadata, unit.system_metadata
            assert principal.AUTHOR_AGENT in unit.system_metadata, unit.system_metadata
        assert single.system_metadata[principal.AUTHOR_PRINCIPAL] == (
            batched.system_metadata[principal.AUTHOR_PRINCIPAL]
        )
        # source_locator → MemoryUnit.source_ref 在两条路径上都生效。
        assert single.source_ref == "jira:PARITY-1"
        assert batched.source_ref == "jira:PARITY-2"
        # 审计：两条路径都留下 add 记录。
        events = api.audit({}, security=_security(owner, Role.ROOT), limit=200)
        actions = [getattr(entry, "action", "") for entry in events]
        assert actions.count("add") >= 2, actions
    finally:
        runtime.close()


def test_derived_output_does_not_inherit_source_event_time(tmp_path):
    """角色记忆 F11 4.2：派生输出是按构建时刻生成的新记忆，不继承来源的发生时间。"""
    from unittest.mock import Mock

    from jiuwen_memory.common.type_def import MemoryUnit, Segment

    marker = datetime.fromisoformat("2001-01-01T00:00:00+08:00")
    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    try:
        actor = Scope(**config["globals"]["continuity_connectors"]["workbuddy"]["actor"])
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "bind", task["task_id"], 1, connector_id="workbuddy",
                        context_id="session"),
            security=_security(owner),
        )
        extractor = Mock()
        extractor.extract.return_value = [
            MemoryUnit(id="proposed", scope=project, segments=[Segment(content="derived fact")])
        ]
        # White-box fixture/fault injection; do not expose a production test API.
        # pylint: disable-next=protected-access
        api._continuity.derivation_extractor = extractor
        # pylint: disable-next=protected-access
        api._continuity.derivation_version = "test/1"
        source = api.add(
            "source event", project, security=_security(actor),
            continuity=ContinuityWrite(
                task["task_id"], bound["task"]["bindings"][0]["binding_id"], "event"
            ),
            event_time=marker,
        )[0]
        assert source.temporal.t_event == marker, "原始事件必须继承事件时间"
        derived_units = [
            unit
            for unit in api.list(project, security=_security(actor), limit=50).items
            if unit.system_metadata.get("continuity_output")
        ]
        assert derived_units, "派生输出应当存在"
        assert all(
            unit.temporal.t_event is None for unit in derived_units
        ), [(unit.content, unit.temporal.t_event) for unit in derived_units]
    finally:
        runtime.close()


def test_continuity_view_reports_truncation_gap(tmp_path):
    runtime = _continuity_only_runtime(tmp_path)
    api = runtime.api
    project, owner = Scope(org="demo", space="role-project"), Scope(org="demo", user="owner")
    wb = Scope(org="demo", user="workbuddy")
    try:
        api.create_space(
            SpaceSpec(org="demo", space="role-project", owner=owner),
            security=_security(owner, Role.ADMIN),
        )
        api.add_space_member("demo", "role-project", SpaceMember(scope=wb),
                             security=_security(owner))
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        for index in range(2):
            api.add(
                f"background {index}", project, security=_security(wb),
                continuity=ContinuityWrite(task["task_id"], binding, f"bg-{index}"),
            )
        result = api.search(
            "", Context(project), security=_security(owner),
            task_id=task["task_id"], top_k=1,
        )
        assert len(result.items) == 1
        # 背景排在语义候选之前：截断保留的是背景，不是候选。
        assert result.items[0].view["discovery"] == "background"
        assert any(g["code"] == "budget_exhausted" for g in result.gaps), result.gaps
    finally:
        runtime.close()


def test_batch_continuity_uses_resolved_scope_when_items_carry_none(tmp_path):
    """调用方只给批次 Scope 时，回执仍须用解析后的落点，不能在写入后崩在 None 上。"""
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        result = api.batch_add(
            [
                BatchWriteItem("no scope 1", continuity=ContinuityWrite(
                    task["task_id"], binding, "ns-1")),
                BatchWriteItem("no scope 2", continuity=ContinuityWrite(
                    task["task_id"], binding, "ns-2")),
            ],
            project, security=wb,
        )
        assert [outcome.continuity_status for outcome in result.outcomes] == [
            "committed", "committed"
        ]
        assert all(outcome.operation_id for outcome in result.outcomes)
        assert all(outcome.units for outcome in result.outcomes)
        assert sorted(
            unit.content for unit in api.list(project, security=wb).items
        ) == ["no scope 1", "no scope 2"]
    finally:
        runtime.close()


_S11_ANNOTATION_KEYS = {
    "kind", "status", "discovery", "required", "classification_confidence",
    "evidence_refs", "conditions", "duty_ids", "valid_duties", "common", "path_ids",
}
_S11_KINDS = {
    "observation", "statement", "inference", "suggestion", "decision",
    "experience", "open_issue", "risk",
}


def test_role_view_annotations_follow_s11(tmp_path):
    """D6/S11：角色档报 mode 与版本；标注是完整 S11 字段，取构建器算出的真实值。"""
    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    try:
        problem = api.add("payment timeout", project, security=_security(owner))[0]
        method = api.add("replay the batch with size 20", project, security=_security(owner))[0]
        api.continuity_relation(
            project,
            RelationRecord(
                "r-test", MemoryRef.of(method), MemoryRef.of(problem),
                "verification_method_for", status="confirmed",
                evidence_refs=[MemoryRef.of(method)],
            ),
            0,
            security=_security(owner),
        )
        result = api.search(
            "", Context(project), security=_security(owner),
            anchor=MemoryRef.of(problem), duty="testing",
        )
        assert result.view_meta["mode"] == "role"
        assert result.view_meta["schema_version"] == "role-view/2"
        by_id = {item.unit_id: item.view for item in result.items}
        for view in by_id.values():
            assert set(view) == _S11_ANNOTATION_KEYS, view
            assert view["kind"] in _S11_KINDS, view
        assert by_id[problem.id]["discovery"] == "anchor"
        assert by_id[problem.id]["required"] is True
        assert by_id[method.id]["discovery"] == "relation"
        assert by_id[method.id]["required"] is False, "relation endpoints are not required premises"
        path_ids = {path["path_id"] for path in result.paths}
        assert by_id[method.id]["path_ids"], "a relation item must point at its path"
        assert set(by_id[method.id]["path_ids"]) <= path_ids, (by_id[method.id], path_ids)
        assert [item.unit_id for item in result.items][0] == problem.id, "anchor sorts first"
    finally:
        runtime.close()


def test_continuity_anchor_unreadable_reports_gap(tmp_path):
    """读不到 anchor 时要报缺口：否则调用方分不清「没有」和「读不到」。"""
    from jiuwen_memory.api import MemoryRef as Ref

    runtime = _continuity_only_runtime(tmp_path)
    api = runtime.api
    project, owner = Scope(org="demo", space="role-project"), Scope(org="demo", user="owner")
    try:
        api.create_space(
            SpaceSpec(org="demo", space="role-project", owner=owner),
            security=_security(owner, Role.ADMIN),
        )
        missing = Ref(scope=project, unit_id="does-not-exist", content_digest="0" * 64)
        result = api.search(
            "", Context(project), security=_security(owner), anchor=missing,
        )
        assert any(g["code"] == "reference_unavailable" for g in result.gaps), result.gaps
    finally:
        runtime.close()


def test_general_duty_list_does_not_report_expansion_gap(tmp_path):
    runtime = _continuity_only_runtime(tmp_path)
    api = runtime.api
    project, owner = Scope(org="demo", space="role-project"), Scope(org="demo", user="owner")
    try:
        api.create_space(
            SpaceSpec(org="demo", space="role-project", owner=owner),
            security=_security(owner, Role.ADMIN),
        )
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        result = api.search(
            "", Context(project), security=_security(owner),
            task_id=task["task_id"], duty=["general"],
        )
        assert not any(
            g["code"] == "relation_expansion_disabled" for g in result.gaps
        ), result.gaps
    finally:
        runtime.close()


def test_public_batch_item_cannot_forge_source_ref(tmp_path):
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    try:
        result = api.batch_add(
            [BatchWriteItem("forged", project, source_ref="jira:FAKE")],
            project, security=_security(owner),
        )
        outcome = result.outcomes[0]
        assert outcome.error_type == "ValidationError"
        assert "source_ref" in outcome.error
        contents = [
            unit.content for unit in api.list(project, security=_security(owner)).items
        ]
        assert contents[:1] == [] or "forged" not in contents
    finally:
        runtime.close()


def test_batch_continuity_writes_valid_items_before_the_failing_one(tmp_path):
    """[good, bad] + continue_on_error=False：好项必须写入且拿得到结果，不能整批丢。"""
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        result = api.batch_add(
            [
                BatchWriteItem("good first", project,
                               continuity=ContinuityWrite(task["task_id"], binding, "g-1")),
                BatchWriteItem("bad second", project,
                               continuity=ContinuityWrite(task["task_id"], "missing", "b-1")),
                BatchWriteItem("never third", project,
                               continuity=ContinuityWrite(task["task_id"], binding, "g-2")),
            ],
            project, security=wb, continue_on_error=False,
        )
        by_index = {outcome.index: outcome for outcome in result.outcomes}
        assert sorted(by_index) == [0, 1, 2]
        assert not by_index[0].error, by_index[0].error
        assert by_index[0].units, "失败项之前的合法项必须真正写入"
        assert by_index[1].error
        assert by_index[2].error_type == "Skipped"
        assert "good first" in [
            unit.content for unit in api.list(project, security=wb).items
        ]
        assert "never third" not in [
            unit.content for unit in api.list(project, security=wb).items
        ]
    finally:
        runtime.close()


def test_batch_continuity_keeps_input_order_across_interleaved_scopes(tmp_path):
    """交错 scope 时按输入顺序逐段写入：不能乱序，也不能留下没有结果的下标。"""
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    admin = _security(owner, Role.ADMIN)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    other = Scope(org="demo", space="other-project")
    try:
        # 第二个项目：把 connector 的 projects 扩上它（连接配置在装配期已拷贝进来）。
        api._continuity_connectors["workbuddy"]["projects"].append("other-project")
        api.create_space(SpaceSpec(org="demo", space="other-project", owner=owner),
                         security=admin)
        for value in config["globals"]["continuity_connectors"].values():
            api.add_space_member("demo", "other-project",
                                 SpaceMember(scope=Scope(**value["actor"])), security=admin)
        tasks, bindings = {}, {}
        for label, scope in (("a", project), ("b", other)):
            task = api.continuity_task(
                scope, TaskRequest("create", f"create-{label}"), security=admin
            )
            bound = api.continuity_task(
                scope,
                TaskRequest("bind", f"bind-{label}", task["task_id"], task["revision"],
                            connector_id="workbuddy", context_id="s"),
                security=admin,
            )
            tasks[label] = task["task_id"]
            bindings[label] = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        result = api.batch_add(
            [
                BatchWriteItem("a0", project, continuity=ContinuityWrite(
                    tasks["a"], bindings["a"], "a-0")),
                BatchWriteItem("b1", other, continuity=ContinuityWrite(
                    tasks["b"], bindings["b"], "b-1")),
                BatchWriteItem("a2", project, continuity=ContinuityWrite(
                    tasks["a"], bindings["a"], "a-2")),
            ],
            security=wb,
        )
        assert sorted(outcome.index for outcome in result.outcomes) == [0, 1, 2]
        assert all(not outcome.error for outcome in result.outcomes), [
            (outcome.index, outcome.error) for outcome in result.outcomes
        ]
        assert [unit.content for unit in result.outcomes[0].units] == ["a0"]
        assert [unit.content for unit in result.outcomes[1].units] == ["b1"]
        assert [unit.content for unit in result.outcomes[2].units] == ["a2"]
    finally:
        runtime.close()


def test_batch_continuity_retry_pairs_each_body_with_its_own_event(tmp_path):
    """中断后重试：只重写新事件，但元数据/时间/来源必须按事件身份配对。

    重试时 ``write_batch`` 只收到“还没有回执”的事件，条数少于这一段的总条目；
    按位置配对会把已在库的事件的元数据写到新事件上（且正文已落盘、不会再纠正）。
    """
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])

        def item(content, event_id, *, when, duty, locator):
            return BatchWriteItem(
                content, project,
                continuity=ContinuityWrite(
                    task["task_id"], binding, event_id, source_locator=locator
                ),
                tags=[f"duty:{duty}"],
                event_time=datetime.fromisoformat(when),
            )

        # 第一次只写 e0；第二次重试 e0 并追加 e1（导入中断后重试的真实形态）。
        first = api.batch_add([item("body e0", "e-0", when="2020-01-01T00:00:00+08:00",
                                    duty="d0", locator="loc:0")], project, security=wb)
        assert first.outcomes[0].continuity_status == "committed"
        second = api.batch_add(
            [
                item("body e0", "e-0", when="2020-01-01T00:00:00+08:00",
                     duty="d0", locator="loc:0"),
                item("body e1", "e-1", when="2020-01-20T00:00:00+08:00",
                     duty="d1", locator="loc:1"),
            ],
            project, security=wb,
        )
        assert [outcome.continuity_status for outcome in second.outcomes] == [
            "committed", "committed"
        ]
        fresh = second.outcomes[1].units[0]
        assert fresh.content == "body e1"
        assert fresh.temporal.t_event == datetime.fromisoformat("2020-01-20T00:00:00+08:00")
        assert "duty:d1" in (fresh.tags or []), fresh.tags
        assert fresh.source_ref == "loc:1", fresh.source_ref
    finally:
        runtime.close()


def test_batch_continuity_runs_derivation_when_extractor_configured(tmp_path):
    """配了抽取器时批量接续也要派生：不能报 query_output 缺失，也不能静默 partial。"""
    from unittest.mock import Mock

    from jiuwen_memory.api import BatchWriteItem
    from jiuwen_memory.common.type_def import MemoryUnit, Segment

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        extractor = Mock()
        extractor.extract.return_value = [
            MemoryUnit(id="proposed", scope=project,
                       segments=[Segment(content="batch derived fact")])
        ]
        # White-box fixture/fault injection; do not expose a production test API.
        api._continuity.derivation_extractor = extractor
        api._continuity.derivation_version = "test/1"
        wb = _security(actors["workbuddy"])
        result = api.batch_add(
            [
                BatchWriteItem(
                    "batch source", project,
                    continuity=ContinuityWrite(
                        task["task_id"], binding, "d-1", source_locator="jira:DERIVE-1"
                    ),
                    event_time=datetime.fromisoformat("2020-03-04T00:00:00+08:00"),
                )
            ],
            project, security=wb,
        )
        outcome = result.outcomes[0]
        assert outcome.continuity_status == "committed", outcome.error
        service = api._role_service(project)
        receipt = service.repository.get(project, "events", outcome.operation_id)
        assert receipt["derivation_status"] != "partial", receipt.get("derivation_status")
        assert receipt.get("derived"), "配置了抽取器就必须有派生产出"
        derived = [
            unit
            for unit in api.list(project, security=wb, limit=20).items
            if unit.system_metadata.get("continuity_output")
        ]
        assert any(unit.content == "batch derived fact" for unit in derived), [
            unit.content for unit in derived
        ]
        # 派生输出不继承源事件的发生时间。
        produced = [unit for unit in derived if unit.content == "batch derived fact"]
        assert produced[0].temporal.t_event is None
        # 只有发生时间不继承：来源位置和单条路径一样保留，派生记忆才能追溯到原始位置。
        assert produced[0].source_ref == "jira:DERIVE-1", produced[0].source_ref
        # 派生记忆是一条独立写入，审计里必须有它自己的 add 记录（目标是 output_key）。
        output_key = produced[0].system_metadata["continuity_output"]
        audited = api.audit({}, security=_security(owner, Role.ROOT), limit=200)
        assert any(
            event.action == "add" and event.target_id == output_key for event in audited
        ), "派生写入缺少 add 审计"
    finally:
        runtime.close()


def test_batch_continuity_conflict_is_per_item_when_continue_on_error(tmp_path):
    """同批里有一条事件 ID 复用但内容变了：只拒绝它，同批好项照常写入。"""
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        when = datetime.fromisoformat("2020-01-01T00:00:00+08:00")

        def item(content, event_id):
            return BatchWriteItem(
                content, project,
                continuity=ContinuityWrite(task["task_id"], binding, event_id),
                event_time=when,
            )

        api.batch_add([item("c-1 original", "c-1")], project, security=wb)
        result = api.batch_add(
            [item("c-1 changed", "c-1"), item("c-2 fresh", "c-2")],
            project, security=wb, continue_on_error=True,
        )
        by_index = {outcome.index: outcome for outcome in result.outcomes}
        assert by_index[0].error_type == "ConflictError", by_index[0]
        assert by_index[0].continuity_status == "rejected", by_index[0]
        assert by_index[0].operation_id, "拒绝项必须带事件键"
        assert by_index[1].continuity_status == "committed"
        contents = [unit.content for unit in api.list(project, security=wb, limit=20).items]
        assert "c-2 fresh" in contents, contents
    finally:
        runtime.close()


def test_batch_continuity_strict_conflict_keeps_prefix_and_skips_rest(tmp_path):
    """continue_on_error=False：失败项之前的项已写入，之后的项标 Skipped 而不是复制冲突。"""
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        when = datetime.fromisoformat("2020-01-01T00:00:00+08:00")

        def item(content, event_id):
            return BatchWriteItem(
                content, project,
                continuity=ContinuityWrite(task["task_id"], binding, event_id),
                event_time=when,
            )

        api.batch_add([item("c-1 original", "c-1")], project, security=wb)
        result = api.batch_add(
            [item("c-4 good", "c-4"), item("c-1 changed", "c-1"), item("c-5 good", "c-5")],
            project, security=wb, continue_on_error=False,
        )
        by_index = {outcome.index: outcome for outcome in result.outcomes}
        assert sorted(by_index) == [0, 1, 2]
        assert not by_index[0].error, by_index[0].error
        assert by_index[1].error_type == "ConflictError"
        assert by_index[1].continuity_status == "rejected", by_index[1]
        assert by_index[1].operation_id, "拒绝项必须带事件键"
        assert by_index[2].error_type == "Skipped"
        # 跳过项没执行：留空串，不冒充 rejected。
        assert by_index[2].continuity_status == "", by_index[2]
        contents = [unit.content for unit in api.list(project, security=wb, limit=20).items]
        assert "c-4 good" in contents
        assert "c-5 good" not in contents
    finally:
        runtime.close()


def test_batch_continuity_missing_evidence_ref_is_per_item(tmp_path):
    """证据引用指向不存在的记忆时只拒绝该项，同批好项照常写入。"""
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        when = datetime.fromisoformat("2020-01-01T00:00:00+08:00")
        missing = MemoryRef(project, "no-such-unit", "0" * 64)
        result = api.batch_add(
            [
                BatchWriteItem(
                    "bad ref", project,
                    continuity=ContinuityWrite(
                        task["task_id"], binding, "b-1", evidence_refs=[missing]
                    ),
                    event_time=when,
                ),
                BatchWriteItem(
                    "good neighbour", project,
                    continuity=ContinuityWrite(task["task_id"], binding, "g-1"),
                    event_time=when,
                ),
            ],
            project, security=wb, continue_on_error=True,
        )
        by_index = {outcome.index: outcome for outcome in result.outcomes}
        assert by_index[0].error_type == "NotFoundError", by_index[0]
        assert by_index[0].continuity_status == "rejected", by_index[0]
        assert by_index[0].operation_id, "拒绝项必须带事件键"
        assert by_index[1].continuity_status == "committed"
        contents = [unit.content for unit in api.list(project, security=wb, limit=20).items]
        assert "good neighbour" in contents, contents
    finally:
        runtime.close()


def test_replay_after_body_forgotten_rejects_only_that_item(tmp_path):
    """回执还在、正文已遗忘：该项 rejected，同批新事件照常提交（continue_on_error=True）。"""
    from jiuwen_memory.api import BatchWriteItem, MemoryPatch

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        when = datetime.fromisoformat("2020-01-01T00:00:00+08:00")

        def item(content, event_id):
            return BatchWriteItem(
                content, project,
                continuity=ContinuityWrite(task["task_id"], binding, event_id),
                event_time=when,
            )

        first = api.batch_add([item("c-1 body", "c-1")], project, security=wb)
        unit = first.outcomes[0].units[0]
        # SUPERSEDE 让旧版本失活：回执里的引用仍在，但正文已不是 active。
        api.update(unit.id, project, MemoryPatch(content="c-1 revised"), security=wb)

        result = api.batch_add(
            [item("c-1 body", "c-1"), item("c-3 body", "c-3")],
            project, security=wb, continue_on_error=True,
        )
        by_index = {outcome.index: outcome for outcome in result.outcomes}
        assert by_index[0].continuity_status == "rejected", by_index[0]
        assert by_index[0].error_type == "ConflictError", by_index[0]
        assert by_index[0].operation_id, "拒绝项必须带事件键"
        assert by_index[1].continuity_status == "committed", by_index[1]
        contents = [unit.content for unit in api.list(project, security=wb, limit=20).items]
        assert "c-3 body" in contents, contents
    finally:
        runtime.close()


def test_unauthorized_continuity_item_is_rejected_without_key(tmp_path):
    """无写权限的接续项：rejected 但不回填事件键（避免泄露绑定是否存在），下一项 Skipped。"""
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        when = datetime.fromisoformat("2020-01-01T00:00:00+08:00")
        # 撤掉写权限：任务与绑定仍在同一项目，事件键算得出来，鉴权在写入前拒绝。
        api.remove_space_member(
            "demo", "role-project", actors["workbuddy"],
            security=_security(owner, Role.ADMIN),
        )

        def item(content, event_id):
            return BatchWriteItem(
                content, project,
                continuity=ContinuityWrite(task["task_id"], binding, event_id),
                event_time=when,
            )

        result = api.batch_add(
            [item("no permission", "p-1"), item("after failure", "p-2")],
            project, security=wb, continue_on_error=False,
        )
        by_index = {outcome.index: outcome for outcome in result.outcomes}
        assert by_index[0].continuity_status == "rejected", by_index[0]
        assert by_index[0].error_type == "PermissionDeniedError", by_index[0]
        # 无权写入时不回填事件键：有键/无键的差异会暴露绑定是否存在。
        assert by_index[0].operation_id == "", by_index[0]
        assert by_index[1].continuity_status == "", by_index[1]
        assert by_index[1].error_type == "Skipped", by_index[1]
    finally:
        runtime.close()


def test_validated_continuity_item_rejection_carries_event_key(tmp_path):
    """连接校验通过的项：幂等键不一致时拒绝结果要带回正确的事件键。"""
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        when = datetime.fromisoformat("2020-01-01T00:00:00+08:00")
        result = api.batch_add(
            [
                BatchWriteItem(
                    "bad idempotency", project,
                    continuity=ContinuityWrite(task["task_id"], binding, "k-1"),
                    idempotency_key="not-the-event-key",
                    event_time=when,
                ),
                BatchWriteItem(
                    "conflicting metadata", project,
                    continuity=ContinuityWrite(task["task_id"], binding, "k-2"),
                    system_metadata={"infer": "yes"},
                    event_time=when,
                ),
            ],
            project, security=wb, continue_on_error=True,
        )
        by_index = {outcome.index: outcome for outcome in result.outcomes}
        for index in (0, 1):
            assert by_index[index].continuity_status == "rejected", by_index[index]
            assert by_index[index].operation_id, by_index[index]
    finally:
        runtime.close()


def test_failed_continuity_items_report_rejected_status(tmp_path):
    """带 continuity 的失败项必须落四态之一；空串只留给没有接续的项（S02/S11）。"""
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        result = api.batch_add(
            [
                BatchWriteItem(
                    "bad binding", project,
                    continuity=ContinuityWrite(task["task_id"], "no-such-binding", "x-1"),
                ),
                BatchWriteItem(
                    "bad idempotency", project,
                    continuity=ContinuityWrite(task["task_id"], binding, "x-2"),
                    idempotency_key="wrong-key",
                ),
                BatchWriteItem("plain failure", project,
                               system_metadata={"infer": "yes"}),
            ],
            project, security=wb, continue_on_error=True,
        )
        by_index = {outcome.index: outcome for outcome in result.outcomes}
        assert by_index[0].continuity_status == "rejected", by_index[0]
        assert by_index[1].continuity_status == "rejected", by_index[1]
        # 未带 continuity 的项仍为空串：空串的语义没有被放宽。
        assert by_index[2].continuity_status == ""
    finally:
        runtime.close()


def test_skipped_continuity_items_report_empty_status(tmp_path):
    """跳过项没有执行：continuity_status 为空，用 error_type=Skipped 表示，不冒充 rejected。"""
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        result = api.batch_add(
            [
                BatchWriteItem("good", project,
                               continuity=ContinuityWrite(task["task_id"], binding, "a-1")),
                BatchWriteItem("bad", project,
                               continuity=ContinuityWrite(
                                   task["task_id"], "no-such-binding", "a-2")),
                BatchWriteItem("never", project,
                               continuity=ContinuityWrite(task["task_id"], binding, "a-3")),
            ],
            project, security=wb, continue_on_error=False,
        )
        by_index = {outcome.index: outcome for outcome in result.outcomes}
        assert by_index[0].continuity_status == "committed"
        assert by_index[1].continuity_status == "rejected"
        assert by_index[2].continuity_status == "", by_index[2]
        assert by_index[2].error_type == "Skipped", by_index[2]
    finally:
        runtime.close()


def test_continuity_skipped_after_ordinary_precheck_failure_reports_empty_status(tmp_path):
    """普通项在预检阶段失败，后面被跳过的接续项同样是空串 + Skipped。"""
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        result = api.batch_add(
            [
                # source_ref 是接续内部写路径专用字段，公开入口传入即被预检拒绝。
                BatchWriteItem("plain reserved field", project, source_ref="loc:1"),
                BatchWriteItem("continuity after failure", project,
                               continuity=ContinuityWrite(task["task_id"], binding, "b-2")),
                BatchWriteItem("plain after failure", project),
            ],
            project, security=wb, continue_on_error=False,
        )
        by_index = {outcome.index: outcome for outcome in result.outcomes}
        assert by_index[0].error_type == "ValidationError"
        assert by_index[1].continuity_status == "", by_index[1]
        assert by_index[1].error_type == "Skipped", by_index[1]
    finally:
        runtime.close()


def test_continuity_skipped_across_ordinary_item_reports_empty_status(tmp_path):
    """失败项与后续接续项之间隔着普通项时，跳过项同样是空串 + Skipped。"""
    from jiuwen_memory.api import BatchWriteItem

    runtime, api, project, owner, ops, config = _runtime(tmp_path)
    actors = {
        name: Scope(**value["actor"])
        for name, value in config["globals"]["continuity_connectors"].items()
    }
    try:
        task = api.continuity_task(
            project, TaskRequest("create", "create"), security=_security(owner)
        )
        bound = api.continuity_task(
            project,
            TaskRequest("bind", "workbuddy", task["task_id"], task["revision"],
                        connector_id="workbuddy", context_id="s"),
            security=_security(owner),
        )
        binding = bound["task"]["bindings"][-1]["binding_id"]
        wb = _security(actors["workbuddy"])
        result = api.batch_add(
            [
                BatchWriteItem("bad binding", project,
                               continuity=ContinuityWrite(
                                   task["task_id"], "no-such-binding", "c-1")),
                BatchWriteItem("plain between", project),
                BatchWriteItem("continuity never", project,
                               continuity=ContinuityWrite(task["task_id"], binding, "c-3")),
            ],
            project, security=wb, continue_on_error=False,
        )
        by_index = {outcome.index: outcome for outcome in result.outcomes}
        assert by_index[0].continuity_status == "rejected"
        assert by_index[2].continuity_status == "", by_index[2]
        assert by_index[2].error_type == "Skipped", by_index[2]
    finally:
        runtime.close()
