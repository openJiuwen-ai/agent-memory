"""Recall decisions: project, binding, pending record and recall budget (F17 D8)."""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import threading
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory_entry.local.hooks import (
    CaptureRequest,
    HookService,
    InstallPolicy,
    RecallExecutor,
    RecallRequest,
)
from jiuwen_memory_entry.local.profile import explicit_user_profile_fact, explicit_work_location
from jiuwen_memory_entry.local.turns import PendingTurn, Selection, TurnKey, TurnStore

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(("prompt", "expected"), [
    ("我的工作地点在深圳", "我的工作地点在深圳"),
    ("我的工作所在地是深圳。", "我的工作地点在深圳"),
    ("我的工作地点在深圳吗？", None),
    ("我的工作地点在深圳还是广州", None),
    ("他的工作地点在深圳", None),
    ("请总结：我的工作地点在深圳", None),
])
def test_only_explicit_first_person_work_locations_are_profile_facts(prompt, expected):
    assert explicit_work_location(prompt) == expected


@pytest.mark.parametrize(("prompt", "expected"), [
    ("我喜欢吃西瓜", "我喜欢吃西瓜"),
    ("我喜欢西瓜。", "我喜欢西瓜"),
    ("我可能喜欢吃西瓜", None),
    ("你喜欢吃西瓜吗", None),
    ("我喜欢吃西瓜，也喜欢草莓", "我喜欢吃西瓜"),
    ("我的工作地点在北京，我喜欢吃豆汁", "我的工作地点在北京；我喜欢吃豆汁"),
])
def test_only_explicit_first_person_preferences_are_profile_facts(prompt, expected):
    assert explicit_user_profile_fact(prompt) == expected


def test_autoswarm_captures_explicit_profile_fact_if_recall_created_no_pending(
    tmp_path, monkeypatch,
):
    actor = Scope(org="local", agent="autoswarm-0123456789abcdef")
    service, store = _service(
        tmp_path, FakeApi(), capture="all", actor=actor, host="autoswarm",
        write_captured_user_profile=Mock(),
    )
    captured = {}

    def advance(_security, operation):
        captured["operation"] = operation
        return type("Result", (), {"status": "committed"})()

    monkeypatch.setattr(service, "_advance", advance)
    result = service.capture(
        None, CaptureRequest("session-1", "turn-1", "我喜欢吃西瓜", "收到", user_input=True),
    )

    assert result.status == "committed"
    assert captured["operation"].request["payload"]["content"] == "我喜欢吃西瓜"
    assert store.get_pending(TurnKey("autoswarm-1", "p1", "session-1", "turn-1")) is None


def test_autoswarm_root_user_fact_uses_user_profile_even_in_team_scene(tmp_path):
    actor = Scope(org="local", user="alice")
    service, _ = _service(
        tmp_path, FakeApi(), capture="all", actor=actor, host="autoswarm",
        scene_backend=object(), write_captured_user_profile=Mock(),
    )
    scene = {
        "name": "team", "project": "p1", "agent": "main_agent", "session": "",
        "coordinates": {"project": "p1", "team": "workspace-team"}, "background": False,
    }
    pending = PendingTurn(
        key=TurnKey("autoswarm-1", "p1", "session-1", "turn-1"),
        task_id="", binding_id="", user_text="我的工作地点在南京", expires_at=0, scene=scene,
    )

    write = service._ordinary_write(
        "p1", pending,
        CaptureRequest("session-1", "turn-1", "我的工作地点在南京", "收到", user_input=True),
    )

    assert write["verb"] == "add"
    assert write["payload"] == {"content": "我的工作地点在南京", "captured_user_profile": True}
    assert write["scope"] == {
        "org": "local", "space": "p1", "user": "alice", "agent": "", "session": "",
    }
    assert write["coordinates"] is None


def test_autoswarm_reads_user_profile_from_authenticated_install_scope():
    from jiuwen_memory.api import Surface, new_request_context
    from jiuwen_memory.common.security.types import AuthContext
    from jiuwen_memory_adapter.autoswarm.conversation import recall_user_profile

    actor = Scope(org="local", agent="autoswarm-0123456789abcdef")
    security = new_request_context(
        AuthContext(actor=actor, auth_method="local_token"), surface=Surface.INTERNAL,
    )
    api = Mock(spec=["list"])
    api.list.return_value = SimpleNamespace(items=[SimpleNamespace(
        id="user-profile-1", segments=[SimpleNamespace(content="我的工作地点在南京")],
    )])

    profile = recall_user_profile(api, security, "project-a")

    assert profile == [{"unit_id": "user-profile-1", "content": "我的工作地点在南京"}]
    api.list.assert_called_once()
    args, kwargs = api.list.call_args
    assert args == (Scope(org="local", space="project-a", agent=actor.agent),)
    assert kwargs["filters"] == {"system_metadata.memory_class": {"eq": "user_profile"}}
    assert kwargs["security"] is security
    assert security.auth.actor == actor
    assert security.surface is Surface.INTERNAL


class Item:
    def __init__(self, unit_id, content):
        self.unit_id = unit_id
        self.content = content


class View:
    def __init__(self, items, paths=None, gaps=None, view_meta=None):
        self.items = items
        self.paths = paths or []
        self.gaps = gaps or []
        self.view_meta = view_meta or {"mode": "continuity"}


class FakeApi:
    def __init__(self, tasks=None, bindings=None, view=None, description=None):
        self.tasks = tasks or []
        self.bindings = bindings or []
        self.view = view or View([Item("u1", "hello")])
        self.description = description or []
        self.searches = []

    def continuity_task(self, scope, request, *, security):
        if request.operation == "find":
            if request.connector_id:
                return {"tasks": list(self.tasks)}
            return {"tasks": list(self.description)}
        if request.operation == "get":
            return {"task_id": request.task_id, "bindings": list(self.bindings)}
        raise AssertionError(request.operation)

    def search(self, query, context, *, security, **kwargs):
        _ = security
        self.searches.append(
            {
                "query": query,
                "task_id": kwargs.get("task_id"),
                "duty": kwargs.get("duty"),
                "top_k": kwargs.get("top_k", 10),
                "space": context.scope.space,
                "extensions": dict(context.extensions),
                "filters": kwargs.get("filters"),
            }
        )
        return self.view


def _service(tmp_path, api, **options):
    projects = tuple(options.get("projects", ("p1",)))
    project = options.get("project", "p1")
    store = TurnStore(tmp_path / "turns.db")
    host = options.get("host", "")
    install_id = f"{host or 'codex'}-1"
    policy = InstallPolicy(
        install_id=install_id,
        connector_id=install_id,
        host=host,
        capture=options.get("capture", "task"),
        fixed_project=project if len(projects) == 1 else None,
        projects=projects,
        org="local",
        actor=options.get("actor"),
    )
    return HookService(
        api,
        store,
        policy,
        scene_backend=options.get("scene_backend"),
        write_captured_user_profile=options.get("write_captured_user_profile"),
        shared_project_recall_allowed=options.get("shared_project_recall_allowed"),
    ), store


def _request(**overrides):
    values = {"host_session_id": "s1", "turn_id": "t1", "prompt": "how do I fix it"}
    values.update(overrides)
    return RecallRequest(**values)


def test_single_binding_recalls_and_creates_pending(tmp_path):
    api = FakeApi(tasks=[{"task_id": "task-a", "match_type": "context_exact"}],
                  bindings=[{"binding_id": "b1", "connector_id": "codex-1",
                             "context_id": "s1", "active": True}])
    service, store = _service(tmp_path, api)
    result = service.recall(None, _request())
    assert result.status == "ok"
    assert result.view["items"][0]["content"] == "hello"
    assert api.searches[0]["task_id"] == "task-a"
    pending = store.get_pending(TurnKey("codex-1", "p1", "s1", "t1"))
    assert pending is not None and pending.user_text == "how do I fix it"


def test_capture_off_does_not_store_user_text(tmp_path):
    api = FakeApi(tasks=[{"task_id": "task-a", "match_type": "context_exact"}],
                  bindings=[{"binding_id": "b1", "connector_id": "codex-1",
                             "context_id": "s1", "active": True}])
    service, store = _service(tmp_path, api, capture="off")
    service.recall(None, _request())
    assert store.get_pending(TurnKey("codex-1", "p1", "s1", "t1")) is None


def test_unbound_shows_notice_and_candidates_without_pending(tmp_path):
    api = FakeApi(description=[{"task_id": "task-z", "title": "other"}])
    service, store = _service(tmp_path, api)
    result = service.recall(None, _request())
    assert result.status == "unbound"
    assert "will not be saved" in result.notice
    assert result.candidates[0]["task_id"] == "task-z"
    assert store.get_pending(TurnKey("codex-1", "p1", "s1", "t1")) is None


def test_capture_all_stages_unbound_turn_with_credential_filtered_recall(tmp_path):
    api = FakeApi(description=[{"task_id": "task-z", "title": "other"}])
    service, store = _service(tmp_path, api, capture="all")
    result = service.recall(None, _request())
    assert result.status == "unbound"
    assert result.candidates[0]["task_id"] == "task-z"
    assert api.searches[0]["filters"] == {
        "system_metadata.is_credential": {"ne": "true"},
        "system_metadata.memory_class": {"not_in": ["team_memory", "user_profile"]},
    }
    pending = store.get_pending(TurnKey("codex-1", "p1", "s1", "t1"))
    assert pending and not pending.task_id and pending.user_text == "how do I fix it"


def test_scene_recall_keeps_rendered_view_as_one_injected_block(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.capture_filter import clean_answer
    from jiuwen_memory_entry.local.hosts import swarm_hook_scene as hook_scene

    rendered = "## Recall\n- OK\n- 1"

    async def fake_recall_scene(*_args, **_kwargs):
        return rendered

    monkeypatch.setattr(hook_scene, "recall_scene", fake_recall_scene)
    service, store = _service(tmp_path, FakeApi(), capture="all", scene_backend=hook_scene)
    scene = {
        "name": "code", "project": "p1", "agent": "main_agent", "session": "",
        "coordinates": {}, "background": False,
    }

    result = service.recall(None, _request(scene=scene))

    assert result.view == {"text": rendered}
    pending = store.get_pending(TurnKey("codex-1", "p1", "s1", "t1"))
    assert pending is not None
    assert pending.injected == (rendered,)
    answer = "OK, that is correct. The answer is 1."
    assert clean_answer(answer, injected=pending.injected) == answer
    assert clean_answer(rendered, injected=pending.injected) == ""


@pytest.mark.parametrize("allowed", [True, False])
def test_scene_recall_enables_shared_scope_only_when_service_allows_it(
    tmp_path, monkeypatch, allowed,
):
    from jiuwen_memory_entry.local.hosts import swarm_hook_scene as hook_scene

    enabled = []

    async def fake_recall_scene(_api, _security, _request, recall_options):
        enabled.append(recall_options.shared_project)
        return ""

    monkeypatch.setattr(hook_scene, "recall_scene", fake_recall_scene)
    service, _ = _service(
        tmp_path,
        FakeApi(),
        scene_backend=hook_scene,
        shared_project_recall_allowed=lambda _security, _scope: allowed,
    )
    scene = {
        "name": "code", "project": "p1", "agent": "main_agent", "session": "",
        "coordinates": {}, "background": False,
    }

    service.recall(None, _request(scene=scene))

    assert enabled == [allowed]


def test_capture_all_does_not_treat_unresolved_binding_as_unbound(tmp_path):
    api = FakeApi(tasks=[{"task_id": "task-a"}])
    service, store = _service(tmp_path, api, capture="all")
    with pytest.raises(ValidationError, match="binding could not be confirmed"):
        service.recall(None, _request())
    assert store.get_pending(TurnKey("codex-1", "p1", "s1", "t1")) is None
    assert api.searches == []


def test_capture_off_recalls_both_installation_and_project_memories(tmp_path):
    class ScopedApi(FakeApi):
        def search(self, query, context, **kwargs):
            unit_id = "personal" if context.scope.agent else "shared"
            return View([Item(unit_id, unit_id), Item("duplicate", "duplicate")])

    service, store = _service(
        tmp_path, ScopedApi(), capture="off", actor=Scope(org="local", agent="codex-1"),
    )
    result = service.recall(None, _request())
    assert {item["unit_id"] for item in result.view["items"]} == {"personal", "shared", "duplicate"}
    assert len(result.view["items"]) == 3
    assert store.get_pending(TurnKey("codex-1", "p1", "s1", "t1")) is None


def test_multiple_bindings_require_selection(tmp_path):
    api = FakeApi(
        tasks=[{"task_id": "a"}, {"task_id": "b"}],
        bindings=[],
    )
    api.bindings = [
        {"binding_id": "b1", "connector_id": "codex-1", "context_id": "s1", "active": True},
        {"binding_id": "b2", "connector_id": "codex-1", "context_id": "s1", "active": True},
    ]

    def get(scope, request, *, security):
        return {"bindings": api.bindings}

    def combined(scope, request, *, security):
        if request.operation == "find":
            return {"tasks": api.tasks}
        return get(scope, request, security=security)

    api.continuity_task = combined
    service, _ = _service(tmp_path, api)
    result = service.recall(None, _request())
    assert result.status == "need_selection"
    assert len(result.candidates) == 2


def test_explicit_selection_is_saved_and_used(tmp_path):
    api = FakeApi(tasks=[{"task_id": "a"}, {"task_id": "b"}])
    api.bindings = [
        {"binding_id": "b1", "connector_id": "codex-1", "context_id": "s1", "active": True},
        {"binding_id": "b2", "connector_id": "codex-1", "context_id": "s1", "active": True},
    ]

    def find(scope, request, *, security):
        return {"tasks": [{"task_id": "a", "binding_id": "b1"},
                          {"task_id": "b", "binding_id": "b2"}]}

    def combined(scope, request, *, security):
        if request.operation == "find":
            return find(scope, request, security=security)
        binding = "b1" if request.task_id == "a" else "b2"
        return {
            "bindings": [
                {"binding_id": binding, "connector_id": "codex-1",
                 "context_id": "s1", "active": True}
            ]
        }

    api.continuity_task = combined
    service, store = _service(tmp_path, api)
    selection = Selection("codex-1", "p1", "s1", "b", "b2")
    result = service.recall(None, _request(selection=selection))
    assert result.status == "ok"
    assert api.searches[0]["task_id"] == "b"
    assert store.get_selection("codex-1", "p1", "s1").task_id == "b"


def test_multiple_projects_need_explicit_project(tmp_path):
    api = FakeApi()
    service, _ = _service(tmp_path, api, projects=("p1", "p2"))
    result = service.recall(None, _request())
    assert result.status == "need_project"
    with pytest.raises(ValidationError):
        service.recall(None, _request(project="other"))


def test_duty_and_top_k_are_forwarded(tmp_path):
    api = FakeApi(tasks=[{"task_id": "t"}],
                  bindings=[{"binding_id": "b", "connector_id": "codex-1",
                             "context_id": "s1", "active": True}])
    service, _ = _service(tmp_path, api)
    service.recall(None, _request(duty="diagnosis", top_k=3))
    call = api.searches[0]
    assert call["duty"] == "diagnosis" and call["top_k"] == 3 and call["space"] == "p1"


def test_view_is_trimmed_to_byte_budget(tmp_path):
    big = View([Item(f"u{i}", "x" * 4000) for i in range(20)])
    api = FakeApi(tasks=[{"task_id": "t"}],
                  bindings=[{"binding_id": "b", "connector_id": "codex-1",
                             "context_id": "s1", "active": True}],
                  view=big)
    service, _ = _service(tmp_path, api)
    result = service.recall(None, _request())
    import json

    assert len(json.dumps(result.view, ensure_ascii=False).encode()) <= 16 * 1024
    assert any(gap.get("code") == "budget_exhausted" for gap in result.view["gaps"])


def test_slow_search_does_not_block_past_the_budget(tmp_path):
    import time

    class SlowApi(FakeApi):
        def search(self, *args, **kwargs):
            time.sleep(0.5)
            return super().search(*args, **kwargs)

    api = SlowApi(tasks=[{"task_id": "t"}],
                  bindings=[{"binding_id": "b", "connector_id": "codex-1",
                             "context_id": "s1", "active": True}])
    service, _ = _service(tmp_path, api)
    service._timeout = 0.05
    started = time.monotonic()
    result = service.recall(None, _request())
    elapsed = time.monotonic() - started
    assert result.view is None
    assert elapsed < 0.4, "recall waited for the slow search to finish"


def test_ordinary_recall_preserves_project_results_on_profile_timeout():
    actor = Scope(org="local", agent="dsh-1")
    security = SimpleNamespace(auth=SimpleNamespace(actor=actor, delegation_id=""))
    policy = InstallPolicy("id", "dsh-1", "off", "p1", ("p1",), "local", actor, "dsh")
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    class SlowProfileApi(FakeApi):
        @staticmethod
        def list(scope, *, security, filters, limit):
            started.set()
            release.wait(3)
            finished.set()
            return SimpleNamespace(items=[])

    with closing(RecallExecutor()) as executor:
        hook = HookService(
            SlowProfileApi(), None, policy, executor=executor, profile_executor=executor,
            timeout=0.2,
        )
        try:
            result = hook.recall(security, _request())
            assert started.is_set() and not finished.is_set()
            assert [item["content"] for item in result.view["items"]] == ["hello"]
        finally:
            release.set()


def test_ordinary_profile_start_failure_preserves_recall_and_releases_slot(monkeypatch):
    actor = Scope(org="local", agent="dsh-1")
    policy = InstallPolicy("id", "dsh-1", "off", "p1", ("p1",), "local", actor, "dsh")
    start = threading.Thread.start

    def fail_first(thread):
        monkeypatch.setattr(threading.Thread, "start", start)
        raise RuntimeError("cannot start worker")

    with closing(RecallExecutor(max_workers=1)) as executor:
        hook = HookService(FakeApi(), None, policy, executor=executor, profile_executor=executor)
        monkeypatch.setattr(threading.Thread, "start", fail_first)
        result = hook.recall(None, _request())
        assert [item["content"] for item in result.view["items"]] == ["hello"]


def test_ordinary_profile_merge_deduplicates_and_preserves_source_view():
    actor = Scope(org="local", agent="dsh-1")
    policy = InstallPolicy("id", "dsh-1", "off", "p1", ("p1",), "local", actor, "dsh")
    view = View([SimpleNamespace(unit_id="known", score=0.2, content="original")])
    profiles = Mock(spec=RecallExecutor)
    profiles.start.return_value.wait.return_value = [
        {"unit_id": "duplicate", "score": 0.9, "content": "original"},
        {"unit_id": "known", "score": 0.9, "content": "old"},
        {"unit_id": "own", "score": 0.8, "content": "profile"},
        {"unit_id": "extra", "score": 0.1, "content": "other"},
    ]
    hook = HookService(FakeApi(view=view), None, policy, profile_executor=profiles)
    result = hook.recall(None, _request(top_k=2))
    assert [item["unit_id"] for item in result.view["items"]] == ["own", "known"]
    assert [item.unit_id for item in view.items] == ["known"]


@pytest.mark.parametrize("top_k", [None, 2])
def test_ordinary_recall_keeps_separate_experience_slots(top_k):
    actor = Scope(org="local", agent="dsh-1")
    policy = InstallPolicy("id", "dsh-1", "off", "p1", ("p1",), "local", actor, "dsh")
    security = SimpleNamespace(auth=SimpleNamespace(actor=actor, delegation_id=""))
    ordinary = [
        SimpleNamespace(unit_id=f"m{i}", content=f"fact{i}", score=0.7 - i / 100)
        for i in range(10)
    ]
    lessons = [
        SimpleNamespace(unit_id=f"e{i}", content=f"tip{i}", score=1 - i / 5)
        for i in range(6)
    ]

    class RecallApi(FakeApi):
        def search(self, query, context, *, security, top_k, **kwargs):
            if context.extensions.get("memory_type") == "experience":
                # The Hook must enforce its own limit even if a backend returns extra hits.
                return View(lessons)
            return View(ordinary[:top_k])

    profiles = Mock(spec=RecallExecutor)
    profiles.start.return_value.wait.return_value = [
        {"unit_id": "profile", "score": 0.9, "content": "preference"},
    ]
    hook = HookService(
        RecallApi(), None, policy, profile_executor=profiles, experience_enabled=True,
    )
    result = hook.recall(security, _request(top_k=top_k))
    expected = ["profile", *(item.unit_id for item in ordinary[:(top_k or 10) - 1])]
    expected.extend(item.unit_id for item in lessons[:top_k or 5])
    assert [item["unit_id"] for item in result.view["items"]] == expected, (
        "普通记忆与画像共用条数，经验独立追加，两组分数不互相挤占"
    )


def test_recall_executor_bounds_slow_workers_and_drains():
    executor = RecallExecutor(max_workers=1)
    gate = threading.Event()
    assert executor.run(lambda: gate.wait(1), 0.01) is None
    assert executor.run(lambda: "second", 0.05) is None, "no second slot while slow"
    gate.set()
    executor.close()


@pytest.mark.parametrize(("scene", "extensions"), [
    (None, {"coords": {"project": "p1"}}),
    ({"name": "agent", "project": ""}, {}),
    ({"name": "agent"}, {}),
    ({"name": "code", "project": "repo-a"}, {"coords": {"project": "repo-a"}}),
])
def test_bound_task_recall_forwards_project_coords_and_credential_filter(
    tmp_path, scene, extensions,
):
    api = FakeApi(
        tasks=[{"task_id": "task-a", "match_type": "context_exact"}],
        bindings=[{"binding_id": "b1", "connector_id": "codex-1",
                   "context_id": "s1", "active": True}],
    )
    from jiuwen_memory_entry.local.hosts import swarm_hook_scene

    service, _ = _service(tmp_path, api, scene_backend=swarm_hook_scene)
    result = service.recall(None, _request(scene=scene))
    assert result.status == "ok"
    assert api.searches[0]["space"] == "p1"
    assert api.searches[0]["filters"] == {
        "system_metadata.is_credential": {"ne": "true"},
        "system_metadata.memory_class": {"not_in": ["team_memory", "user_profile"]},
    }
    assert api.searches[0]["extensions"] == extensions


def test_task_uses_host_specific_recall_project(tmp_path):
    class AlternateHost:
        @staticmethod
        def resolve_recall_project(scene):
            return scene["workspace"]

    api = FakeApi(
        tasks=[{"task_id": "task-a", "match_type": "context_exact"}],
        bindings=[{"binding_id": "b1", "connector_id": "codex-1",
                   "context_id": "s1", "active": True}],
    )
    service, _ = _service(tmp_path, api, scene_backend=AlternateHost())
    service.recall(None, _request(scene={"workspace": "other", "background": True}))
    assert api.searches[0]["space"] == "p1"
    assert api.searches[0]["extensions"] == {"coords": {"project": "other"}}


def test_bound_task_recall_with_scene_appends_deduped_profile_and_tracks_injected(
    tmp_path, monkeypatch,
):
    from jiuwen_memory_entry.local.hosts import swarm_hook_scene as hook_scene

    captured = []

    def fake_start_profile(api, security, scope, scene, options):
        _ = (api, security, options)
        captured.append((scope, scene))
        return lambda _deadline: [
            {"unit_id": "u1", "content": "hello", "view": {"discovery": "user_profile"}},
            {
                "unit_id": "prof-1",
                "content": "prefers dark mode",
                "view": {"discovery": "user_profile", "kind": "profile", "common": True},
            },
            {
                "unit_id": "dreaming:user_profile.md",
                "content": "## Dreaming user profile\nconcise answers",
                "view": {"discovery": "dreaming_profile", "kind": "profile", "common": True},
            },
        ]

    monkeypatch.setattr(hook_scene, "start_task_profile", fake_start_profile)
    api = FakeApi(
        tasks=[{"task_id": "task-a", "match_type": "context_exact"}],
        bindings=[{"binding_id": "b1", "connector_id": "codex-1",
                   "context_id": "s1", "active": True}],
    )
    service, store = _service(
        tmp_path,
        api,
        capture="all",
        actor=Scope(org="local", user="swarm-1"),
        scene_backend=hook_scene,
    )
    scene = {
        "name": "agent", "project": "p1", "agent": "main_agent", "session": "s1",
        "coordinates": {}, "background": False,
    }
    result = service.recall(None, _request(scene=scene))

    assert result.status == "ok"
    assert [item["unit_id"] for item in result.view["items"]] == [
        "u1", "prof-1", "dreaming:user_profile.md",
    ]
    assert captured[0][0] == Scope(
        org="local", space="p1", user="swarm-1", agent="main_agent", session="s1",
    )
    pending = store.get_pending(TurnKey("codex-1", "p1", "s1", "t1"))
    assert pending is not None
    assert "prefers dark mode" in pending.injected
    assert "## Dreaming user profile\nconcise answers" in pending.injected


def test_bound_task_background_scene_skips_profile_enrichment(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import swarm_hook_scene as hook_scene

    called = False

    def fake_start_profile(*_args, **_kwargs):
        nonlocal called
        called = True
        return lambda _deadline: [{"unit_id": "prof-1", "content": "should not run"}]

    monkeypatch.setattr(hook_scene, "start_task_profile", fake_start_profile)
    api = FakeApi(
        tasks=[{"task_id": "task-a", "match_type": "context_exact"}],
        bindings=[{"binding_id": "b1", "connector_id": "codex-1",
                   "context_id": "s1", "active": True}],
    )
    service, _ = _service(tmp_path, api, capture="all", scene_backend=hook_scene)
    scene = {
        "name": "agent", "project": "p1", "agent": "main_agent", "session": "s1",
        "coordinates": {}, "background": True,
    }
    result = service.recall(None, _request(scene=scene))
    assert result.status == "ok"
    assert not called


def test_bound_task_recall_runs_profile_concurrently_within_timeout_and_does_not_mutate_view(
    tmp_path, monkeypatch,
):
    import time

    from jiuwen_memory_entry.local.hosts import swarm_hook_scene as hook_scene

    original_items = [{"unit_id": "u1", "content": "hello"}]

    class _SlowSearchApi(FakeApi):
        def search(self, query, context, *, security, **kwargs):
            _ = security
            time.sleep(0.15)
            self.searches.append({
                "query": query, "scope": context.scope, "extensions": context.extensions, **kwargs,
            })
            return {"items": original_items, "gaps": []}

    def slow_start_profile(_api, _security, _scope, _scene, options):
        pending = options.profile_executor.start(
            lambda: (time.sleep(0.15), [{"unit_id": "prof-1", "content": "concise style"}])[1]
        )
        return lambda deadline: (
            pending.wait(max(0.0, deadline - time.monotonic())) if pending is not None else []
        ) or []

    monkeypatch.setattr(hook_scene, "start_task_profile", slow_start_profile)
    api = _SlowSearchApi(
        tasks=[{"task_id": "task-a", "match_type": "context_exact"}],
        bindings=[{"binding_id": "b1", "connector_id": "codex-1",
                   "context_id": "s1", "active": True}],
    )
    policy = InstallPolicy(
        install_id="codex-1", connector_id="codex-1", capture="all",
        fixed_project="p1", projects=("p1",), org="local",
        actor=Scope(org="local", user="swarm-1"),
    )
    store = TurnStore(tmp_path / "turns.db")
    service = HookService(
        api, store, policy, timeout=0.50, scene_backend=hook_scene,
    )
    scene = {
        "name": "agent", "project": "p1", "agent": "main_agent", "session": "s1",
        "coordinates": {}, "background": False,
    }
    try:
        started = time.monotonic()
        result = service.recall(None, _request(scene=scene))
        elapsed = time.monotonic() - started
    finally:
        store.close()

    assert result.status == "ok"
    assert [item["unit_id"] for item in result.view["items"]] == ["u1", "prof-1"]
    assert elapsed < 0.28, f"profile 应与 search 并发执行而非串行叠加: elapsed={elapsed:.3f}s"
    assert len(original_items) == 1, "不得原地修改 _search 返回的 view['items']"


def test_bound_task_recall_preserves_fast_profile_leg_on_real_scene_timeout(
    tmp_path, monkeypatch,
):
    """真实 HookService + swarm_hook_scene 装配下，慢 dreaming 超时不丢快速 USER.md 且不超预算。"""
    import time

    from jiuwen_memory.common.security import internal_context
    from jiuwen_memory_entry.local.hosts import swarm_hook_scene as hook_scene
    from tests.support.scoped_authenticator import ScopedAuthenticator

    release = threading.Event()
    actor = Scope(org="local", user="swarm-1")
    security = internal_context(ScopedAuthenticator(actor))

    class _SlowDreamingApi(FakeApi):
        @staticmethod
        def read_md_file(context, md_filename, *, whole_document=False, security=None):
            _ = (context, md_filename, whole_document, security)
            release.wait(2.0)
            return {"body": "too late"}

    def fast_invoke(_api, verb, payload, _security):
        assert verb == "read_md_file" and payload["md_filename"] == "USER.md"
        return [{"id": "prof-fast", "segments": [{"content": "prefers concise notes"}]}]

    monkeypatch.setattr(hook_scene, "invoke_api", fast_invoke)
    api = _SlowDreamingApi(
        tasks=[{"task_id": "task-a", "match_type": "context_exact"}],
        bindings=[{"binding_id": "b1", "connector_id": "codex-1",
                   "context_id": "s1", "active": True}],
    )
    policy = InstallPolicy(
        install_id="codex-1", connector_id="codex-1", capture="all",
        fixed_project="p1", projects=("p1",), org="local", actor=actor,
    )
    store = TurnStore(tmp_path / "turns.db")
    service = HookService(
        api, store, policy, timeout=0.18, scene_backend=hook_scene,
    )
    scene = {
        "name": "agent", "project": "p1", "agent": "main_agent", "session": "s1",
        "coordinates": {}, "background": False,
    }
    try:
        started = time.monotonic()
        result = service.recall(security, _request(scene=scene))
        elapsed = time.monotonic() - started
    finally:
        release.set()
        store.close()

    assert result.status == "ok"
    assert [item["unit_id"] for item in result.view["items"]] == ["u1", "prof-fast"], (
        "慢 Dreaming 超时不得连带丢弃已成功的 USER.md"
    )
    assert elapsed < 0.25, f"总阻塞不得突破 timeout 预算: elapsed={elapsed:.3f}s"


def test_merge_task_profile_trim_view_respects_byte_limit_and_deduplicates_budget_gap():
    """P2 回归：边缘 16 KiB 视图合并画像裁剪后严格 <= 16 KiB，且不重复追加 budget_exhausted。"""
    import json

    from jiuwen_memory_entry.local.hooks import VIEW_BYTE_LIMIT

    base_view = {
        "items": [
            {"unit_id": "u1", "content": "a" * 16150},
            {"unit_id": "u2", "content": "b" * 110},
        ],
        "gaps": [],
    }
    base_size = len(json.dumps(base_view, ensure_ascii=False).encode("utf-8"))
    assert VIEW_BYTE_LIMIT - 100 <= base_size <= VIEW_BYTE_LIMIT

    merged = HookService._merge_task_profile(
        base_view, [{"unit_id": "prof-1", "content": "c" * 200}],
    )
    merged_size = len(json.dumps(merged, ensure_ascii=False).encode("utf-8"))
    assert merged_size <= VIEW_BYTE_LIMIT, f"裁剪后含提示不得超过 16 KiB: {merged_size}"
    budget_gaps = [g for g in merged["gaps"] if g.get("code") == "budget_exhausted"]
    assert len(budget_gaps) == 1
    assert base_view["gaps"] == [], "不得原地修改原视图 gaps"

    # 二次触发合并超限时不得重复追加 budget_exhausted
    merged_again = HookService._merge_task_profile(
        merged, [{"unit_id": "prof-2", "content": "d" * 400}],
    )
    assert len(json.dumps(merged_again, ensure_ascii=False).encode("utf-8")) <= VIEW_BYTE_LIMIT
    assert [g for g in merged_again["gaps"] if g.get("code") == "budget_exhausted"] == budget_gaps


def test_bound_task_recall_timeout_preserves_completed_profile_without_extra_wait(tmp_path):
    """主检索超时返回 None 时，应零额外等待收割已完成的画像并返回降级视图。"""
    import time

    class _SlowSearchApi(FakeApi):
        def search(self, *args, **kwargs):
            time.sleep(0.4)
            return super().search(*args, **kwargs)

    class _FastProfileSceneBackend:
        @staticmethod
        def resolve_recall_project(scene):
            return scene.get("project", "")

        @staticmethod
        def scene_scope(actor, project, _scene):
            return Scope(org=actor.org, space=project, user=actor.user)

        @staticmethod
        def start_task_profile(_api, _security, _scope, _scene, options):
            pending = options.profile_executor.start(
                lambda: [
                    {
                        "unit_id": "prof-fast",
                        "content": "user prefers concise Chinese notes",
                        "view": {"discovery": "user_profile", "kind": "profile", "common": True},
                    }
                ]
            )

            def _collect(deadline: float):
                return (
                    pending.wait(max(0.0, deadline - time.monotonic()))
                    if pending is not None
                    else []
                ) or []

            return _collect

    api = _SlowSearchApi(
        tasks=[{"task_id": "task-a", "match_type": "context_exact"}],
        bindings=[{
            "binding_id": "b1", "connector_id": "codex-1", "context_id": "s1", "active": True,
        }],
    )
    store = TurnStore(tmp_path / "turns.db")
    policy = InstallPolicy("codex-1", "codex-1", "all", "p1", ("p1",), "local")
    service = HookService(
        api,
        store,
        policy,
        timeout=0.08,
        scene_backend=_FastProfileSceneBackend(),
        profile_executor=RecallExecutor(max_workers=2),
    )
    scene = {
        "name": "agent", "project": "p1", "agent": "a1", "session": "s1",
        "coordinates": {}, "background": False,
    }
    try:
        started = time.monotonic()
        result = service.recall(None, _request(scene=scene))
        elapsed = time.monotonic() - started
        pending_turn = store.get_pending(TurnKey("codex-1", "p1", "s1", "t1"))
    finally:
        store.close()

    assert result.status == "ok"
    assert isinstance(result.view, dict), "主检索超时但画像已完成时不应丢弃画像返回 None"
    assert [item["unit_id"] for item in result.view["items"]] == ["prof-fast"]
    assert any(gap.get("code") == "search_timeout" for gap in result.view.get("gaps", []))
    assert pending_turn is not None
    assert "user prefers concise Chinese notes" in pending_turn.injected
    assert elapsed < 0.25, f"收割已完成画像不得追加阻塞: elapsed={elapsed:.3f}s"


def test_trim_view_enforces_byte_limit_when_paths_or_gaps_overflow():
    """_trim_view 在 paths/gaps/trajectory/view_meta 自身超 16 KiB 时仍严格守住上限。"""
    import json

    from jiuwen_memory_entry.local.hooks import VIEW_BYTE_LIMIT, _trim_view

    # 1. paths 超限：清空 items 后继续裁剪 paths 与辅助字段，返回结果严格 <= 16 KiB
    oversized_paths_view = {
        "items": [{"unit_id": "u1", "content": "small item"}],
        "paths": [{"edge": "p" * 2000} for _ in range(12)],
        "trajectory": [{"step": "t" * 4000}],
        "view_meta": {"summary": "m" * 4000},
        "gaps": [],
    }
    trimmed_paths = _trim_view(oversized_paths_view)
    assert len(json.dumps(trimmed_paths, ensure_ascii=False).encode("utf-8")) <= VIEW_BYTE_LIMIT
    assert any(gap.get("code") == "budget_exhausted" for gap in trimmed_paths["gaps"])
    assert len(oversized_paths_view["paths"]) == 12, "不得原地修改输入 paths"

    # 2. gaps 自身超限：裁剪非 budget_exhausted 的冗余 gaps，同时保留 budget_exhausted
    oversized_gaps_view = {
        "items": [],
        "gaps": [{"code": f"g-{idx}", "message": "x" * 1000} for idx in range(25)],
    }
    trimmed_gaps = _trim_view(oversized_gaps_view)
    assert len(json.dumps(trimmed_gaps, ensure_ascii=False).encode("utf-8")) <= VIEW_BYTE_LIMIT
    assert any(gap.get("code") == "budget_exhausted" for gap in trimmed_gaps["gaps"])
    assert len(oversized_gaps_view["gaps"]) == 25, "不得原地修改输入 gaps"

    # 3. 任意超大非标准字段 / 非 list items：兜底最小视图，绝不超限
    oversized_blob_view = {
        "items": "not-a-list",
        "huge_payload": "z" * 20000,
    }
    trimmed_blob = _trim_view(oversized_blob_view)
    assert len(json.dumps(trimmed_blob, ensure_ascii=False).encode("utf-8")) <= VIEW_BYTE_LIMIT
    assert trimmed_blob["items"] == []
    assert any(gap.get("code") == "budget_exhausted" for gap in trimmed_blob["gaps"])


def test_task_profile_startup_exception_degrades_gracefully(tmp_path):
    """画像采集同步准备阶段异常时必须降级为无画像注入，不得冒泡破坏宿主 Hook 召回。"""
    class _FailingSceneBackend:
        @staticmethod
        def resolve_recall_project(scene):
            return scene.get("project", "")

        @staticmethod
        def scene_scope(_actor, _project, _scene):
            raise RuntimeError("broken scene scope")

        @staticmethod
        def start_task_profile(_api, _security, _scope, _scene, _options):
            raise RuntimeError("should not reach")

    api = FakeApi(
        tasks=[{"task_id": "task-a", "match_type": "context_exact"}],
        bindings=[{
            "binding_id": "b1", "connector_id": "codex-1", "context_id": "s1", "active": True,
        }],
    )
    service, _ = _service(tmp_path, api, scene_backend=_FailingSceneBackend())
    result = service.recall(
        None,
        _request(
            scene={"name": "work", "project": "p1", "agent": "a1", "session": "s1",
                   "coordinates": {}, "background": False}
        ),
    )
    assert result.status == "ok"
    assert [item["unit_id"] for item in result.view["items"]] == ["u1"]


def test_task_profile_collect_callback_exception_preserves_task_recall_view(tmp_path):
    """R4：画像收集回调抛异常时必须降级保留原任务召回视图，不得破坏 Hook 召回。"""
    class _BrokenCollectSceneBackend:
        @staticmethod
        def resolve_recall_project(scene):
            return scene.get("project", "")

        @staticmethod
        def scene_scope(actor, project, _scene):
            return Scope(org=actor.org, space=project, user=actor.user)

        @staticmethod
        def start_task_profile(_api, _security, _scope, _scene, _options):
            def _collect(_deadline: float):
                raise RuntimeError("profile collect failed")

            return _collect

    api = FakeApi(
        tasks=[{"task_id": "task-a", "match_type": "context_exact"}],
        bindings=[{
            "binding_id": "b1", "connector_id": "codex-1", "context_id": "s1", "active": True,
        }],
    )
    service, _ = _service(tmp_path, api, scene_backend=_BrokenCollectSceneBackend())
    result = service.recall(
        None,
        _request(
            scene={"name": "agent", "project": "p1", "agent": "a1", "session": "s1",
                   "coordinates": {}, "background": False}
        ),
    )
    assert result.status == "ok"
    assert [item["unit_id"] for item in result.view["items"]] == ["u1"]


def test_trim_view_drops_diagnostics_before_sacrificing_memory_items():
    """Required #3 回归：trajectory/view_meta 超大而 items 很小时，必须先裁辅助字段并保留 items。"""
    import json

    from jiuwen_memory_entry.local.hooks import VIEW_BYTE_LIMIT, _trim_view

    items = [{"unit_id": f"u{idx}", "content": f"high value memory #{idx} " + ("v" * 200)}
             for idx in range(5)]
    view = {
        "items": items,
        "trajectory": [{"step": "diag", "detail": "t" * 10000}],
        "view_meta": {"debug": "m" * 6000},
        "paths": [{"edge": "p" * 2000}],
        "gaps": [],
    }
    assert len(json.dumps(view, ensure_ascii=False).encode("utf-8")) > VIEW_BYTE_LIMIT

    trimmed = _trim_view(view)
    assert len(json.dumps(trimmed, ensure_ascii=False).encode("utf-8")) <= VIEW_BYTE_LIMIT
    assert [item["unit_id"] for item in trimmed["items"]] == [f"u{idx}" for idx in range(5)], (
        "辅助诊断字段超限时不得先清空高价值记忆 items"
    )
    assert "trajectory" not in trimmed
    assert any(gap.get("code") == "budget_exhausted" for gap in trimmed["gaps"])


def test_trim_view_preserves_channel_errors_and_business_gaps_when_items_overflow():
    """回归：常规 items > 16 KiB 场景下，裁剪 items 时必须完整保留通道 errors 与业务 gaps。"""
    import json

    from jiuwen_memory_entry.local.hooks import VIEW_BYTE_LIMIT, _trim_view

    channel_error = {
        "channel": "graph",
        "source": "continuity",
        "error_type": "dependency_check_required",
        "message": "source quarantined",
    }
    business_gap = {
        "code": "source_unavailable",
        "message": "connector offline",
        "blocking": False,
    }
    view = {
        "items": [{"unit_id": f"u{idx}", "content": "x" * 3500} for idx in range(6)],
        "errors": [channel_error],
        "gaps": [business_gap],
    }
    assert len(json.dumps(view, ensure_ascii=False).encode("utf-8")) > VIEW_BYTE_LIMIT

    trimmed = _trim_view(view)
    assert len(json.dumps(trimmed, ensure_ascii=False).encode("utf-8")) <= VIEW_BYTE_LIMIT
    assert trimmed["errors"] == [channel_error], "常规 items 超限时严禁静默吞掉通道 errors"
    assert business_gap in trimmed["gaps"], "常规 items 超限时严禁静默吞掉业务 gaps"
    assert any(gap.get("code") == "budget_exhausted" for gap in trimmed["gaps"])
    assert 0 < len(trimmed["items"]) < 6
