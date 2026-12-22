"""Persistent source quarantine must remain effective when continuity is not assembled."""

from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from jiuwen_memory.api import (
    Context,
    ContinuityWrite,
    MemoryRef,
    PermissionDeniedError,
    Scope,
    SpaceMember,
    SpaceSpec,
    TaskRequest,
    assemble_runtime,
)
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.common.security.basic_sec.types import Role
from tests.support.observed_config import ObservedConfig
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.integration

SPACE = Scope(org="demo", space="role-project")
OWNER = Scope(org="demo", user="owner")
OPS = Scope(org="demo", user="ops")


def _security(actor, role=Role.USER):
    return internal_context(ScopedAuthenticator(actor, role=role))


def _config(tmp_path) -> dict:
    config = yaml.safe_load(Path("examples/role_memory/server.yaml").read_text())
    for name, spec in config["kv_store"].items():
        spec["params"]["db_path"] = str(tmp_path / f"{name}.db")
    config["permission"]["default"]["params"]["db_path"] = str(tmp_path / "permissions.db")
    return config


def _open_runtime(config):
    observed = ObservedConfig(config)
    runtime = assemble_runtime(config=observed)
    assert observed.context_value is not None
    return runtime, observed.context_value.globals["continuity_connectors"]


def test_persistent_quarantine_fails_closed_without_continuity(tmp_path):
    config = _config(tmp_path)
    workbuddy_config = deepcopy(
        config["globals"]["continuity_connectors"]["workbuddy"]
    )
    workbuddy = Scope(**workbuddy_config["actor"])
    hermes = Scope(**config["globals"]["continuity_connectors"]["hermes"]["actor"])
    hermes_reader = _security(hermes)
    owner_reader = _security(OWNER)

    runtime, connectors = _open_runtime(config)
    try:
        admin = _security(OPS, Role.ADMIN)
        api = runtime.api
        api.create_space(SpaceSpec(org=SPACE.org, space=SPACE.space, owner=OWNER), security=admin)
        for actor in (workbuddy, hermes):
            api.add_space_member(
                SPACE.org, SPACE.space, SpaceMember(scope=actor), security=_security(OWNER),
            )

        task = api.continuity_task(
            SPACE, TaskRequest("create", "quarantine-task", title="Quarantine"),
            security=_security(OWNER),
        )
        bindings = {}
        for connector in ("workbuddy", "hermes"):
            task = api.continuity_task(
                SPACE,
                TaskRequest(
                    "bind",
                    f"bind-{connector}",
                    task["task_id"],
                    task["revision"],
                    connector_id=connector,
                    context_id=f"{connector}-session",
                ),
                security=_security(OWNER),
            )
            bindings[connector] = task["task"]["bindings"][-1]["binding_id"]

        workbuddy_binding = bindings.get("workbuddy")
        hermes_binding = bindings.get("hermes")
        assert workbuddy_binding is not None
        assert hermes_binding is not None
        workbuddy_unit, = api.add(
            "workbuddy fact",
            SPACE,
            security=_security(workbuddy),
            continuity=ContinuityWrite(
                task["task_id"], workbuddy_binding, "workbuddy-event",
            ),
        )
        api.add(
            "hermes fact",
            SPACE,
            security=hermes_reader,
            continuity=ContinuityWrite(task["task_id"], hermes_binding, "hermes-event"),
        )
        ordinary_unit, = api.add("ordinary fact", SPACE, security=owner_reader)
        workbuddy_ref = MemoryRef.of(workbuddy_unit)
        ordinary_ref = MemoryRef.of(ordinary_unit)

        connectors.pop("workbuddy")
        assert api.get(
            workbuddy_ref.unit_id, workbuddy_ref.scope, security=hermes_reader,
        ).content == "workbuddy fact"
        connectors["workbuddy"] = workbuddy_config

        api.quarantine_source(SPACE, "workbuddy", "isolated source", security=admin)
        with pytest.raises(PermissionDeniedError):
            api.get(workbuddy_ref.unit_id, workbuddy_ref.scope, security=hermes_reader)
        connectors.pop("workbuddy")
        with pytest.raises(PermissionDeniedError):
            api.get(workbuddy_ref.unit_id, workbuddy_ref.scope, security=hermes_reader)
    finally:
        runtime.close()

    without_continuity = deepcopy(config)
    without_continuity.pop("continuity")
    runtime, _ = _open_runtime(without_continuity)
    try:
        api = runtime.api
        assert api.get(
            ordinary_ref.unit_id, ordinary_ref.scope, security=owner_reader,
        ).content == "ordinary fact"
        with pytest.raises(PermissionDeniedError):
            api.get(workbuddy_ref.unit_id, workbuddy_ref.scope, security=owner_reader)
        with pytest.raises(PermissionDeniedError):
            api.inspect([workbuddy_ref.unit_id], workbuddy_ref.scope, security=owner_reader)
        with pytest.raises(PermissionDeniedError):
            api.trace(workbuddy_ref.unit_id, workbuddy_ref.scope, security=owner_reader)

        contents = [
            unit.content
            for unit in api.list(workbuddy_ref.scope, security=owner_reader).items
        ]
        assert "workbuddy fact" not in contents
        result = api.search(
            "workbuddy fact", Context(workbuddy_ref.scope), security=owner_reader,
        )
        assert "workbuddy fact" not in str(result.items)
    finally:
        runtime.close()

    runtime, _ = _open_runtime(config)
    try:
        api = runtime.api
        with pytest.raises(PermissionDeniedError):
            api.get(workbuddy_ref.unit_id, workbuddy_ref.scope, security=owner_reader)
        assert api.release_source(
            SPACE, "workbuddy", security=_security(OPS, Role.ADMIN),
        ) is True
        assert api.get(
            workbuddy_ref.unit_id, workbuddy_ref.scope, security=owner_reader,
        ).content == "workbuddy fact"
    finally:
        runtime.close()
