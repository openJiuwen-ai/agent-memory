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
    read_shared_project_record,
)
from jiuwen_memory.api.memory_api_impl.personal_memory import (
    PERSONAL_OPERATOR_VIEW,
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
from jiuwen_memory.common.type_def import (
    LifecycleState,
    MemoryTier,
    Segment,
    Temporal,
    iter_clauses,
    matches_memory_unit,
    memory_key,
)
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.control.application import personal_memory
from jiuwen_memory.control.application.query import MemoryQueryService
from jiuwen_memory.control.types import DeleteMode, DeleteSelector, MemoryListResult
from jiuwen_memory.retrieval.types import ChannelError, RetrievalResult, RetrievedItem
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


def _paged_reader(records):
    calls = []

    def read(scope, start=0, size=100, *, security=None, offset=None, limit=None, filters=None):
        del security
        actual_offset = offset if offset is not None else start
        actual_limit = limit if limit is not None else size
        matching = [
            unit for unit in records
            if unit.scope == scope and matches_memory_unit(unit, filters)
        ]
        calls.append((actual_offset, actual_limit, filters))
        return MemoryListResult(matching[actual_offset:actual_offset + actual_limit], len(matching))

    return read, calls


def _api_for(records, selected_ids):
    by_id = {unit.id: unit for unit in records}
    api = Mock()
    api.search.return_value = RetrievalResult(items=[
        RetrievedItem(unit_id=unit_id, score=1.0, content=by_id[unit_id].content)
        for unit_id in selected_ids
    ])

    def get(unit_id, _scope, *, security):
        del security
        return by_id[unit_id]

    api.get.side_effect = get
    return api


def test_personal_search_source_uses_record_semantics_without_current_connectors():
    scope = Scope(org="local", user="owner")
    connector_id = "dsh-0123456789abcdef"
    records = [
        MemoryUnit(
            id="legacy-connector",
            scope=scope,
            segments=[Segment(content="legacy connector")],
            system_metadata={"continuity_connector": connector_id},
        ),
        MemoryUnit(
            id="legacy-author",
            scope=scope,
            segments=[Segment(content="legacy author")],
            system_metadata={"author_principal": f"agent:{connector_id}"},
        ),
        MemoryUnit(
            id="explicit-portal",
            scope=scope,
            segments=[Segment(content="explicit portal")],
            system_metadata={
                "source_app": "portal",
                "author_principal": f"agent:{connector_id}",
            },
        ),
        MemoryUnit(
            id="explicit-dsh",
            scope=scope,
            segments=[Segment(content="explicit dsh")],
            system_metadata={"source_app": "dsh"},
        ),
    ]
    read, _ = _paged_reader(records)
    listed = personal_memory.list_personal(
        [scope], read, source="dsh", limit=10,
    )
    expected = {"legacy-connector", "legacy-author", "explicit-dsh"}
    assert {unit.id for unit in listed.items} == expected

    api = _api_for(records, [unit.id for unit in records if unit.id in expected])

    hits = search_personal_records(
        api,
        [PersonalScopeBinding(scope)],
        "legacy",
        read_scope=read,
        skip_candidate=lambda _unit: False,
        security=object(),
        top_k=3,
        source="dsh",
    )

    assert {hit.item.unit_id for hit in hits} == expected
    assert all(hit.item.system_metadata["source_app"] == "dsh" for hit in hits)
    unit_filter = api.search.call_args.kwargs["filters"]
    selected = set()
    for clause in iter_clauses(unit_filter):
        if clause.field == "unit_id":
            selected.update(clause.value)
    assert selected == expected


def test_personal_search_source_budget_counts_only_exact_source_matches():
    scope = Scope(org="local", user="owner")
    records = [
        MemoryUnit(
            id=f"portal-{index}",
            scope=scope,
            segments=[Segment(content="portal memory")],
            system_metadata={
                "source_app": "portal",
                "author_principal": "agent:dsh-0123456789abcdef",
            },
        )
        for index in range(10001)
    ]
    records.append(MemoryUnit(
        id="dsh",
        scope=scope,
        segments=[Segment(content="dsh memory")],
        system_metadata={"author_principal": "agent:dsh-0123456789abcdef"},
    ))
    read, calls = _paged_reader(records)
    api = _api_for(records, ["dsh"])

    hits = search_personal_records(
        api,
        [PersonalScopeBinding(scope)],
        "memory",
        read_scope=read,
        skip_candidate=lambda _unit: False,
        security=object(),
        top_k=1,
        source="dsh",
    )

    assert [hit.item.unit_id for hit in hits] == ["dsh"]
    assert len(calls) == 2


def test_personal_search_source_tolerates_visibility_filtered_pages(monkeypatch):
    from jiuwen_memory.api import assemble_runtime, build_dev_authenticator, internal_context

    kv = InMemoryKVStore()
    runtime = assemble_runtime(kv=kv)
    try:
        security = internal_context(build_dev_authenticator())
        actor = security.auth.actor
        scope = Scope(org=actor.org, user=actor.user, agent="review")
        future = datetime(2030, 1, 1, tzinfo=UTC)
        for index in range(1001):
            unit = MemoryUnit(
                id=f"p-{index:04d}",
                scope=scope,
                segments=[Segment(content="portal memory")],
                temporal=Temporal(t_ingest=future),
                system_metadata={"source_app": "portal"},
            )
            kv.insert(scope, memory_key(unit.id), dumps(unit))
        hidden = MemoryUnit(
            id="zz-hidden",
            scope=scope,
            segments=[Segment(content="hidden memory")],
            temporal=Temporal(t_ingest=future),
            system_metadata={
                "source_app": "portal",
                "continuity_connector": "removed-0123456789abcdef",
            },
        )
        kv.insert(scope, memory_key(hidden.id), dumps(hidden))
        target = runtime.api.add(
            "release dsh memory",
            scope,
            security=security,
            system_metadata={"source_app": "dsh"},
        )[0]

        monkeypatch.setattr(
            "jiuwen_memory.api.memory_api_impl.personal_memory._SOURCE_SCAN_PAGE_SIZE", 1000,
        )
        listed = runtime.api.list(
            security=security, extensions={"personal": {"source": "dsh"}},
        )
        searched = runtime.api.search(
            "release",
            Context(extensions={"personal": {"source": "dsh"}}),
            security=security,
            top_k=5,
        )

        assert [unit.id for unit in listed.items] == [target.id]
        assert [hit.item.unit_id for hit in searched.items] == [target.id]
    finally:
        runtime.close()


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
    from jiuwen_memory.common.security.basic_sec.types import Role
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
    from jiuwen_memory.common.security.basic_sec.types import Role, Surface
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


@pytest.mark.parametrize(
    ("scope", "attributes", "allowed"),
    [
        (Scope(org="local", space="project"), {PERSONAL_PROJECT_SPACE: "project"}, True),
        (Scope(org="local", space="project"), {PERSONAL_OPERATOR_VIEW: "true"}, True),
        (Scope(org="outside", space="project"), {PERSONAL_PROJECT_SPACE: "project"}, False),
        (Scope(org="local", space="project"), {PERSONAL_PROJECT_SPACE: "other"}, False),
        (Scope(org="local", space="project"), {}, False),
        (
            Scope(org="local", space="project", user="caller"),
            {PERSONAL_PROJECT_SPACE: "project"},
            False,
        ),
        (
            Scope(org="local", space="project", agent="agent"),
            {PERSONAL_PROJECT_SPACE: "project"},
            False,
        ),
        (
            Scope(org="local", space="project", session="session"),
            {PERSONAL_PROJECT_SPACE: "project"},
            False,
        ),
        (Scope(org="outside", space="project"), {PERSONAL_OPERATOR_VIEW: "true"}, False),
    ],
)
def test_shared_project_record_read_enforces_portal_binding(
    scope, attributes, allowed,
):
    from jiuwen_memory.api import internal_context, new_request_context
    from tests.support.scoped_authenticator import ScopedAuthenticator

    actor = Scope(org="local", user="caller")
    base = internal_context(ScopedAuthenticator(actor))
    security = new_request_context(base.auth, surface=base.surface, attributes=attributes)
    unit = MemoryUnit(id="shared", scope=scope, segments=[Segment(content="shared memory")])
    api = Mock()
    api.get.return_value = unit

    if allowed:
        assert read_shared_project_record(
            api, scope, unit.id, security=security,
        ).id == unit.id
        api.get.assert_called_once_with(unit.id, scope, security=security)
    else:
        with pytest.raises(PermissionDeniedError, match="project shared binding"):
            read_shared_project_record(api, scope, unit.id, security=security)
        api.get.assert_not_called()


def test_shared_project_record_read_propagates_memory_api_denial():
    from jiuwen_memory.api import internal_context, new_request_context
    from tests.support.scoped_authenticator import ScopedAuthenticator

    actor = Scope(org="local", user="caller")
    base = internal_context(ScopedAuthenticator(actor))
    security = new_request_context(
        base.auth,
        surface=base.surface,
        attributes={PERSONAL_PROJECT_SPACE: "project"},
    )
    scope = Scope(org="local", space="project")
    api = Mock()
    api.get.side_effect = PermissionDeniedError(message="record READ denied")

    with pytest.raises(PermissionDeniedError, match="record READ denied"):
        read_shared_project_record(api, scope, "shared", security=security)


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
