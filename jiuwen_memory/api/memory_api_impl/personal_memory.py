# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""个人记忆的范围绑定、单条读取和检索候选限制。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass
from time import perf_counter

from jiuwen_memory.common.errors import (
    ConflictError,
    PermissionDeniedError,
    UnsupportedCapabilityError,
    ValidationError,
)
from jiuwen_memory.common.security import principal
from jiuwen_memory.common.security.types import RequestSecurityContext, Surface
from jiuwen_memory.common.type_def import Context, MemoryUnit, Scope
from jiuwen_memory.common.type_def.filter import (
    FilterClause,
    FilterGroup,
    FilterLogic,
    FilterOp,
    normalize,
)
from jiuwen_memory.control.application.personal_memory import (
    LocatedHit,
    scope_key,
    search_personal,
)
from jiuwen_memory.control.application.personal_trace import PersonalTraceBuilder
from jiuwen_memory.control.application.source_attribution import memory_source, with_memory_source
from jiuwen_memory.control.types import MemoryListResult
from jiuwen_memory.retrieval.types import DisclosureLevel, RetrievalResult

from ..memory_api import MemoryAPI

_PERSONAL_PORTAL = "personal.portal"
PERSONAL_PROJECT_SPACE = "personal.project_space"
PERSONAL_OPERATOR_VIEW = "personal.operator_view"
_SOURCE_SCAN_PAGE_SIZE = 10000


def portal_owns_collective_scope(scope: Scope, security: RequestSecurityContext) -> bool:
    """Allow the personal Portal to manage collective contributions owned by its user."""
    if (
        security.surface is not Surface.HTTP
        or security.attributes.get(_PERSONAL_PORTAL) != "true"
        or not security.has_valid_origin()
    ):
        return False
    actor = security.auth.actor
    if security.auth.delegation_id or not actor.org or not actor.user:
        return False
    if (scope.org, scope.user) != (actor.org, actor.user):
        return False
    return (
        actor.space in ("", scope.space)
        and actor.agent in ("", scope.agent)
        and actor.session in ("", scope.session)
    )


@dataclass(frozen=True)
class PersonalScopeBinding:
    scope: Scope
    author_principal: str = ""

    def author_filter(self) -> dict[str, str] | None:
        if self.author_principal:
            return {"system_metadata.author_principal": self.author_principal}
        return None


def personal_scope_binding(
    identity: Scope, scope: Scope, *, operator_view: bool = False,
) -> PersonalScopeBinding | None:
    """按当前身份判定个人归属；Operator 视图仅放宽到同组织，读取仍由 MemoryAPI 鉴权。"""
    if operator_view:
        return PersonalScopeBinding(scope) if scope.org == identity.org else None
    if scope.org != identity.org or (scope.user and scope.user != identity.user):
        return None
    if scope.user:
        return PersonalScopeBinding(scope)
    author, _ = principal.derive_author(identity)
    return PersonalScopeBinding(scope, author)


def _read_bound_record(api, binding, unit_id, security) -> MemoryUnit:
    unit = api.get(unit_id, binding.scope, security=security)
    if binding.author_principal and (
        unit.system_metadata.get("author_principal") != binding.author_principal
    ):
        raise PermissionDeniedError(message="memory is outside the personal binding")
    return unit


def read_personal_record(
    api: MemoryAPI, scope: Scope, unit_id: str, *, security: RequestSecurityContext,
) -> MemoryUnit:
    """检查指定记录的个人归属及当前权限，无需枚举其他范围。"""
    principal.require_principal(security.auth.actor)
    binding = personal_scope_binding(
        security.auth.actor,
        scope,
        operator_view=security.attributes.get(PERSONAL_OPERATOR_VIEW) == "true",
    )
    if binding is None:
        raise PermissionDeniedError(message="scope is outside the personal binding")
    return with_memory_source(_read_bound_record(api, binding, unit_id, security))


def read_shared_project_record(
    api: MemoryAPI,
    scope: Scope,
    unit_id: str,
    *,
    security: RequestSecurityContext,
) -> MemoryUnit:
    """Read one project-shared record through an already-bound Portal session."""
    principal.require_principal(security.auth.actor)
    if not scope.org or not scope.space:
        raise PermissionDeniedError(message="memory is outside the project shared binding")
    if scope.user or scope.agent or scope.session:
        raise PermissionDeniedError(message="memory is outside the project shared binding")
    actor = security.auth.actor
    project_bound = security.attributes.get(PERSONAL_PROJECT_SPACE) == scope.space
    operator_view = security.attributes.get(PERSONAL_OPERATOR_VIEW) == "true"
    if scope.org != actor.org or not (project_bound or operator_view):
        raise PermissionDeniedError(message="memory is outside the project shared binding")
    return with_memory_source(api.get(unit_id, scope, security=security))


def search_personal_records(
    api: MemoryAPI,
    bindings: Sequence[PersonalScopeBinding],
    query: str,
    *,
    read_scope: Callable[..., MemoryListResult],
    skip_candidate: Callable[[MemoryUnit], bool],
    security: RequestSecurityContext,
    top_k: int,
    source: str | None,
    trace: PersonalTraceBuilder | None = None,
) -> list[LocatedHit]:
    """复用原检索，并将候选限定在逐范围授权取得的记录 ID。"""
    if source is not None and not isinstance(source, str):
        raise ValidationError("source must be a string")
    by_scope = {scope_key(binding.scope): binding for binding in bindings}

    def author_filter(scope):
        return normalize(by_scope[scope_key(scope)].author_filter())

    def filters(scope, unit_ids):
        author = author_filter(scope)
        # Explicitly select all projects, including missing metadata (NE matches
        # missing values). Document recall otherwise defaults to project="".
        # This is a presentation boundary, not authorization: scope, author and
        # unit restrictions remain AND predicates and API PEP still runs. Source was
        # already resolved from record metadata before unit_ids was built.
        all_projects = FilterGroup(FilterLogic.OR, [
            FilterClause("system_metadata.project", FilterOp.EQ, ""),
            FilterClause("system_metadata.project", FilterOp.NE, ""),
        ])
        predicates = (
            author, all_projects, FilterClause("unit_id", FilterOp.IN, unit_ids),
        )
        clauses = [predicate for predicate in predicates if predicate is not None]
        return FilterGroup(FilterLogic.AND, clauses)

    # Ordinary document recall deliberately spans sessions. Restrict candidates
    # before top_k to the exact, authorized binding so strict get uses the same scope.
    remaining = 10000

    def search_scope(scope, count):
        nonlocal remaining
        started = perf_counter() if trace else 0.0
        unit_ids: list[str] = []
        if source is None:
            page = read_scope(
                scope, security=security, limit=remaining + 1,
                filters=author_filter(scope),
            )
            if page.count < 0 or page.count > remaining:
                raise UnsupportedCapabilityError("list_size", "10000", "personal")
            if len(page.items) != page.count:
                raise ConflictError(message="personal search could not obtain a complete scope")
            if any(unit.scope != scope for unit in page.items):
                raise ValidationError("personal search candidate does not match its scope")
            remaining -= page.count
            unit_ids = [unit.id for unit in page.items if not skip_candidate(unit)]
        else:
            offset = 0
            source_matches = 0
            seen_ids: set[str] = set()
            while True:
                page = read_scope(
                    scope,
                    security=security,
                    offset=offset,
                    limit=_SOURCE_SCAN_PAGE_SIZE,
                    filters=author_filter(scope),
                )
                if page.count < 0:
                    raise ConflictError(message="personal search candidates changed while scanning")
                if any(unit.scope != scope for unit in page.items):
                    raise ValidationError("personal search candidate does not match its scope")
                for unit in page.items:
                    if memory_source(unit) != source:
                        continue
                    if unit.id in seen_ids:
                        continue
                    seen_ids.add(unit.id)
                    source_matches += 1
                    if source_matches > remaining:
                        raise UnsupportedCapabilityError("list_size", "10000", "personal")
                    if not skip_candidate(unit):
                        unit_ids.append(unit.id)
                offset += len(page.items)
                if offset >= page.count:
                    break
                if not page.items:
                    raise ConflictError(
                        message="personal search could not obtain a complete scope"
                    )
            remaining -= source_matches
        if not unit_ids:
            return RetrievalResult()
        if trace:
            trace.eligible(len(unit_ids), started)
        result = api.search(
            query,
            Context(scope=scope),
            security=security,
            top_k=count,
            filters=filters(scope, unit_ids),
            disclosure=DisclosureLevel.L2,
            hierarchy_kind=None,
            hierarchy_role=None,
            expand_depth=0,
            rollup=False,
            with_trajectory=trace is not None,
        )
        if trace:
            trace.collect(result, top_k=count)
        return result

    return search_personal(
        deepcopy(tuple(binding.scope for binding in bindings)),
        search_scope,
        lambda scope, unit_id: _read_bound_record(
            api, by_scope[scope_key(scope)], unit_id, security,
        ),
        top_k=top_k,
        trace=trace,
    )
