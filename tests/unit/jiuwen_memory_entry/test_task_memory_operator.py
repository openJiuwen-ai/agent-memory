"""Operator task-memory aggregation tolerates per-space authorization failures."""

from types import SimpleNamespace

import pytest

from jiuwen_memory.api import (
    PERSONAL_OPERATOR_VIEW,
    PermissionDeniedError,
    Role,
    Scope,
    Surface,
    TaskMemorySnapshot,
    TaskSummary,
    ValidationError,
    new_request_context,
)
from jiuwen_memory.common.security import AuthContext
from jiuwen_memory_entry.local.service import _LocalHttpServer
from jiuwen_memory_entry.portal.task_memory import _catalog, read_task_memory

pytestmark = pytest.mark.unit


def test_operator_task_memory_keeps_management_view_with_target_write_scope(
    tmp_path, monkeypatch,
):
    from jiuwen_memory_entry.local import portal_agents

    task_scope = Scope(org="local", space="target-project")
    binding = portal_agents.OperatorBinding(
        install=SimpleNamespace(
            actor=Scope(org="local", user="target-user"),
            project="target-project",
        ),
        auth=object(),
    )
    monkeypatch.setattr(portal_agents, "operator_binding", lambda *_args, **_kwargs: binding)
    monkeypatch.setattr(
        portal_agents,
        "operator_destination",
        lambda *_: pytest.fail("task memory must not switch to the target installation identity"),
    )
    server = SimpleNamespace(
        _service=SimpleNamespace(
            home=tmp_path,
            token_db=lambda: str(tmp_path / "tokens.db"),
        ),
    )
    security = new_request_context(
        AuthContext(
            actor=Scope(org="local", user="portal-operator"),
            role=Role.USER,
            auth_method="local_token",
        ),
        surface=Surface.HTTP,
    )
    write_scope = Scope(org="local", space="target-project", user="host-user")

    context, returned_scope = _LocalHttpServer.browser_memory_context(
        server, "task_memory_catalog", security, write_scope, task_scope,
    )

    assert context.auth.role is Role.ROOT
    assert context.attributes[PERSONAL_OPERATOR_VIEW] == "true"
    assert returned_scope == write_scope


def test_standalone_operator_request_uses_management_view(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local import portal_agents

    binding = portal_agents.OperatorBinding(install=None, auth=None)
    monkeypatch.setattr(portal_agents, "operator_binding", lambda *_args, **_kwargs: binding)
    monkeypatch.setattr(portal_agents, "operator_destination", lambda *_args, **_kwargs: None)
    server = SimpleNamespace(
        _service=SimpleNamespace(
            home=tmp_path,
            token_db=lambda: str(tmp_path / "tokens.db"),
        ),
    )
    security = new_request_context(
        AuthContext(
            actor=Scope(org="local", user="portal-operator"),
            role=Role.USER,
            auth_method="local_token",
        ),
        surface=Surface.HTTP,
    )

    context, scope = _LocalHttpServer.browser_memory_context(
        server, "list", security, None, None,
    )
    assert context.auth.role is Role.ROOT
    assert context.attributes[PERSONAL_OPERATOR_VIEW] == "true"
    assert scope is None


def test_operator_binding_queries_credential_owner_once(tmp_path, monkeypatch):
    import jiuwen_memory.api as memory_api
    from jiuwen_memory_entry.local import portal_agents

    queries = []
    closed = []
    store = SimpleNamespace(
        install_for_digest=lambda digest: queries.append(digest) or "portal-operator",
        close=lambda: closed.append(True),
    )
    monkeypatch.setattr(memory_api, "LocalTokenStore", lambda _path: store)
    security = new_request_context(
        AuthContext(
            actor=Scope(org="local", user="portal-operator"),
            role=Role.USER,
            credential_id="credential-digest",
            auth_method="local_token",
        ),
        surface=Surface.HTTP,
    )

    binding = portal_agents.operator_binding(
        tmp_path, security, str(tmp_path / "tokens.db"),
    )

    assert binding == portal_agents.OperatorBinding(install=None, auth=None)
    assert queries == ["credential-digest"]
    assert closed == [True]


def test_operator_task_memory_rejects_changed_target_binding(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local import portal_agents

    binding = portal_agents.OperatorBinding(
        install=SimpleNamespace(
            actor=Scope(org="local", user="target-user"),
            project="new-project",
        ),
        auth=object(),
    )
    monkeypatch.setattr(portal_agents, "operator_binding", lambda *_args, **_kwargs: binding)
    server = SimpleNamespace(
        _service=SimpleNamespace(
            home=tmp_path,
            token_db=lambda: str(tmp_path / "tokens.db"),
        ),
    )
    security = new_request_context(
        AuthContext(
            actor=Scope(org="local", user="portal-operator"),
            role=Role.USER,
            auth_method="local_token",
        ),
        surface=Surface.HTTP,
    )

    with pytest.raises(PermissionDeniedError, match="binding changed"):
        _LocalHttpServer.browser_memory_context(
            server,
            "task_memory_catalog",
            security,
            Scope(org="local", space="new-project"),
            Scope(org="local", space="old-project"),
        )


def test_operator_task_memory_skips_unreadable_spaces():
    allowed = Scope(org="local", space="allowed")
    denied = Scope(org="local", space="denied")
    security = SimpleNamespace(
        auth=SimpleNamespace(actor=Scope(org="local", user="operator")),
    )
    task = TaskSummary("a" * 64, "Visible task", "", "open")

    class CatalogAPI:
        @staticmethod
        def continuity_list_tasks(scope, *, security):
            if scope == denied:
                raise PermissionDeniedError("space is not readable")
            return (task,)

    result = _catalog(CatalogAPI(), [allowed, denied], {}, security)

    assert result["reason"] is None
    assert result["tasks"]["count"] == 1
    assert result["tasks"]["items"][0]["task_id"] == task.task_id


def test_operator_task_detail_reads_only_the_catalog_space():
    task = TaskSummary("a" * 64, "Visible task", "", "open")
    security = SimpleNamespace(
        auth=SimpleNamespace(
            actor=Scope(org="local", user="operator"),
            role=Role.ROOT,
        ),
        attributes={PERSONAL_OPERATOR_VIEW: "true"},
    )
    reads = []
    listings = []

    class API:
        @staticmethod
        def list_spaces(org, *, security, limit):
            listings.append((org, limit))
            return [
                SimpleNamespace(space="allowed"),
                SimpleNamespace(space="other"),
            ][:limit]

        @staticmethod
        def continuity_read_task_records(scope, task_id, *, security):
            reads.append((scope, task_id))
            return TaskMemorySnapshot(task, ())

    result = read_task_memory(
        API(), "task_memory_records", {"task_id": task.task_id, "space": "allowed"},
        security, None,
    )

    assert result["task"]["task_id"] == task.task_id
    assert reads == [(Scope(org="local", space="allowed"), task.task_id)]
    assert listings == []
    with pytest.raises(ValidationError, match="task space is required"):
        read_task_memory(
            API(), "task_memory_records", {"task_id": task.task_id}, security, None,
        )
    assert len(reads) == 1
