"""个人查询绑定不会跳过 MemoryAPI 授权。"""

from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from jiuwen_memory.api import (
    Context,
    MemoryRef,
    MemoryUnit,
    Scope,
    ViewBudget,
    read_personal_record,
)
from jiuwen_memory.api.personal_memory import (
    PERSONAL_PROJECT_SPACE,
    PersonalScopeBinding,
    search_personal_records,
)
from jiuwen_memory.common.errors import (
    BackendError,
    ConflictError,
    PermissionDeniedError,
    UnsupportedCapabilityError,
    ValidationError,
)
from jiuwen_memory.common.type_def import LifecycleState, MemoryTier, Segment, Temporal, memory_key
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.control.application import personal_memory
from jiuwen_memory.control.application.query import MemoryQueryService
from jiuwen_memory.control.types import DeleteMode, DeleteSelector, MemoryListResult
from jiuwen_memory.retrieval.types import ChannelError, RetrievalResult
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore

pytestmark = pytest.mark.unit


def test_personal_api_reuses_list_and_search_and_limits_record_checks(monkeypatch):
    from jiuwen_memory.api import assemble_runtime, build_dev_authenticator, internal_context

    runtime = assemble_runtime()
    try:
        api = runtime.api
        security = internal_context(build_dev_authenticator())
        scopes = [
            Scope(org="local", user="developer", agent="design", session=session)
            for session in ("one", "two")
        ]
        first = api.add("release checklist", scopes[0], security=security)[0]
        api.add("deployment notes", scopes[1], tags=["release"], security=security)
        api.add("other note", scopes[0], security=security)
        api.delete(
            DeleteSelector(scope=scopes[0], unit_ids=[first.id], mode=DeleteMode.FORGET),
            security=security,
        )
        assert isinstance(api.list(scopes[0], security=security), MemoryListResult)
        with pytest.raises(ValidationError, match="scope"):
            api.list(security=security)

        queried = []
        original = MemoryQueryService.list_with_permission_contexts

        async def read(service, scope, **kwargs):
            queried.append(scope)
            return await original(service, scope, **kwargs)

        monkeypatch.setattr(MemoryQueryService, "list_with_permission_contexts", read)
        personal = api.list(
            security=security,
            limit=1,
            extensions={
                "personal": {"query": " RELEASE ", "include_lifecycle_counts": True},
            },
        )
        assert queried == scopes
        assert personal.count == 1
        assert personal.items[0].scope.session == "two"
        assert personal.lifecycle_counts == {
            "active": 1, "superseded": 0, "forgotten": 1, "archived": 0,
        }
        personal_context = Context(extensions={"personal": {}})
        hits = api.search("deployment", personal_context, security=security)
        assert hits.items[0].scope.session == "two"
        for view_options in (
            {"task_id": "task"},
            {"anchor": MemoryRef.of(first)},
            {"duty": "general"},
            {"view_budget": ViewBudget()},
        ):
            with pytest.raises(ValidationError, match="personal search only accepts"):
                api.search("deployment", personal_context, security=security, **view_options)

        with pytest.raises(ValidationError, match="personal list options"):
            api.list(scopes[0], extensions={"personal": {}}, security=security)
        monkeypatch.setattr(MemoryQueryService, "candidate_scopes", Mock(
            side_effect=AssertionError("single record operation must not enumerate scopes"),
        ))
        unit = personal.items[0]
        detail = read_personal_record(api, unit.scope, unit.id, security=security)
        assert detail.scope.agent == "design"
    finally:
        runtime.close()


def test_partial_retrieval_failure_is_not_treated_as_complete():
    api = Mock()

    api.list.return_value = MemoryListResult([MemoryUnit(id="one", scope=Scope(org="a"))], 1)
    api.search.return_value = RetrievalResult(
        errors=[ChannelError(channel="test", source="test", error_type="error", message="down")]
    )
    with pytest.raises(BackendError):
        search_personal_records(
            api, [PersonalScopeBinding(Scope(org="a"))], "query", security=object(),
            read_scope=api.list, skip_candidate=lambda _unit: False, top_k=1, source=None,
        )


def test_personal_list_explicitly_reads_experience_independent_of_tier():
    from jiuwen_memory.api import assemble_runtime, build_dev_authenticator, internal_context

    kv = InMemoryKVStore()
    runtime = assemble_runtime(kv=kv)
    try:
        security = internal_context(build_dev_authenticator())
        owner = Scope(org="local", user="developer", agent="design")
        other_user = Scope(org="local", user="someone-else", agent="design")
        for name, scope, tier, kind in (
            ("experience", owner, MemoryTier.SEMANTIC, "experience"),
            ("procedure", owner, MemoryTier.PROCEDURAL, "episodic"),
            ("skill", owner, MemoryTier.PROCEDURAL, "skill"),
            ("outside", other_user, MemoryTier.PROCEDURAL, "experience"),
        ):
            unit = MemoryUnit(id=name, scope=scope, tier=tier, segments=[Segment(content=name)],
                              system_metadata={"memory_type": kind})
            kv.insert(scope, memory_key(unit.id), dumps(unit))

        result = runtime.api.list(
            security=security, extensions={"personal": {"memory_type": "experience"}},
        )
        assert [unit.id for unit in result.items] == ["experience"]
        ordinary = runtime.api.list(security=security, extensions={"personal": {}})
        assert [unit.id for unit in ordinary.items] == ["procedure"]
        with pytest.raises(ValidationError, match="memory_type"):
            runtime.api.list(security=security, extensions={"personal": {"memory_type": ""}})
    finally:
        runtime.close()


def test_overview_counts_full_window_and_active_sources_before_pagination(monkeypatch):
    """日期统计覆盖所有状态，来源计数和日期窗口均独立于分页。"""
    zone = ZoneInfo("Asia/Shanghai")
    today = date(2024, 3, 2)
    start = today - timedelta(days=364)
    start_time = datetime.combine(start, time.min, zone)
    midnight = datetime.combine(today, time.min, zone)
    legacy_start = start_time.astimezone(UTC).replace(tzinfo=None)
    clock = Mock()
    clock.now.return_value = midnight
    monkeypatch.setattr(personal_memory, "datetime", clock)
    scope = Scope(org="local", user="owner")
    records = [
        # A legacy naive UTC timestamp lands on the first local day.
        MemoryUnit(id="first", scope=scope, temporal=Temporal(t_ingest=legacy_start),
                   system_metadata={"source_app": "app"}),
        MemoryUnit(id="unlabelled", scope=scope),
        MemoryUnit(id="older", scope=scope,
                   temporal=Temporal(t_ingest=start_time - timedelta(microseconds=1)),
                   system_metadata={"source_app": "app"}),
        MemoryUnit(id="archived", scope=scope, lifecycle=LifecycleState.ARCHIVED,
                   temporal=Temporal(t_ingest=midnight.astimezone(UTC))),
        MemoryUnit(id="forgotten", scope=scope, lifecycle=LifecycleState.FORGOTTEN,
                   temporal=Temporal(t_ingest=midnight - timedelta(days=2))),
        MemoryUnit(id="future", scope=scope, lifecycle=LifecycleState.SUPERSEDED,
                   temporal=Temporal(t_ingest=midnight + timedelta(days=1))),
    ]
    read_scope = Mock(return_value=MemoryListResult(records, len(records)))
    page = personal_memory.list_personal(
        [scope], read_scope, limit=1, overview_timezone=zone.key, include_lifecycle_counts=True,
    )
    stats = page.overview
    assert stats is not None, "requesting an overview must return the aggregates"
    assert len(page.items) == 1 and page.count == page.lifecycle_counts["active"] == 3
    assert stats.source_counts == {"app": 2, "": 1}
    assert stats.start_date == start.isoformat() and len(stats.daily_counts) == 365
    assert stats.daily_counts[0] == stats.daily_counts[-3] == stats.daily_counts[-1] == 1
    assert sum(stats.daily_counts) == 3
    clock.now.assert_called_once_with(zone)
    read_scope.assert_called_once()
    with pytest.raises(ValidationError, match="overview_timezone"):
        personal_memory.list_personal([scope], read_scope, overview_timezone="../bad")


def test_agent_personal_view_checks_author_in_a_scope_without_user():
    from jiuwen_memory.api import assemble_runtime, internal_context
    from jiuwen_memory.common.security.types import Role
    from tests.support.scoped_authenticator import ScopedAuthenticator

    scope = Scope(org="local", agent="assistant")
    agent = internal_context(ScopedAuthenticator(scope, role=Role.ROOT))
    user = internal_context(
        ScopedAuthenticator(Scope(org="local", user="owner"), role=Role.ROOT)
    )
    runtime = assemble_runtime()
    try:
        other = runtime.api.add("user note", scope, security=user)[0]
        own = runtime.api.add("agent note", scope, security=agent)[0]
        page = runtime.api.list(
            security=agent, extensions={"personal": {"overview_timezone": "UTC"}},
        )
        assert [unit.id for unit in page.items] == [own.id]
        assert sum(page.overview.daily_counts) == sum(page.overview.source_counts.values()) == 1
        with pytest.raises(PermissionDeniedError):
            read_personal_record(runtime.api, scope, other.id, security=agent)
    finally:
        runtime.close()


def test_personal_bindings_select_all_authors_in_one_shared_space():
    from jiuwen_memory.api.memory_api_impl.query_ops import QueryOpsMixin

    project = Scope(org="local", space="project")
    other = Scope(org="local", space="other")
    candidates = [
        PersonalScopeBinding(project, "agent:one"),
        PersonalScopeBinding(other, "agent:two"),
    ]
    query_ops = Mock()
    getattr(query_ops, "_personal_candidates").return_value = candidates
    security = SimpleNamespace(
        auth=SimpleNamespace(actor=Scope(org="local", agent="caller")),
        attributes={PERSONAL_PROJECT_SPACE: "project"},
    )

    selected = getattr(QueryOpsMixin, "_personal_bindings")(query_ops, security, "project")

    assert selected == [PersonalScopeBinding(project)]


def test_personal_space_does_not_drop_author_filter_for_unbound_identity():
    from jiuwen_memory.api.memory_api_impl.query_ops import QueryOpsMixin

    project = Scope(org="local", space="project")
    query_ops = Mock()
    getattr(query_ops, "_personal_candidates").return_value = [
        PersonalScopeBinding(project, "agent:one")
    ]
    security = SimpleNamespace(
        auth=SimpleNamespace(actor=Scope(org="local", space="project", agent="caller")),
        attributes={},
    )

    selected = getattr(QueryOpsMixin, "_personal_bindings")(query_ops, security, "project")

    assert selected == [PersonalScopeBinding(project, "agent:one")]


def test_project_bound_portal_reads_records_from_multiple_authors():
    from jiuwen_memory.api import (
        SpaceSpec,
        assemble_runtime,
        internal_context,
        new_request_context,
    )
    from jiuwen_memory.common.security.types import Role, Surface
    from jiuwen_memory.config import Config
    from tests.support.scoped_authenticator import ScopedAuthenticator

    components = (
        "ingestor", "retriever", "evolver", "index_builder", "classifier", "scheduler", "policy",
    )
    config = Config.from_dict({
        "engine": {
            "default": {
                "target": "cloud",
                "params": dict.fromkeys(components, "default"),
            },
        },
    })
    runtime = assemble_runtime(config=config)
    try:
        project = Scope(org="local", space="project")
        first = internal_context(
            ScopedAuthenticator(Scope(org="local", agent="first"), role=Role.ROOT)
        )
        second = internal_context(
            ScopedAuthenticator(Scope(org="local", agent="second"), role=Role.ROOT)
        )
        runtime.api.create_space(
            SpaceSpec(
                org=project.org,
                space=project.space,
                owner=Scope(org=project.org, agent="first"),
            ),
            security=first,
        )
        runtime.api.add("first note", project, security=first)
        runtime.api.add("second note", project, security=second)
        portal = new_request_context(
            second.auth,
            surface=Surface.INTERNAL,
            attributes={PERSONAL_PROJECT_SPACE: "project"},
        )

        page = runtime.api.list(
            security=portal, extensions={"personal": {"space": "project"}}
        )

        assert {unit.content for unit in page.items} == {"first note", "second note"}
    finally:
        runtime.close()


@pytest.mark.parametrize("count,items,error", [
    (10001, [], UnsupportedCapabilityError),
    (2, [], ConflictError),
    (1, None, ValidationError),
])
def test_search_rejects_incomplete_or_foreign_candidate_scope(count, items, error):
    api = Mock()
    if items is None:
        items = [MemoryUnit(id="foreign", scope=Scope(org="outside"))]
    api.list.return_value = MemoryListResult(items, count)
    binding = PersonalScopeBinding(Scope(org="bound"))
    with pytest.raises(error):
        search_personal_records(
            api, [binding], "query", security=object(),
            read_scope=api.list, skip_candidate=lambda _unit: False, top_k=1, source=None,
        )
    api.search.assert_not_called()
