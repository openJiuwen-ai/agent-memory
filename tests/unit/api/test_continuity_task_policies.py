"""D13 task-authorization policies: connection self-binding and space administration.

Both policies default to off; the local service template turns them on. The tests
cover the off state (existing deployments unchanged), the on state, and the WRITE
boundary that neither policy relaxes.
"""

from copy import deepcopy

import pytest

from jiuwen_memory.api import (
    ContinuityWrite,
    Scope,
    TaskRequest,
    assemble_runtime,
    bind_continuity_connector,
)
from jiuwen_memory.common.errors import PermissionDeniedError
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.common.security.space_roles import SpaceContentRole, SpaceGovernanceRole
from jiuwen_memory.common.security.types import Role
from jiuwen_memory.common.type_def.continuity import MemoryRef
from jiuwen_memory.config import Config
from jiuwen_memory.control.types import SpaceMember, SpaceSpec
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.unit

PROJECT = Scope(org="acme", space="project")
OWNER = Scope(org="acme", user="owner")
SWARM = Scope(org="acme", user="swarm")
HERMES = Scope(org="acme", user="hermes")
ADMIN = Scope(org="acme", user="space-admin")

CONNECTORS = {
    "jiuwenswarm": {
        "actor": {"org": "acme", "space": "", "user": "swarm", "agent": "", "session": ""},
        "projects": ["project"],
        "enabled": True,
    },
    "hermes": {
        "actor": {"org": "acme", "space": "", "user": "hermes", "agent": "", "session": ""},
        "projects": ["project"],
        "enabled": True,
    },
}


def _security(actor, role=Role.USER):
    return internal_context(ScopedAuthenticator(actor, role=role))


def _config(*, self_bind=False, admin_manage_tasks=False, connectors=None):
    return Config.from_dict(
        {
            "engine": {
                "default": {
                    "target": "cloud",
                    "params": dict.fromkeys(
                        (
                            "ingestor",
                            "retriever",
                            "evolver",
                            "index_builder",
                            "classifier",
                            "scheduler",
                            "policy",
                        ),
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
            "continuity": {
                "default": {
                    "target": "local",
                    "params": {
                        "single_writer": True,
                        "allow_ephemeral": True,
                        "mode": "continuity",
                        "self_bind": self_bind,
                        "admin_manage_tasks": admin_manage_tasks,
                    },
                }
            },
            "globals": {"continuity_connectors": CONNECTORS if connectors is None else connectors},
        }
    )


@pytest.fixture
def runtime_factory():
    runtimes = []

    def _make(**params):
        runtime = assemble_runtime(config=_config(**params))
        runtimes.append(runtime)
        return runtime

    yield _make
    for runtime in runtimes:
        runtime.close()


def _bootstrap(runtime):
    api = runtime.api
    api.create_space(
        SpaceSpec(org="acme", space="project", owner=OWNER),
        security=_security(Scope(org="acme", user="ops"), Role.ADMIN),
    )
    return api


def _member(
    api,
    scope,
    *,
    content=SpaceContentRole.CONTRIBUTOR,
    governance=SpaceGovernanceRole.NONE,
):
    api.add_space_member(
        "acme",
        "project",
        SpaceMember(scope=scope, content_role=content, governance_role=governance),
        security=_security(OWNER),
    )


def _task(api, security, *, operation="create", request_id="t-create"):
    return api.continuity_task(PROJECT, TaskRequest(operation, request_id), security=security)


def _bind(api, security, task, connector_id, *, request_id="bind", context_id="s1"):
    return api.continuity_task(
        PROJECT,
        TaskRequest(
            "bind",
            request_id,
            task["task_id"],
            task["revision"],
            connector_id=connector_id,
            context_id=context_id,
        ),
        security=security,
    )


def test_default_policy_rejects_non_owner_bind(runtime_factory):
    api = _bootstrap(runtime_factory())
    _member(api, SWARM)
    task = _task(api, _security(OWNER))
    with pytest.raises(PermissionDeniedError):
        _bind(api, _security(SWARM), task, "jiuwenswarm")


def test_self_bind_allows_own_connector(runtime_factory):
    api = _bootstrap(runtime_factory(self_bind=True))
    _member(api, SWARM)
    read_only = Scope(org="acme", user="read-only")
    _member(api, read_only, content=SpaceContentRole.VIEWER)
    task = _task(api, _security(OWNER))
    bound = _bind(api, _security(SWARM), task, "jiuwenswarm")
    assert bound["revision"] == task["revision"] + 1, "own connector self-bind not applied"
    assert any(
        b["connector_id"] == "jiuwenswarm" and b["active"]
        for b in bound["task"]["bindings"]
    ), "binding missing"
    # Self-binding never replaces the project WRITE requirement.
    with pytest.raises(PermissionDeniedError):
        _bind(api, _security(read_only), bound, "jiuwenswarm", request_id="bind-readonly")


def test_self_bind_rejects_other_connector(runtime_factory):
    api = _bootstrap(runtime_factory(self_bind=True))
    _member(api, SWARM)
    task = _task(api, _security(OWNER))
    with pytest.raises(PermissionDeniedError):
        _bind(api, _security(SWARM), task, "hermes")


def test_self_bind_uses_authenticated_installation_when_actor_has_two(runtime_factory):
    connectors = deepcopy(CONNECTORS)
    connectors["second-install"] = deepcopy(connectors["jiuwenswarm"])
    api = _bootstrap(runtime_factory(self_bind=True, connectors=connectors))
    _member(api, SWARM)
    task = _task(api, _security(OWNER))
    caller = _security(SWARM)

    with pytest.raises(PermissionDeniedError):
        _bind(api, caller, task, "jiuwenswarm")
    installed = bind_continuity_connector(caller, "jiuwenswarm")
    with pytest.raises(PermissionDeniedError):
        _bind(api, installed, task, "second-install")

    bound = _bind(api, installed, task, "jiuwenswarm")
    binding, = bound["task"]["bindings"]
    assert binding["connector_id"] == "jiuwenswarm"
    assert binding["active"] is True


def test_self_unbind_only_own_binding(runtime_factory):
    api = _bootstrap(runtime_factory(self_bind=True))
    _member(api, SWARM)
    task = _task(api, _security(OWNER))
    task = _bind(
        api, _security(OWNER), task, "jiuwenswarm", request_id="bind-swarm", context_id="s1"
    )
    task = _bind(
        api, _security(OWNER), task, "hermes", request_id="bind-hermes", context_id="s1"
    )
    bindings = {b["connector_id"]: b["binding_id"] for b in task["task"]["bindings"]}

    unbind_own = TaskRequest(
        "unbind",
        "u-own",
        task["task_id"],
        task["revision"],
        binding_id=bindings["jiuwenswarm"],
    )
    result = api.continuity_task(PROJECT, unbind_own, security=_security(SWARM))
    assert result["revision"] == unbind_own.expected_revision + 1
    foreign = TaskRequest(
        "unbind",
        "u-foreign",
        result["task_id"],
        result["revision"],
        binding_id=bindings["hermes"],
    )
    with pytest.raises(PermissionDeniedError):
        api.continuity_task(PROJECT, foreign, security=_security(SWARM))


def test_close_still_owner_only_with_self_bind(runtime_factory):
    api = _bootstrap(runtime_factory(self_bind=True))
    _member(api, SWARM)
    task = _task(api, _security(OWNER))
    with pytest.raises(PermissionDeniedError):
        api.continuity_task(
            PROJECT,
            TaskRequest("close", "c1", task["task_id"], task["revision"]),
            security=_security(SWARM),
        )


def test_owner_explicit_close_binding_is_rechecked_at_commit(runtime_factory):
    api = _bootstrap(runtime_factory(self_bind=True))
    _member(api, SWARM)
    security = _security(SWARM)
    task = _task(api, security)
    bound = _bind(api, security, task, "jiuwenswarm")
    binding = bound["task"]["bindings"][0]["binding_id"]
    close = TaskRequest(
        "close", "owner-close", task["task_id"], bound["revision"], binding_id=binding,
    )
    # Revoke after the caller read the binding, before the close reaches the Registry lock.
    api.continuity_task(
        PROJECT, TaskRequest("unbind", "revoke", task["task_id"], bound["revision"],
                             binding_id=binding), security=security,
    )
    with pytest.raises(PermissionDeniedError):
        api.continuity_task(PROJECT, close, security=security)
    assert api.continuity_read_task(PROJECT, task["task_id"], security=security).state == "open"


def test_owner_cannot_use_another_connectors_binding_for_explicit_close(runtime_factory):
    api = _bootstrap(runtime_factory(self_bind=True))
    _member(api, SWARM)
    security = _security(SWARM)
    task = _task(api, security)
    bound = _bind(api, security, task, "hermes")
    with pytest.raises(PermissionDeniedError):
        api.continuity_task(
            PROJECT, TaskRequest(
                "close", "borrowed", task["task_id"], bound["revision"],
                binding_id=bound["task"]["bindings"][0]["binding_id"],
            ), security=security,
        )


def test_admin_manages_without_write(runtime_factory):
    api = _bootstrap(runtime_factory(admin_manage_tasks=True))
    _member(api, ADMIN, content=SpaceContentRole.NONE, governance=SpaceGovernanceRole.MANAGER)
    _member(api, SWARM)
    task = _task(api, _security(OWNER))
    closed = api.continuity_task(
        PROJECT,
        TaskRequest("close", "close-admin", task["task_id"], task["revision"]),
        security=_security(ADMIN),
    )
    assert closed["task"]["state"] == "closed", "space manager could not close a task"
    second = _task(api, _security(OWNER), request_id="t-second")
    bound = _bind(api, _security(ADMIN), second, "hermes", request_id="bind-admin")
    assert any(
        b["connector_id"] == "hermes" and b["active"] for b in bound["task"]["bindings"]
    ), "space manager could not bind for another connector"


def test_admin_cannot_write_events_without_write(runtime_factory):
    api = _bootstrap(runtime_factory(admin_manage_tasks=True))
    _member(api, ADMIN, content=SpaceContentRole.NONE, governance=SpaceGovernanceRole.MANAGER)
    task = _task(api, _security(OWNER))
    bound = _bind(api, _security(OWNER), task, "jiuwenswarm", context_id="s1")
    binding_id = bound["task"]["bindings"][-1]["binding_id"]
    write = ContinuityWrite(bound["task_id"], binding_id, "e1")
    with pytest.raises(PermissionDeniedError):
        api.add("admin tries to write", PROJECT, security=_security(ADMIN), continuity=write)


def test_admin_policy_off_rejects_non_owner_admin(runtime_factory):
    api = _bootstrap(runtime_factory())
    _member(api, ADMIN, content=SpaceContentRole.NONE, governance=SpaceGovernanceRole.MANAGER)
    task = _task(api, _security(OWNER))
    with pytest.raises(PermissionDeniedError):
        api.continuity_task(
            PROJECT,
            TaskRequest("close", "close-admin", task["task_id"], task["revision"]),
            security=_security(ADMIN),
        )


def test_task_directory_and_record_reads_enforce_space_and_record_permissions(runtime_factory):
    api = _bootstrap(runtime_factory())
    security = _security(OWNER)
    _member(api, SWARM, content=SpaceContentRole.VIEWER)
    viewer = _security(SWARM)
    outsider = _security(HERMES)
    assert api.continuity_list_tasks(PROJECT, security=viewer) == ()

    foreign = Scope(org=PROJECT.org, space="other")
    api.create_space(
        SpaceSpec(org=foreign.org, space=foreign.space, owner=OWNER),
        security=_security(Scope(org=foreign.org, user="ops"), Role.ADMIN),
    )
    own_record, = api.add("saved result", PROJECT, security=security)
    foreign_record, = api.add("outside the task space", foreign, security=security)
    task = api.continuity_task(
        PROJECT, TaskRequest(
            "create", "with-records", title="Calculator",
            background=[MemoryRef.of(own_record), MemoryRef.of(foreign_record)],
        ),
        security=security,
    )
    task_id = task["task_id"]
    api.continuity_task(
        PROJECT, TaskRequest("close", "closed", task_id, task["revision"]), security=security,
    )
    _task(api, security, request_id="still-open")
    directory = api.continuity_list_tasks(PROJECT, security=viewer)
    assert {summary.state for summary in directory} == {"open", "closed"}
    result = api.continuity_read_task_records(PROJECT, task_id, security=security)
    assert result.task.title == "Calculator"
    assert result.task.state == "closed"
    assert [record.content for record in result.records] == ["saved result"]
    with pytest.raises(PermissionDeniedError):
        api.continuity_list_tasks(PROJECT, security=outsider)
    with pytest.raises(PermissionDeniedError):
        api.continuity_read_task_records(PROJECT, task_id, security=outsider)


def test_task_records_reject_cross_space_dependencies(runtime_factory):
    api = _bootstrap(runtime_factory())
    actor = _security(SWARM)
    _member(api, SWARM)
    foreign = Scope(org=PROJECT.org, space="outside")
    api.create_space(
        SpaceSpec(org=foreign.org, space=foreign.space, owner=SWARM),
        security=_security(Scope(org=foreign.org, user="ops"), Role.ADMIN),
    )
    evidence, = api.add("external evidence", foreign, security=actor)
    task = _task(api, actor)
    task = _bind(api, actor, task, "jiuwenswarm")
    binding = task["task"]["bindings"][0]["binding_id"]
    saved, = api.add(
        "same-space record citing outside evidence",
        PROJECT,
        security=actor,
        continuity=ContinuityWrite(
            task["task_id"], binding, "with-evidence", evidence_refs=[MemoryRef.of(evidence)],
        ),
    )
    assert api.get(saved.id, saved.scope, security=actor).id == saved.id
    result = api.continuity_read_task_records(PROJECT, task["task_id"], security=actor)
    assert result.records == ()
