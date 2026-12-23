"""HTTP service lifetime, project bindings, capture and browser session isolation."""

import gc
import subprocess
from dataclasses import replace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from jiuwen_memory.api import (
    CAPABILITY_ACTOR,
    CAPABILITY_HOST,
    PERSONAL_OPERATOR_VIEW,
    ConflictError,
    Context,
    Credentials,
    NotFoundError,
    PermissionDeniedError,
    Scope,
    Surface,
    ValidationError,
    new_request_context,
)
from jiuwen_memory_adapter.autoswarm.http import HTTPMemory
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.install import (
    _settings,
    _update_record,
    _write_settings,
    disconnect,
    select_install,
    step_policy,
)
from jiuwen_memory_entry.portal.requests import invoke_browser_api

pytestmark = pytest.mark.unit


def _workspace_install(memory, workspace):
    install = select_install(memory.home, "autoswarm", project_root=str(workspace.resolve()))
    assert install is not None
    return install


def _install_token(memory, install_id):
    return (memory.home.installs_dir / install_id / "token").read_text(encoding="utf-8").strip()


def test_task_continuity_checkpoint_close_and_portal(http_memory, tmp_path):
    fields = {"workspace": str(tmp_path), "task_session": "main-continuity", "task_main": True,
              "turn_id": "turn-one"}
    created = http_memory.call("continuity-task", {**fields, "request": {
        "operation": "create", "title": "Implement orders",
        "description": "Implement and verify orders API",
    }})
    task_id = created["task_id"]
    assert created["status"] == "bound"
    assert created["task_context"]["task_id"] == task_id
    recalled = http_memory.call("recall", {**fields, "host_session_id": "main-continuity",
                                          "prompt": "Implement orders"})
    assert recalled["task_context"]["task_id"] == task_id
    pending = http_memory.call("continuity-task", {**fields, "request": {
        "operation": "close", "task_id": task_id, "reason": "All deliverables inspected",
    }})
    assert pending["status"] == "completion_pending"

    def get():
        return http_memory.call("continuity-task", {**fields, "request": {
            "operation": "get", "task_id": task_id,
        }})
    assert get()["state"] == "open"
    written = http_memory.call("capture", {**fields, "host_session_id": "main-continuity",
        "prompt": "Implement orders", "answer": "Orders API implemented; artifacts inspected."})
    assert written["task_checkpoint"]["status"] == "closed"
    assert get()["state"] == "closed"
    http_memory.call("portal", {"workspace": str(tmp_path)})
    install = _workspace_install(http_memory, tmp_path)
    binding = {"install": install.install_id,
               "write_scope": Scope(org=install.actor.org, space=install.project),
               "experience_space": "autoswarm-experience"}
    _, catalog = http_memory.portal.dispatch("task_memory_catalog", {}, binding, "127.0.0.1")
    assert task_id in str(catalog)
    _, records = http_memory.portal.dispatch(
        "task_memory_records", {"task_id": task_id}, binding, "127.0.0.1",
    )
    assert "Orders API implemented" in str(records)


def test_task_continuity_rejects_child_management_and_identity_override(http_memory, tmp_path):
    request = {"workspace": str(tmp_path), "task_session": "child", "turn_id": "turn",
               "request": {"operation": "create", "title": "T", "description": "D"}}
    with pytest.raises(ValidationError, match="authorized main"):
        http_memory.call("continuity-task", request)
    with pytest.raises(ValidationError, match="Unsupported"):
        http_memory.call("continuity-task", {**request, "task_main": True, "request": {
            "operation": "find", "connector_id": "forged",
        }})


def test_task_continuity_recovers_unknown_final_write_without_duplicate(
    http_memory, tmp_path, monkeypatch,
):
    fields = {"workspace": str(tmp_path), "task_session": "recover-main", "task_main": True,
              "turn_id": "original-turn"}
    task_id = http_memory.call("continuity-task", {**fields, "request": {
        "operation": "create", "title": "Recover task", "description": "Keep verified progress",
    }})["task_id"]
    request = {**fields, "host_session_id": "recover-main", "prompt": "Complete work"}
    http_memory.call("recall", request)
    http_memory.call("continuity-task", {**fields, "request": {
        "operation": "close", "task_id": task_id, "reason": "All work accepted",
    }})
    api = http_memory.runtime.api
    original = api.add

    def lose_response(*args, **kwargs):
        result = original(*args, **kwargs)
        if kwargs.get("continuity"):
            raise TimeoutError("Response lost after commit")
        return result

    monkeypatch.setattr(api, "add", lose_response)
    written = http_memory.call("capture", {**request, "answer": "Verified final deliverable"})
    assert written["task_checkpoint"]["status"] == "unconfirmed"
    assert http_memory.call("continuity-task", {**fields, "request": {
        "operation": "get", "task_id": task_id,
    }})["state"] == "open"
    monkeypatch.setattr(api, "add", original)
    http_memory.call("recall", {**request, "turn_id": "later-turn"})
    assert http_memory.call("continuity-task", {**fields, "request": {
        "operation": "get", "task_id": task_id,
    }})["state"] == "closed"
    install = _workspace_install(http_memory, tmp_path)
    token = _install_token(http_memory, install.install_id)
    security = http_memory.runtime.authenticate(Credentials(api_key=token))
    snapshot = api.continuity_read_task_records(
        Scope(org=install.actor.org, space=install.project), task_id, security=security,
    )
    assert len(snapshot.records) == 1
    assert "Verified final deliverable" in snapshot.records[0].content


def test_task_continuity_binding_survives_runtime_restart(http_memory, tmp_path):
    fields = {"workspace": str(tmp_path), "task_session": "stable-agent", "task_main": True,
              "turn_id": "create-turn"}
    request = {"operation": "create", "title": "Persistent goal", "description": "Resume tomorrow"}
    created = http_memory.call("continuity-task", {**fields, "request": request})
    assert http_memory.call("continuity-task", {**fields, "request": request}) == created
    http_memory.close()
    reloaded = HTTPMemory(http_memory.home.root)
    try:
        result = reloaded.call("recall", {**fields, "turn_id": "new-turn",
            "host_session_id": "stable-agent", "prompt": "Continue yesterday's work"})
        assert result["task_context"]["task_id"] == created["task_id"]
    finally:
        reloaded.close()


def test_task_continuity_retries_unbind_after_response_lost(http_memory, tmp_path, monkeypatch):
    fields = {"workspace": str(tmp_path), "task_session": "unbind-main", "task_main": True,
              "turn_id": "unbind-turn"}
    task_id = http_memory.call("continuity-task", {**fields, "request": {
        "operation": "create", "title": "Switch tasks", "description": "Keep the old task open",
    }})["task_id"]
    original = http_memory.runtime.api.continuity_task

    def lose_unbind_response(scope, request, **kwargs):
        result = original(scope, request, **kwargs)
        if request.operation == "unbind":
            raise TimeoutError("Response lost after unbind committed")
        return result

    request = {**fields, "request": {"operation": "unbind", "task_id": task_id}}
    monkeypatch.setattr(http_memory.runtime.api, "continuity_task", lose_unbind_response)
    with pytest.raises(TimeoutError):
        http_memory.call("continuity-task", request)
    monkeypatch.setattr(http_memory.runtime.api, "continuity_task", original)
    result = http_memory.call("continuity-task", request)
    assert result["status"] == "unbound"
    assert result["task"]["replayed"] is True
    task = http_memory.call("continuity-task", {**fields, "request": {
        "operation": "get", "task_id": task_id,
    }})
    assert task["state"] == "open"
    assert not any(binding["active"] for binding in task["bindings"])


def test_unavailable_task_service_preserves_ordinary_memory(http_memory, tmp_path, monkeypatch):
    def unavailable(_install):
        raise ValidationError("Task connector is unavailable")

    monkeypatch.setattr(http_memory, "_prepare_tasks", unavailable)
    request = {"workspace": str(tmp_path), "task_session": "main", "task_main": True,
               "host_session_id": "main", "turn_id": "one", "prompt": "我的工作地点在深圳"}
    recalled = http_memory.call("recall", request)
    assert recalled["task_recall"] == "unavailable"
    assert "view" in recalled
    written = http_memory.call("capture", {**request, "answer": "已记住", "user_input": True})
    assert written["task_checkpoint"]["status"] == "unconfirmed"
    after = http_memory.call("recall", {**request, "turn_id": "two", "prompt": "我的工作地点"})
    assert "深圳" in str(after["view"])


def test_new_conversation_can_find_and_bind_saved_progress(http_memory, tmp_path):
    fields = {"workspace": str(tmp_path), "task_session": "yesterday", "task_main": True,
              "host_session_id": "yesterday", "turn_id": "first"}
    task_id = http_memory.call("continuity-task", {**fields, "request": {
        "operation": "create", "title": "Orders migration",
        "description": "Migrate orders schema and verify rollback",
    }})["task_id"]
    http_memory.call("recall", {**fields, "prompt": "Migrate orders schema"})
    written = http_memory.call("capture", {**fields, "prompt": "Migrate orders schema",
        "answer": "Migration prepared and checked; rollback verification remains."})
    assert written["task_checkpoint"]["status"] == "committed"
    today = {**fields, "task_session": "today", "host_session_id": "today", "turn_id": "second"}
    found = http_memory.call("continuity-task", {**today, "request": {
        "operation": "find", "query": "Migrate orders schema and verify rollback",
    }})
    assert task_id in [task["task_id"] for task in found["tasks"]]
    bound = http_memory.call("continuity-task", {**today, "request": {
        "operation": "bind", "task_id": task_id,
    }})
    assert "rollback verification remains" in str(bound["task_context"]["items"])
    recalled = http_memory.call("recall", {**today, "prompt": "Continue rollback verification"})
    assert recalled["task_context"]["task_id"] == task_id
    assert "Migration prepared and checked" in str(recalled["task_context"]["items"])
    other = tmp_path / "other-project"
    other.mkdir()
    with pytest.raises(NotFoundError):
        http_memory.call("continuity-task", {**today, "workspace": str(other), "request": {
            "operation": "bind", "task_id": task_id,
        }})


@pytest.fixture(name="http_memory")
def fixture_http_memory(tmp_path):
    home = MemoryHome(tmp_path / "memory")
    init_home(home, document_root=tmp_path / "documents",
              model=ModelSettings(use_hashing_embedder=True))
    settings = _settings(home)
    settings["memory_api"]["globals"]["watch_document"] = False
    settings["memory_api"]["llm"]["default"] = "echo"
    _write_settings(home, settings)
    memory = HTTPMemory(home.root)
    try:
        yield memory
    finally:
        memory.close()
        gc.collect()


def test_http_shares_runtime_without_starting_process(http_memory, tmp_path, monkeypatch):
    spawn = Mock(side_effect=AssertionError("HTTP must not start a memory process"))
    monkeypatch.setattr("subprocess.Popen", spawn)
    first = http_memory.call("ensure", {"workspace": str(tmp_path)})
    assert http_memory.call("ensure", {"workspace": str(tmp_path)}) == first
    assert first["connection"] == "http"
    assert http_memory.runtime.api is not None
    spawn.assert_not_called()


def test_http_creates_runtime_directory_and_storage_lease(tmp_path):
    home = MemoryHome(tmp_path / "memory")
    memory = HTTPMemory(home.root)
    try:
        result = memory.call("ensure", {"workspace": str(tmp_path)})
        assert result["connection"] == "http"
        assert (home.run_dir / "autoswarm-http.lock").is_file()
    finally:
        memory.close()


def test_http_storage_directory_has_one_owner(http_memory, monkeypatch):
    from jiuwen_memory_adapter.autoswarm import http
    from jiuwen_memory_entry.local.locks import file_lock

    monkeypatch.setattr(http, "file_lock", lambda path, **_: file_lock(path, timeout=0))
    with pytest.raises(ConflictError):
        HTTPMemory(http_memory.home.root)


@pytest.mark.parametrize("disable_after_recall", [False, True])
def test_capture_off_prevents_profile_writes(http_memory, tmp_path, disable_after_recall):
    request = {"workspace": str(tmp_path), "host_session_id": "main", "turn_id": "one",
               "prompt": "我的工作地点在深圳"}
    http_memory.call("ensure", {"workspace": str(tmp_path)})
    install = _workspace_install(http_memory, tmp_path)
    if not disable_after_recall:
        _update_record(http_memory.home, install, capture="off")
    http_memory.call("recall", request)
    if disable_after_recall:
        _update_record(http_memory.home, install, capture="off")
    receipt = http_memory.call("capture", {**request, "answer": "已记住", "user_input": True})
    token = _install_token(http_memory, install.install_id)
    security = http_memory.runtime.authenticate(Credentials(api_key=token))
    profile = replace(install.actor, space=install.project)
    assert not http_memory.runtime.api.list(profile, security=security).items
    assert receipt["status"] == "not_written"


def test_capture_off_prevents_task_checkpoints(http_memory, tmp_path):
    fields = {"workspace": str(tmp_path), "task_session": "main", "task_main": True,
              "turn_id": "create"}
    task = http_memory.call("continuity-task", {**fields, "request": {
        "operation": "create", "title": "Check capture", "description": "Check capture policy",
    }})
    install = _workspace_install(http_memory, tmp_path)
    request = {**fields, "host_session_id": "main", "turn_id": "one", "prompt": "Check progress"}
    _update_record(http_memory.home, install, capture="off")
    recalled = http_memory.call("recall", request)
    assert recalled["task_context"]["task_id"] == task["task_id"]
    receipt = http_memory.call("capture", {**request, "answer": "已记住", "user_input": True})
    token = _install_token(http_memory, install.install_id)
    security = http_memory.runtime.authenticate(Credentials(api_key=token))
    api = http_memory.runtime.api
    scope = Scope(org=install.actor.org, space=install.project)
    assert not api.continuity_read_task_records(scope, task["task_id"], security=security).records
    assert receipt["status"] == "not_written"


def test_same_named_workspaces_have_separate_project_memories(http_memory, tmp_path):
    first, second = (tmp_path / parent / "repo" for parent in ("team-a", "team-b"))
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    launch = http_memory.call("ensure", {"workspace": str(first)})
    token = _install_token(http_memory, launch["install_id"])
    security = http_memory.runtime.authenticate(Credentials(api_key=token))
    scope = Scope(**launch["scope"])
    marker = "Orders API uses PostgreSQL"
    assert http_memory.runtime.api.add(
        marker, scope, security=security,
        system_metadata={"infer": False, "project": scope.space, "source_app": "autoswarm"},
    )
    request = {"host_session_id": "main", "turn_id": "one", "prompt": marker}
    own = http_memory.call("recall", {**request, "workspace": str(first)})
    other = http_memory.call("recall", {**request, "workspace": str(second)})
    assert marker in str(own["view"])
    assert marker not in str(other["view"])
    assert _workspace_install(http_memory, second).project != scope.space
    assert http_memory.call("ensure", {"workspace": str(first / ".." / "repo")}) == launch


def test_long_workspace_names_fit_portal_and_keep_path_isolation(http_memory, tmp_path):
    spaces = set()
    for parent, length in (("first", 107), ("first", 108), ("second", 108)):
        workspace = tmp_path / parent / ("a" * length)
        launch = http_memory.call("ensure", {"workspace": str(workspace)})
        scope = Scope(**launch["scope"])
        assert len(scope.space) == 128 and scope.space.startswith("a" * 107 + "-")
        assert scope.space not in spaces
        spaces.add(scope.space)
        token = _install_token(http_memory, launch["install_id"])
        auth = http_memory.runtime.authenticate(Credentials(api_key=token)).auth
        browser = new_request_context(
            auth, surface=Surface.HTTP, peer="127.0.0.1",
            attributes={PERSONAL_OPERATOR_VIEW: "true", CAPABILITY_HOST: "autoswarm"},
        )
        result = invoke_browser_api(
            http_memory.runtime.api, "list", {"extensions": {"personal": {}}},
            security=browser, write_scope=scope,
        )
        assert result["items"] == []


def test_workspace_default_matches_preinstalled_space_and_respects_explicit_project(
    http_memory, tmp_path,
):
    from jiuwen_memory_entry.local.hosts.registry import HOSTS
    from jiuwen_memory_entry.local.install import InstanceRef, step_install_id

    home = MemoryHome(tmp_path / "cli-home")
    init_home(home, document_root=tmp_path / "cli-docs",
              model=ModelSettings(use_hashing_embedder=True))

    def preinstall(path, project=None):
        instance = HOSTS["autoswarm"].instance(project_root=str(path))
        return step_install_id(
            home, "autoswarm", capture="off", project=project, org="local",
            instance=InstanceRef("autoswarm", **instance),
        )

    path = tmp_path / "first" / "repo"
    launch = http_memory.call("ensure", {"workspace": str(path)})
    installed = preinstall(path)
    assert installed.project == launch["scope"]["space"]
    assert preinstall(tmp_path / "second" / "repo").project != installed.project
    assert preinstall(tmp_path / "third" / "repo", "chosen").project == "chosen"


def test_model_discovery_retries_without_blocking_capture(http_memory, tmp_path, monkeypatch):
    from jiuwen_memory_adapter.autoswarm import model_defaults

    monkeypatch.setattr(model_defaults, "model_defaults_configured", lambda _: False)
    failures = [subprocess.TimeoutExpired("native", 10), ValueError("incomplete")]
    resolve = Mock(side_effect=[*failures, {}])
    monkeypatch.setattr(model_defaults, "resolve_model_defaults", resolve)
    source = {"provider": "jiuwen", "python": ["native-python"]}
    request = {"workspace": str(tmp_path), "host_session_id": "main", "turn_id": "one",
               "prompt": "我的工作地点在深圳"}
    http_memory.call("recall", request, model_source=source)
    receipt = http_memory.call(
        "capture", {**request, "answer": "已记住", "user_input": True}, model_source=source,
    )
    assert receipt["status"] == "committed"
    query = {**request, "turn_id": "two", "prompt": "我在哪里工作"}
    result = http_memory.call("recall", query, model_source=source)
    assert "深圳" in str(result["view"])
    assert resolve.call_count == 3


def test_explicit_user_profile_is_captured_and_recalled(http_memory, tmp_path):
    request = {"workspace": str(tmp_path), "host_session_id": "main_test", "turn_id": "turn1",
               "prompt": "我的工作地点在深圳"}
    http_memory.call("recall", request)
    receipt = http_memory.call("capture", {**request, "answer": "已记住", "user_input": True})
    assert receipt["status"] == "committed"
    result = http_memory.call("recall", {**request, "turn_id": "turn2", "prompt": "我在哪里工作"})
    assert "深圳" in str(result["view"])


def test_profile_batch_keeps_every_personal_fact(http_memory, tmp_path):
    statements = [
        "请记住我的个人职业信息：我是一名后端开发工程师，主要使用 Python 和 TypeScript。",
        "请记住我的个人交流偏好：我希望使用中文讨论技术问题，命令保留英文。",
        "请记住我的个人阅读偏好：先看具体示例；涉及多个方案时，我偏好用表格比较适用条件和代价。",
        "请记住我的个人开发环境：我主要在 Windows 上开发，使用 PowerShell。",
        "请记住我的个人学习目标：我正在系统学习分布式系统，重点关注消息一致性。",
    ]
    prompt = "\n".join(f"{i}." + statement for i, statement in enumerate(statements, 1))
    request = {"workspace": str(tmp_path), "host_session_id": "profile_batch",
               "turn_id": "one", "prompt": prompt}
    http_memory.call("recall", request)
    receipt = http_memory.call("capture", {**request, "answer": "已记住", "user_input": True})
    assert receipt["status"] == "committed"
    recalled = http_memory.call(
        "recall", {**request, "turn_id": "two", "prompt": "我的个人信息是什么"},
    )
    text = str(recalled["view"])
    for expected in ("后端开发工程师", "中文", "表格", "PowerShell", "消息一致性"):
        assert expected in text


def test_mixed_profile_and_project_message_is_not_replaced_by_one_preference():
    from jiuwen_memory_adapter.autoswarm.conversation import explicit_user_profile_fact

    prompt = "请记住项目使用 FastAPI；我偏好用表格比较适用条件和代价。"
    assert explicit_user_profile_fact(prompt) is None


def test_portal_reads_business_projects_in_bound_space_without_switching_identity(
    http_memory, tmp_path,
):
    from dataclasses import asdict

    workspaces = [tmp_path / name for name in ("alpha", "beta")]
    for path, city in zip(workspaces, ("南京", "深圳"), strict=True):
        path.mkdir()
        request = {"workspace": str(path), "host_session_id": path.name,
                   "turn_id": "one", "prompt": f"我的工作地点在{city}"}
        http_memory.call("recall", request)
        http_memory.call("capture", {**request, "answer": "已记住", "user_input": True})
    http_memory.call("portal", {"workspace": str(workspaces[0])})
    install = _workspace_install(http_memory, workspaces[0])
    other = _workspace_install(http_memory, workspaces[1])
    token = _install_token(http_memory, install.install_id)
    other_token = _install_token(http_memory, other.install_id)
    scope = Scope(org=install.actor.org, space=install.project)
    security = http_memory.runtime.authenticate(Credentials(api_key=token))
    for project in ("orders", "billing"):
        units = http_memory.runtime.api.add(
            f"{project} 项目使用 PostgreSQL 数据库", scope, security=security,
            system_metadata={"infer": False, "project": project, "source_app": "autoswarm"},
        )
        assert units
    binding = {"install": install.install_id, "write_scope": scope,
               "experience_space": "autoswarm-experience"}
    _, listed = http_memory.portal.dispatch("list", {"limit": 20, "extensions": {"personal": {}}},
                                    binding, "127.0.0.1")
    assert {unit["scope"]["space"] for unit in listed["items"]} == {install.project}
    assert {"orders", "billing"} <= set(listed["projects"])
    assert "南京" in str(listed)
    assert "深圳" not in str(listed)
    _, filtered = http_memory.portal.dispatch("list", {
        "extensions": {"personal": {"project": "orders"}},
    }, binding, "127.0.0.1")
    assert filtered["count"] > 0
    assert all(unit["system_metadata"]["project"] == "orders" for unit in filtered["items"])
    target = filtered["items"][0]
    _, detail = http_memory.portal.dispatch(
        "get", {"scope": target["scope"], "unit_id": target["id"]}, binding, "127.0.0.1",
    )
    assert "orders" in str(detail)
    _, first = http_memory.portal.dispatch("list", {"limit": 1, "extensions": {"personal": {}}},
                                   binding, "127.0.0.1")
    _, second = http_memory.portal.dispatch("list", {
        "limit": 1, "offset": 1, "extensions": {"personal": {"snapshot": first["snapshot"]}},
    }, binding, "127.0.0.1")
    assert first["count"] == second["count"] == listed["count"]
    assert first["items"][0]["id"] != second["items"][0]["id"]
    _, searched = http_memory.portal.dispatch("search", {
        "query": "PostgreSQL 数据库", "context": {"extensions": {"personal": {}}}, "top_k": 10,
    }, binding, "127.0.0.1")
    assert {"orders", "billing"} <= {
        hit["item"]["system_metadata"].get("project") for hit in searched["items"]
    }
    assert all(hit["scope"]["space"] == install.project for hit in searched["items"])
    other_security = http_memory.runtime.authenticate(Credentials(api_key=other_token))
    foreign = http_memory.runtime.api.list(
        Scope(org=other.actor.org, space=other.project, agent=other.actor.agent),
        security=other_security,
    ).items[0]
    with pytest.raises(PermissionDeniedError):
        http_memory.portal.dispatch("get", {"scope": asdict(foreign.scope), "unit_id": foreign.id},
                            binding, "127.0.0.1")
    _, forced = http_memory.portal.dispatch(
        "list", {"extensions": {"personal": {"space": other.project}}}, binding, "127.0.0.1",
    )
    assert all(unit["scope"]["space"] == install.project for unit in forced["items"])
    _, added = http_memory.portal.dispatch("add", {"content": "我喜欢游泳", "scope": {}},
                                   binding, "127.0.0.1")
    assert added[0]["scope"]["space"] == install.project
    for path, expected, absent in (
        (workspaces[0], "南京", "深圳"), (workspaces[1], "深圳", "南京"),
    ):
        recalled = http_memory.call("recall", {"workspace": str(path), "host_session_id": path.name,
                                       "turn_id": "two", "prompt": "我的工作地点"})
        assert expected in str(recalled["view"])
        assert absent not in str(recalled["view"])
    token_path = http_memory.home.installs_dir / install.install_id / "token"
    token_path.write_text("invalid-token", encoding="utf-8")
    with pytest.raises(PermissionDeniedError):
        http_memory.portal.dispatch("list", {"extensions": {"personal": {}}}, binding, "127.0.0.1")
    token_path.write_text(token, encoding="utf-8")
    _update_record(http_memory.home, install, state="disconnected")
    with pytest.raises(PermissionDeniedError):
        http_memory.portal.dispatch("list", {"extensions": {"personal": {}}}, binding, "127.0.0.1")


def test_portal_tabs_bind_each_project_and_do_not_accept_forged_identity(http_memory, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    urls = [http_memory.call("portal", {"workspace": str(path)})["url"] for path in (a, b)]
    assert all("?hide_team_memory=1#access=" in url for url in urls)
    for path in (a, b):
        result = http_memory.call("portal", {"workspace": str(path)})
        address = urlsplit(result["url"])
        assert result["origin"] == f"{address.scheme}://{address.netloc}"
    assert http_memory.portal.runtime is http_memory.runtime
    with pytest.raises(PermissionDeniedError):
        http_memory.portal.dispatch("experience_list", {}, {"install": "forged"}, "127.0.0.1")
    # Tokens are issued by the host and consumed by the browser bootstrap, not IPC callers.
    assert len({parse_qs(urlsplit(url).fragment)["access"][0] for url in urls}) == 2


def test_agent_profile_user_scores_are_project_bound_and_persistent(http_memory, tmp_path):
    http_memory.call("portal", {"workspace": str(tmp_path)})
    install = _workspace_install(http_memory, tmp_path)
    binding = {"install": install.install_id,
               "write_scope": Scope(org=install.actor.org, space=install.project),
               "experience_space": install.project}
    agent = "call_" + "2" * 32
    portal = http_memory.portal
    status, result = portal.dispatch("agent_profile_score_override", {
        "agent_id": agent, "dimension": "data", "score": 4.2,
    }, binding, "127.0.0.1")
    assert status == 200
    assert result["overrides"][agent]["data"] == 4.2
    _, loaded = portal.dispatch("agent_profile_score_overrides", {}, binding, "127.0.0.1")
    assert loaded == result
    _, reset = portal.dispatch("agent_profile_score_override", {
        "agent_id": agent, "dimension": "data", "score": None,
    }, binding, "127.0.0.1")
    assert reset["overrides"] == {}
    for invalid_score in (5.01, True, "4", 3.75):
        with pytest.raises(ValidationError):
            portal.dispatch("agent_profile_score_override", {
                "agent_id": agent, "dimension": "data", "score": invalid_score,
            }, binding, "127.0.0.1")


def test_http_configuration_does_not_grant_unregistered_principals(http_memory, tmp_path):
    launch = http_memory.call("ensure", {"workspace": str(tmp_path)})
    credentials = Credentials(api_key=_install_token(http_memory, launch["install_id"]))
    security = http_memory.runtime.authenticate(credentials)
    configuration = http_memory.runtime.configuration
    version = configuration.read(security=security)["version"]
    actor = replace(security.auth.actor, agent="unregistered")
    unknown = new_request_context(replace(security.auth, actor=actor), surface=Surface.INTERNAL)
    with pytest.raises(PermissionDeniedError, match="configuration access denied"):
        configuration.save(version, {}, security=unknown)


def test_captured_profile_writer_rejects_foreign_or_delegated_scope(http_memory, tmp_path):
    launch = http_memory.call("ensure", {"workspace": str(tmp_path)})
    credentials = Credentials(api_key=_install_token(http_memory, launch["install_id"]))
    runtime = http_memory.runtime
    assert not hasattr(runtime.api, "write_captured_user_profile")
    auth = runtime.authenticate(credentials).auth
    scope = replace(auth.actor, space=launch["scope"]["space"])
    for identity, target in (
        (auth, replace(scope, agent="another-agent")),
        (auth, replace(scope, session="other-session")),
        (auth, replace(scope, space="")),
        (replace(auth, actor=replace(auth.actor, space="other-project")), scope),
        (replace(auth, delegation_id="delegated"), scope),
        (replace(auth, auth_method="api_key"), scope),
    ):
        security = new_request_context(identity, surface=Surface.INTERNAL)
        with pytest.raises(PermissionDeniedError, match="installation's own scope"):
            runtime.write_captured_user_profile(
                "我喜欢游泳", target, security=security, operation_id="denied-profile",
            )


def test_non_autoswarm_context_cannot_write_or_recall_agent_profiles(http_memory, tmp_path):
    launch = http_memory.call("ensure", {"workspace": str(tmp_path)})
    credentials = Credentials(api_key=_install_token(http_memory, launch["install_id"]))
    auth = http_memory.runtime.authenticate(credentials).auth
    scope = replace(auth.actor, space=launch["scope"]["space"])
    api = http_memory.runtime.api
    for attributes in ({}, {CAPABILITY_HOST: "jiuwenswarm"}):
        context = new_request_context(
            replace(auth, actor=scope), surface=Surface.INTERNAL,
            attributes={CAPABILITY_ACTOR: "call_" + "1" * 32, **attributes},
        )
        with pytest.raises(PermissionDeniedError, match="bound main Agent"):
            api.search("pytest", Context(scope), security=context)
        with pytest.raises(PermissionDeniedError, match="bound main Agent"):
            api.add("", scope, security=context, system_metadata={
                "sources": [{"text": "pytest"}], "memory_type": "agent_capability",
                "source_app": "autoswarm", "target_agent_id": "call_" + "2" * 32,
            })


def test_capability_review_is_idempotent_and_recalled_in_the_same_project(http_memory, tmp_path):
    sample = {"workspace": str(tmp_path), "main_agent": "call_" + "1" * 32,
              "agent_id": "call_" + "2" * 32, "task_id": "call_" + "3" * 32,
              "dimension": "testing", "score": 4, "provider": "codex", "outcome": "completed",
              "accepted": True, "review_version": 1, "task_summary": "运行项目测试",
              "evidence": "pytest 通过"}
    first = http_memory.call("profile-review", sample)
    assert first["status"] == "committed"
    assert http_memory.call("profile-review", sample)["unit_ids"] == first["unit_ids"]
    result = http_memory.call("profile-search", {"workspace": str(tmp_path),
                      "main_agent": sample["main_agent"], "dimension": "testing",
                      "task_summary": "项目测试 pytest"})
    assert len(result["items"]) == 1
    assert result["items"][0]["user_metadata"]["agent_id"] == sample["agent_id"]
    assert result["items"][0]["user_metadata"]["score"] == 4

    launch = http_memory.call("portal", {"workspace": str(tmp_path)})
    project = Scope(**launch["scope"])
    binding = {"install": launch["install_id"], "write_scope": project,
               "experience_space": project.space}
    query = {"extensions": {"personal": {"memory_type": "agent_capability"}}}
    _, listed = http_memory.portal.dispatch("list", query, binding, "127.0.0.1")
    assert [unit["id"] for unit in listed["items"]] == first["unit_ids"]
    target = {"scope": listed["items"][0]["scope"], "unit_id": first["unit_ids"][0]}
    _, detail = http_memory.portal.dispatch("get", target, binding, "127.0.0.1")
    assert detail["id"] == target["unit_id"]

    # The same authenticated principal in an ordinary Operator Portal has no profile access.
    credentials = Credentials(api_key=_install_token(http_memory, launch["install_id"]))
    auth = http_memory.runtime.authenticate(credentials).auth
    operator = new_request_context(
        auth, surface=Surface.HTTP, attributes={PERSONAL_OPERATOR_VIEW: "true"},
    )
    api = http_memory.runtime.api
    hidden = invoke_browser_api(api, "list", query, security=operator, write_scope=project)
    assert hidden["items"] == [] and hidden["count"] == 0
    with pytest.raises(PermissionDeniedError):
        invoke_browser_api(api, "get", target, security=operator, write_scope=project)
    with pytest.raises(ValidationError):
        invoke_browser_api(api, "agent_profile_score_overrides", {}, security=operator,
                           write_scope=project)


@pytest.mark.parametrize("changes", [
    {"dimension": "other"}, {"score": 0}, {"score": 6}, {"score": True},
    {"accepted": True, "score": 2}, {"accepted": False, "score": 3},
    {"accepted": 1}, {"accepted": False, "score": True}, {"score": 4.0},
    {"review_version": True}, {"review_version": 0}, {"outcome": "failed"},
    {"provider": None}, {"model": None}, {"agent_id": "call_" + "1" * 32},
    {"task_id": "other"}, {"evidence": "x" * 4001},
])
def test_capability_review_rejects_invalid_score_evidence(http_memory, tmp_path, changes):
    sample = {"workspace": str(tmp_path), "main_agent": "call_" + "1" * 32,
              "agent_id": "call_" + "2" * 32, "task_id": "call_" + "3" * 32,
              "dimension": "testing", "score": 4, "provider": "codex", "outcome": "completed",
              "accepted": True, "review_version": 1, "task_summary": "Run project tests",
              "evidence": "Inspected output and verified pytest passed"}
    with pytest.raises(ValidationError):
        http_memory.call("profile-review", {**sample, **changes})


def test_real_browser_bootstrap_can_load_memory_and_experience(http_memory, tmp_path):
    import httpx

    request = {"workspace": str(tmp_path), "host_session_id": "main_browser", "turn_id": "one",
               "prompt": "我的工作地点在深圳"}
    http_memory.call("recall", request)
    http_memory.call("capture", {**request, "answer": "已记住", "user_input": True})
    url = http_memory.call("portal", {"workspace": str(tmp_path)})["url"]
    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    grant = parse_qs(parts.fragment)["access"][0]
    with httpx.Client(base_url=origin, trust_env=False) as browser:
        # AutoSwarm adds this query to hide its unused Team memory tab. The HTTP
        # Portal must still serve the page before the browser bootstrap consumes
        # the fragment token.
        page = browser.get(parts.path + "?hide_team_memory=1")
        assert page.status_code == 200, page.text
        bootstrap = browser.post("/portal/api/bootstrap", json={"token": grant, "embedded": True},
                                 headers={"Origin": origin})
        assert bootstrap.status_code == 200, bootstrap.text
        assert bootstrap.json()["agent_profile_enabled"] is True
        headers = {"Origin": origin, "X-Memory-Portal-Browser": "1",
                   "X-Memory-Portal-Session": bootstrap.json()["session_token"]}
        page = browser.post("/v1/list", json={"limit": 20, "offset": 0,
                                             "extensions": {"personal": {}}}, headers=headers)
        assert page.status_code == 200, page.text
        assert "深圳" in page.text
        experiences = browser.post("/v1/experience_list", json={}, headers=headers)
        assert experiences.status_code == 200, experiences.text
        assert experiences.json()["count"] == 0
        agent_id = "call_" + "2" * 32
        score = browser.post("/v1/agent_profile_score_override", json={
            "agent_id": agent_id, "dimension": "multimodal", "score": 3.7,
        }, headers=headers)
        assert score.status_code == 200, score.text
        assert score.json()["overrides"][agent_id]["multimodal"] == 3.7
        score_map = browser.post("/v1/agent_profile_score_overrides", json={}, headers=headers)
        assert score_map.status_code == 200, score_map.text
        assert score_map.json()["overrides"] == score.json()["overrides"]
        config = browser.post("/v1/read_config", json={}, headers=headers)
        assert config.status_code == 200, config.text
        added = browser.post("/v1/add", json={"content": "我喜欢的运动是游泳", "scope": {},
                                               "system_metadata": {"project": ""}}, headers=headers)
        assert added.status_code == 200, added.text
        assert added.json()
    recalled = http_memory.call("recall", {**request, "turn_id": "two", "prompt": "我喜欢什么运动"})
    assert "游泳" in str(recalled["view"])


def _queued_trajectory(workspace, launch):
    return {
        "installation_binding": launch["installation_binding"],
        "workspace": str(workspace), "session_id": "main", "trajectory_id": "queued_turn",
        "trajectory": {"messages": [
            {"role": "user", "content": "Run tests"},
            {"role": "assistant", "tool_calls": [{"id": "t", "function": {"name": "pytest"}}]},
            {"role": "tool", "tool_call_id": "t", "content": "2 passed"},
            {"role": "assistant", "content": "All tests passed"},
        ]},
    }


def test_queued_experience_requires_original_binding_after_restart(
    http_memory, tmp_path, monkeypatch,
):
    home = http_memory.home
    launch = http_memory.call("ensure", {"workspace": str(tmp_path)})
    queued = _queued_trajectory(tmp_path, launch)
    install = _workspace_install(http_memory, tmp_path)
    http_memory.close()
    updated = step_policy(home, install, capture="all", project="project-b")
    assert updated.install_id == install.install_id
    restarted = HTTPMemory(home.root)
    try:
        add = Mock(return_value=[])
        monkeypatch.setattr(restarted.runtime.api, "add", add)
        old = queued.copy()
        old.pop("installation_binding")
        for payload in (queued, old, {**queued, "installation_binding": "0" * 64}):
            result = restarted.call("experience", payload, install_id=install.install_id)
            assert result == {"status": "processed", "created": 0, "unit_ids": [],
                              "reason": "installation_unavailable"}
        add.assert_not_called()
        query = {"workspace": str(tmp_path), "query": "test"}
        assert "items" in restarted.call("experience", query)
        step_policy(home, updated, capture="all", project=install.project)
        restarted.call("experience", queued, install_id=install.install_id)
        add.assert_called_once()
        assert add.call_args.args[1].space == install.project
    finally:
        restarted.close()


def test_queued_experience_cannot_reconnect_after_restart(http_memory, tmp_path, monkeypatch):
    home = http_memory.home
    launch = http_memory.call("ensure", {"workspace": str(tmp_path)})
    queued = _queued_trajectory(tmp_path, launch)
    install_id = launch["install_id"]
    _update_record(home, _workspace_install(http_memory, tmp_path), capture="off")
    http_memory.close()
    disconnect(home, install_id)
    record = home.installs_dir / install_id / "install.json"
    before = record.read_bytes()
    restarted = HTTPMemory(home.root)
    try:
        add = Mock(return_value=[])
        monkeypatch.setattr(restarted.runtime.api, "add", add)
        result = restarted.call("experience", queued, install_id=install_id)
        add.assert_not_called()
        assert result["status"] == "processed" and result["created"] == 0
        assert result["reason"] == "installation_unavailable"
        assert record.read_bytes() == before
        assert select_install(home, "autoswarm", install_id=install_id) is None
    finally:
        restarted.close()


def test_queued_experience_cannot_create_or_switch_installation(http_memory, tmp_path, monkeypatch):
    original = tmp_path / "original"
    other = tmp_path / "other"
    launch = http_memory.call("ensure", {"workspace": str(original)})
    install_id = launch["install_id"]
    add = Mock(return_value=[])
    monkeypatch.setattr(http_memory.runtime.api, "add", add)
    targets = [(other, install_id), (original, "autoswarm-missing"), (original, None)]
    for workspace, target in targets:
        payload = _queued_trajectory(workspace, launch)
        response = http_memory.call("experience", payload, install_id=target)
        assert response["reason"] == "installation_unavailable"
        assert response["created"] == 0 and response["unit_ids"] == []
    assert select_install(http_memory.home, "autoswarm", project_root=str(other.resolve())) is None
    other_id = http_memory.call("ensure", {"workspace": str(other)})["install_id"]
    assert other_id != install_id
    payload = _queued_trajectory(other, launch)
    response = http_memory.call("experience", payload, install_id=install_id)
    assert response["reason"] == "installation_unavailable"
    _update_record(http_memory.home, _workspace_install(http_memory, original), project="changed")
    payload = _queued_trajectory(original, launch)
    response = http_memory.call("experience", payload, install_id=install_id)
    assert response["reason"] == "installation_unavailable"
    add.assert_not_called()


@pytest.mark.parametrize("capture", ["off", "task"])
def test_queued_experience_obeys_current_capture_policy(
    http_memory, tmp_path, monkeypatch, capture,
):
    workspace = str(tmp_path)
    launch = http_memory.call("ensure", {"workspace": workspace})
    install = _workspace_install(http_memory, tmp_path)
    assert install.capture == "all"
    queued = _queued_trajectory(workspace, launch)
    api = http_memory.runtime.api
    add = Mock(return_value=[])
    monkeypatch.setattr(api, "add", add)
    _update_record(http_memory.home, install, capture=capture)
    for _ in range(2):
        result = http_memory.call("experience", queued, install_id=launch["install_id"])
        add.assert_not_called()
        assert result["status"] == "processed"
        assert result["created"] == 0 and result["unit_ids"] == []
        assert result["reason"] == "capture_disabled"
    with pytest.raises(ValidationError):
        http_memory.call("experience", {**queued, "capture": "all"}, install_id=install.install_id)
    query = {"workspace": workspace, "query": "Run tests"}
    search = Mock(wraps=api.search)
    monkeypatch.setattr(api, "search", search)
    assert "items" in http_memory.call("experience", query)
    search.assert_called_once()
    add.assert_not_called()
    _update_record(http_memory.home, install, capture="all")
    http_memory.call(
        "experience", {**queued, "trajectory_id": "new_turn"}, install_id=install.install_id,
    )
    add.assert_called_once()


def test_trajectory_cannot_override_http_scope_or_success(http_memory, tmp_path):
    with pytest.raises(ValidationError):
        http_memory.call(
            "experience", {"workspace": str(tmp_path), "scope": {}, "external_score": 1},
        )


def test_portal_can_list_shared_experiences_after_contributor_upgrade(http_memory, tmp_path):
    from pathlib import Path

    import httpx

    from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Segment
    from jiuwen_memory_entry.local.install import InstanceRef, step_install_id, step_token
    from tests.support.whitebox import private

    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    http_memory.call("ensure", {"workspace": str(first)})
    install = step_install_id(
        http_memory.home, "autoswarm", capture="all", project=second.name, org="local",
        instance=InstanceRef("autoswarm", str(Path.home().resolve()),
                             project_root=str(second.resolve())),
    )
    http_memory.runtime.space_maintenance.ensure_membership(
        "local", "autoswarm-experience", install.actor,
    )
    scope = Scope(org="local", space="autoswarm-experience")
    security = http_memory.runtime.authenticate(
        Credentials(api_key=step_token(http_memory.home, install)),
    )
    with pytest.raises(PermissionDeniedError):
        http_memory.runtime.api.list(scope, security=security, memory_types=["experience"])
    unit = MemoryUnit(
        id="shared-lesson", scope=scope, tier=MemoryTier.PROCEDURAL,
        segments=[Segment(content="Run project checks before accepting the result")],
        system_metadata={"memory_type": "experience", "memory_class": "experience_memory",
                         "author_principal": "system:experience", "category": "development",
                         "collective.shareable": True},
    )
    private(private(http_memory.runtime.api, "_engine"), "_domain_store").add(scope, [unit])
    # Existing contributors can recall experience, but direct list/get requires editor.
    url = http_memory.call("portal", {"workspace": str(second)})["url"]
    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    with httpx.Client(base_url=origin, trust_env=False) as browser:
        bootstrap = browser.post(
            "/portal/api/bootstrap",
            json={"token": parse_qs(parts.fragment)["access"][0], "embedded": True},
            headers={"Origin": origin},
        )
        assert bootstrap.status_code == 200, bootstrap.text
        headers = {
            "Origin": origin, "X-Memory-Portal-Browser": "1",
            "X-Memory-Portal-Session": bootstrap.json()["session_token"],
        }
        response = browser.post("/v1/experience_list", json={}, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["available"] is True
        assert [item["id"] for item in response.json()["items"]] == [unit.id]
        detail = browser.post("/v1/experience_get", json={"unit_id": unit.id}, headers=headers)
        assert detail.status_code == 200, detail.text
        assert detail.json()["content"] == unit.content


def test_selected_model_persists_and_portal_override_survives_restart(tmp_path, monkeypatch):
    from jiuwen_memory_adapter.autoswarm import model_defaults

    home = MemoryHome(tmp_path / "memory")
    init_home(home, document_root=tmp_path / "documents",
              model=ModelSettings(use_hashing_embedder=True))
    settings = _settings(home)
    settings["memory_api"]["globals"]["watch_document"] = False
    _write_settings(home, settings)
    changes = {
        "llm.default.target": "openai",
        "llm.default.params.llm_base_url": "https://model.invalid/v1",
        "llm.default.params.llm_model": "selected",
        "llm.default.params.llm_api_key": "synthetic-private-key",
    }
    resolve = Mock(return_value=changes)
    monkeypatch.setattr(model_defaults, "resolve_model_defaults", resolve)
    source = {"provider": "jiuwen", "selection": "selected#2", "python": ["native-python"]}
    first = HTTPMemory(home.root)
    try:
        request = {"workspace": str(tmp_path), "host_session_id": "main", "turn_id": "one",
                   "prompt": "继续"}
        recalled = first.call("recall", request, model_source=source)
        token = _install_token(first, recalled["install_id"])
        security = first.runtime.authenticate(Credentials(api_key=token))
        view = first.runtime.configuration.read(security=security)
        assert "synthetic-private-key" not in home.service_config.read_text(encoding="utf-8")
        fields = {item["key"]: item for item in view["fields"]}
        assert fields["llm.default.params.llm_model"]["base"] == "selected"
        first.runtime.configuration.save(
            view["version"], {**changes, "llm.default.params.llm_model": "portal-selected"},
            security=security,
        )
        first.call("recall", {**request, "turn_id": "two"}, model_source=source)
        assert resolve.call_count == 1
    finally:
        first.close()
        gc.collect()
    restarted = HTTPMemory(home.root)
    try:
        launch = restarted.call("ensure", {"workspace": str(tmp_path)})
        token = _install_token(restarted, launch["install_id"])
        security = restarted.runtime.authenticate(Credentials(api_key=token))
        view = restarted.runtime.configuration.read(security=security)
        fields = {item["key"]: item for item in view["fields"]}
        assert fields["llm.default.params.llm_model"]["effective"] == "portal-selected"
        assert resolve.call_count == 1
    finally:
        restarted.close()
        gc.collect()
