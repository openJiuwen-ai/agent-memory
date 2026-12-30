# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Authorization boundary for collective memory requests."""
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from functools import partial

from jiuwen_memory.api.capability import AGENT_CAPABILITY
from jiuwen_memory.api.collective import (
    COLLECTIVE_MANAGER_ID,
    COLLECTIVE_MAX_SOURCE_CHARS,
    COLLECTIVE_MAX_SOURCE_SEGMENTS,
    collective_coordinates,
    collective_profile_scope,
    dimensions_of,
    select_collective_coordinates,
)
from jiuwen_memory.common.errors import (
    PermissionDeniedError,
    UnsupportedCapabilityError,
    ValidationError,
)
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.security.authorization.collective_read import (
    COLLECTIVE_MEMBER_LIMIT,
    diary_coordinates,
    diary_visibility,
)
from jiuwen_memory.common.security.authorization.scope_rules import PrincipalPath, scope_covers
from jiuwen_memory.common.security.principal import AUTHOR_PRINCIPAL, author_match
from jiuwen_memory.common.security.request_context import reset_request_id, set_request_id
from jiuwen_memory.common.security.space_decision import ATTR_PRINCIPAL_PATH
from jiuwen_memory.common.security.types import (
    Action,
    AuthorizationEnvironment,
    RequestSecurityContext,
    ResourceDescriptor,
    Role,
)
from jiuwen_memory.common.type_def import (
    MD_TITLE_KEY,
    Context,
    MemoryUnit,
    Scope,
    Segment,
    Temporal,
)
from jiuwen_memory.common.type_def.filter import and_merge
from jiuwen_memory.common.type_def.memory_filter import (
    collective_destination_of,
    is_collective_diary,
    matches_memory_unit,
)
from jiuwen_memory.control.collective.cross_space_recall import SpaceRecallTarget
from jiuwen_memory.control.executor import ExecutorLane
from jiuwen_memory.control.pipeline import route_value_of
from jiuwen_memory.retrieval import RetrievalQuery, RetrievalResult
from jiuwen_memory.retrieval.cross_space import space_error
from jiuwen_memory.storage.collective_members import Dimension, Member, MemberStatus, MemberStore
from jiuwen_memory.storage.markdown_impl._md_path import collective_landing_metadata

from .capability_ops import EXCLUDE_CAPABILITIES, can_view_agent_capabilities
from .local_support import (
    _recall_permission_context,
    _routing_clauses_of,
    _TrustedRequestTarget,
    _type_isolation_clause,
    _with_author_marks,
)
from .personal_memory import portal_owns_collective_scope

_logger = get_logger(__name__)

_MAX_OBSERVED_AT_CHARS = 64
_MAX_SELECTION_FIELD_CHARS = 2000


class CollectiveOpsMixin:
    def _member_store(self) -> MemberStore:
        if self._collective_members is None:
            raise UnsupportedCapabilityError("collective_memory", "document", "MemoryAPI")
        return self._collective_members

    def _guard_collective_unit(
        self, unit: MemoryUnit, security: RequestSecurityContext, *,
        consolidation_owner: Scope | None = None,
        profile_read: bool = False,
    ) -> None:
        metadata = unit.system_metadata
        if metadata.get("memory_type") == AGENT_CAPABILITY:
            if profile_read and can_view_agent_capabilities(security, unit.scope):
                return
            raise PermissionDeniedError("agent capabilities are available through profile search")
        destination = collective_destination_of(metadata)
        if not destination or portal_owns_collective_scope(unit.scope, security):
            return
        daily = destination == "project" and is_collective_diary(metadata)
        if not daily and metadata.get("shareable") is True:
            return
        if destination in {"project", "team"} and not is_collective_diary(metadata):
            if consolidation_owner is not None and self._owns_consolidation_input(
                unit, security, consolidation_owner,
            ):
                return
        coordinates = self._require_collective_subject(
            unit.scope, security, Action.READ, "read unit",
        )
        current = set(dimensions_of(unit.scope, coordinates))
        active = set(self._member_store().active_dimensions(unit.scope))
        if daily:
            visibility = diary_coordinates(current, active)
            allowed = visibility is not None and matches_memory_unit(unit, visibility)
        else:
            allowed = any(
                d.kind == destination and metadata.get(d.kind) == d.id for d in current & active
            )
        if not allowed:
            raise PermissionDeniedError("memory is limited to its current collective context")

    @staticmethod
    def _owns_consolidation_input(
        unit: MemoryUnit, security: RequestSecurityContext, owner: Scope,
    ) -> bool:
        actor = security.auth.actor
        if security.auth.delegation_id or not security.has_valid_origin():
            return False
        if not owner.user or owner != Scope(org=actor.org, space=actor.space, user=actor.user):
            return False
        unit_scope = unit.scope
        if owner != Scope(org=unit_scope.org, space=unit_scope.space, user=unit_scope.user):
            return False
        author = unit.system_metadata.get(AUTHOR_PRINCIPAL)
        return author is None or author_match(actor, author)

    async def _add_collective(
        self, sources, scope, *, security, system_metadata, user_metadata, tags,
        occurred_at, event_time, operation_id=None,
    ) -> list[MemoryUnit]:
        preview = self._privacy.preview if self._privacy and not self._document_mode else None
        bound = self._require_collective_subject(scope, security, Action.WRITE, "add")
        options = dict(system_metadata or {})
        coordinates = select_collective_coordinates(bound, options.pop("coords", None))
        if options.keys() - {"infer", "shareable", "pipeline", "source_app", "record_kind"}:
            raise ValidationError("unsupported collective add system metadata")
        record_kind = options.pop("record_kind", None)
        if record_kind not in (None, "daily", "personal_daily"):
            raise ValidationError("collective record_kind must be daily or personal_daily")
        personal = record_kind == "personal_daily"
        if personal:
            ordinary_project = security.attributes.get("collective.ordinary_project")
            if not ordinary_project or not bound.get("team") or scope.agent != "main_agent":
                raise PermissionDeniedError("Personal schedules require the owner's Work binding")
            # _require_collective_subject already checked the direct actor against the scope.
            if not security.auth.actor.user or security.auth.delegation_id:
                raise PermissionDeniedError("Personal schedules require a direct user")
            if "shareable" in options:
                raise ValidationError("Personal schedules do not accept sharing options")
        source_app = options.get("source_app", "")
        if not isinstance(source_app, str):
            raise ValidationError("source_app must be a string")
        if options.get("pipeline", "collective_turn") != "collective_turn":
            raise ValidationError("collective add requires the collective_turn pipeline")
        infer = str(options.get("infer", True)).lower()
        if record_kind and infer != "false":
            raise ValidationError("explicit daily records require infer=False")
        if record_kind is None and infer != "true":
            raise ValidationError("collective add requires infer=True")
        shareable = options.get("shareable")
        if "shareable" in options and not isinstance(shareable, bool):
            raise ValidationError("shareable must be a boolean")
        if not isinstance(sources, (list, tuple)) or not (
            0 < len(sources) <= COLLECTIVE_MAX_SOURCE_SEGMENTS
        ):
            raise ValidationError(
                "collective sources must contain between 1 and "
                f"{COLLECTIVE_MAX_SOURCE_SEGMENTS} segments"
            )
        daily_plain_source = (
            len(sources) == 1
            and isinstance(sources[0], Mapping)
            and "selection" not in sources[0]
        )
        if record_kind and not daily_plain_source:
            raise ValidationError("explicit daily records require one plain source")
        if personal and sources[0].get("role") != "user":
            raise ValidationError("Personal schedules require a user source")
        source_time = occurred_at if isinstance(occurred_at, datetime) else None
        if isinstance(source_time, datetime) and source_time.utcoffset() is None:
            source_time = source_time.replace(tzinfo=UTC)
        segments = []
        recent = []
        seen_ids = set()
        total_length = 0
        for value in sources:
            if not isinstance(value, Mapping) or set(value) not in (
                {"id", "role", "text"}, {"id", "role", "text", "selection"},
                {"id", "role", "text", "observed_at"},
            ):
                raise ValidationError("invalid collective extraction source")
            source_id, role, text = value["id"], value["role"], value["text"]
            is_context = role == "user_context" and not self._document_mode and record_kind is None
            if (not is_context and role not in ("user", "agent", "assistant")) or not all(
                isinstance(part, str) and part.strip() for part in (source_id, text)
            ):
                raise ValidationError("invalid collective extraction source")
            metadata = {"source_role": role}
            message_time = None if is_context else source_time
            if "observed_at" in value:
                if not is_context:
                    raise ValidationError("observed_at is reserved for prior user context")
                stamp = value["observed_at"]
                if not isinstance(stamp, str) or len(stamp) > _MAX_OBSERVED_AT_CHARS:
                    raise ValidationError("invalid context observation time")
                try:
                    message_time = datetime.fromisoformat(stamp)
                except ValueError as exc:
                    raise ValidationError("invalid context observation time") from exc
                if message_time.utcoffset() is None:
                    raise ValidationError("context observation time requires a timezone")
            if "selection" in value:
                selection = value["selection"]
                if role != "user" or not isinstance(selection, Mapping):
                    raise ValidationError("invalid collective user selection")
                valid_text = all(
                    isinstance(part, str) and len(part) <= _MAX_SELECTION_FIELD_CHARS
                    for part in selection.values()
                )
                expected_keys = {"question", "description"}
                if (
                    set(selection) != expected_keys or not valid_text
                    or not selection["question"].strip()
                ):
                    raise ValidationError("invalid collective user selection")
                total_length += sum(map(len, selection.values()))
                metadata["source_selection"] = {
                    key: preview(part) if preview is not None and part else part
                    for key, part in selection.items()
                }
            total_length += len(text)
            if source_id in seen_ids or total_length > COLLECTIVE_MAX_SOURCE_CHARS:
                raise ValidationError("collective sources exceed extraction limits or repeat an id")
            seen_ids.add(source_id)
            text = preview(text) if preview is not None else text
            if text.strip():
                target = recent if is_context else segments
                target.append(MemoryUnit(
                    id=source_id, scope=scope, segments=[Segment(content=text)],
                    temporal=Temporal(t_message=message_time),
                    system_metadata=metadata,
                ))

        if recent and not any(s.system_metadata["source_role"] == "user" for s in segments):
            raise ValidationError("collective context requires a current user source")
        await self._run_blocking(ExecutorLane.IO, self._ensure_audit_integrity_healthy)
        auth = await self._run_blocking(
            ExecutorLane.IO, self._authorize_and_check, security, scope, None,
            coords=None, metadata=options,
        )
        members = self._member_store()
        current = set(dimensions_of(scope, coordinates))
        active = current.intersection(members.active_dimensions(scope))
        destinations = {dimension.kind: dimension.id for dimension in active}
        if record_kind and (
            "project" not in destinations
            or not set(dimensions_of(scope, bound)).issubset(members.active_dimensions(scope))
        ):
            raise PermissionDeniedError(
                "daily records require active membership in the bound context"
            )
        profile = collective_profile_scope(scope, security)
        if shareable is not False:
            if scope.agent and scope.agent != "main_agent":
                destinations["agent"] = scope.agent
            if profile is not None and any(
                s.system_metadata["source_role"] == "user" for s in segments
            ):
                destinations["user_profile"] = profile.user or profile.agent
        if not destinations or not segments:
            _logger.info(
                "Collective add request_id=%s sources=%d destinations=%d accepted=0 written=0",
                security.request_id, len(segments), len(destinations),
            )
            return []
        if record_kind:
            # Keep relative wording anchored without inventing an event date or completion.
            # Prefer the source's own calendar day; without an occurred_at, use the
            # deployment's local day so the anchor matches the daily file's date suffix.
            anchor = (
                source_time.date().isoformat()
                if source_time is not None
                else datetime.now(UTC).astimezone().date().isoformat()
            )
            # Edits and shadow reconciliation identify a block by its body, not its
            # heading. Keep a same-day ordinary diary distinct. This label grants no access.
            prefix = f"[{anchor}] [个人日程]" if personal else f"[{anchor}]"
            candidates = [MemoryUnit(
                segments=[Segment(content=f"{prefix} {unit.content}")],
                system_metadata={
                    "collective_destination": "project", "memory_class": "daily_memory",
                },
            ) for unit in segments]
        else:
            if self._collective_extractor is None:
                raise UnsupportedCapabilityError("collective_memory", "extract", "MemoryAPI")
            token = set_request_id(security.request_id)
            try:
                candidates = await self._run_blocking(
                    ExecutorLane.LLM, self._collective_extractor, segments, destinations,
                    **({"recent_originals": recent} if recent else {}),
                )
            finally:
                reset_request_id(token)
        author = (
            self._resource_principal(security, Action.WRITE, scope)
            if security.auth.delegation_id else scope
        )
        written = []
        deduplicated = skipped_member = skipped_destination = 0
        for candidate in candidates:
            destination = candidate.system_metadata.get("collective_destination")
            if destination not in destinations:
                skipped_destination += 1
                continue
            key = destinations[destination]
            target = scope
            metadata = collective_landing_metadata(destination, key, shareable=shareable)
            metadata.update(bound)
            if source_app.strip():
                metadata["source_app"] = source_app.strip()
            if destination == "user_profile" and profile is not None:
                target = profile
            elif destination in coordinates:
                dimension = Dimension(scope.org, scope.space, destination, key)
                if dimension not in members.active_dimensions(scope):
                    skipped_member += 1
                    continue
            parents = self._collective_document_parents(scope, coordinates, destination)
            metadata.update({f"collective_parent_{kind}": key for kind, key in parents.items()})
            if destination == "project" and (
                candidate.system_metadata.get("memory_class") == "daily_memory"
            ):
                if not set(dimensions_of(scope, bound)).issubset(members.active_dimensions(scope)):
                    skipped_member += 1
                    continue
                if personal:
                    # Retain the authenticated owner Scope and the date anchor, but no
                    # team destination, parent keys or collective visibility flags.
                    metadata = {
                        "project": ordinary_project, "memory_class": "daily_memory",
                        "personal_daily": "true", "source_app": source_app.strip(),
                    }
                else:
                    metadata.update(memory_class="daily_memory", shareable=False)
            for field in ("team_label", MD_TITLE_KEY):
                if candidate.system_metadata.get(field):
                    metadata[field] = candidate.system_metadata[field]
            metadata = _with_author_marks(metadata, author)
            unit = MemoryUnit(
                scope=target, segments=[Segment(content=candidate.content)],
                system_metadata=metadata,
                temporal=Temporal(
                    t_message=source_time,
                    t_event=event_time if event_time is not None else candidate.temporal.t_event,
                ),
            )
            result = await self._commands.write_collective(
                unit, tags=tags, user_metadata=user_metadata,
                dedup=self._collective_dedup, document_mode=self._document_mode,
                run_io=partial(self._run_blocking, ExecutorLane.IO),
            )
            if result is None:
                deduplicated += 1
            else:
                written.extend(result)
        self._log(security.auth.actor, "add", target_scope=scope, detail={
            **auth, "sources": str(len(segments)), "accepted": str(len(candidates)),
            "written": str(len(written)), "deduplicated": str(deduplicated),
            "skipped_member": str(skipped_member), "skipped_destination": str(skipped_destination),
        })
        _logger.info(
            "Collective add request_id=%s accepted=%d written=%d deduplicated=%d "
            "skipped_member=%d skipped_destination=%d",
            security.request_id, len(candidates), len(written), deduplicated,
            skipped_member, skipped_destination,
        )
        return written

    def _collective_document_parents(
        self, scope: Scope, coordinates: Mapping[str, str], target: str,
    ) -> dict[str, str]:
        parents = {"team": {"project"}, "agent": {"project", "team"}}.get(target)
        if not parents:
            return {}
        return {
            dimension.kind: dimension.id
            for dimension in self._member_store().active_dimensions(scope)
            if dimension.kind in parents and coordinates.get(dimension.kind) == dimension.id
        }

    def _require_collective_subject(
        self,
        scope: Scope,
        security: RequestSecurityContext,
        action: Action,
        operation: str,
    ) -> dict[str, str]:
        self._require_trusted_context(security, _TrustedRequestTarget(action, operation, scope))
        actor = security.auth.actor
        scope_error = "collective memory requires the authenticated subject's scope"
        if scope.org != actor.org or actor.space not in ("", scope.space) or scope.session:
            raise PermissionDeniedError(scope_error)
        identity_mismatch = (actor.user and scope.user != actor.user) or (
            actor.agent and scope.agent != actor.agent
        )
        if not security.auth.delegation_id and identity_mismatch:
            raise PermissionDeniedError(scope_error)
        coordinates = collective_coordinates(security)
        if coordinates is None:
            raise PermissionDeniedError("collective request has no trusted context")
        return coordinates

    def _search_collective(
        self,
        context: Context,
        query: RetrievalQuery,
        *,
        security: RequestSecurityContext,
    ) -> RetrievalResult:
        bound = self._require_collective_subject(
            context.scope, security, Action.READ, "search"
        )
        coordinates = select_collective_coordinates(bound, context.extensions.get("coords"))
        policy_context = _recall_permission_context(
            context, query.filters, self._authorizer.routing_fields(),
        )
        auth, _ = self._authorize_with_context(
            security, context.scope, Action.READ, "search",
            context=policy_context, require_space=bool(context.scope.space),
        )
        resource = self._resource_descriptor(context.scope, Action.READ, "", policy_context)
        members = self._member_store()
        current = dimensions_of(context.scope, coordinates)
        plan = self._authorizer.authorize_collective_search(
            auth=security.auth,
            resource=ResourceDescriptor(
                Action.READ, "collective_search", context.scope, attributes=resource.attributes,
            ),
            environment=AuthorizationEnvironment.from_request(security, now=datetime.now(UTC)),
            memberships=members.contributors(context.scope), current=current,
            limit=COLLECTIVE_MEMBER_LIMIT,
        )
        if plan is None:
            self._log(security.auth.actor, "search", target_scope=context.scope, decision="deny")
            raise PermissionDeniedError("authorization policy does not permit collective search")
        policy_clauses = _routing_clauses_of(policy_context, self._routing_fields_for("search"))
        policy_clauses.append(EXCLUDE_CAPABILITIES)
        if self._queries.retrieval_pipeline_filter(query.pipeline) is None:
            filters = and_merge(query.filters, policy_clauses)
            route = route_value_of(query.extensions, filters, self._route_key())
            policy_clauses.append(_type_isolation_clause(route))

        active = set(members.active_dimensions(context.scope)).intersection(current)
        policy_clauses.append(diary_visibility(dimensions_of(context.scope, bound), active))
        merged, failures = self._recall_authorized_targets(
            [
                SpaceRecallTarget(target.scope, (target.filters, *policy_clauses))
                for target in plan.targets
            ],
            query,
            bucket=lambda scope: json.dumps([scope.space, scope.user, scope.agent, scope.session]),
        )
        merged.errors.extend(failures)
        if plan.omitted:
            merged.errors.append(space_error(
                "collective", "FanoutLimit", f"{plan.omitted} contributor scopes were omitted",
            ))
            _logger.warning("collective recall omitted %d contributor scopes", plan.omitted)
        auth["collective_contributors"] = str(len(plan.targets) - 1)
        auth["collective_omitted"] = str(plan.omitted)
        auth["collective_targets"] = json.dumps([
            [target.scope.user, target.scope.agent, target.scope.session]
            for target in plan.targets if target.scope != context.scope
        ], separators=(",", ":"))
        self._log(security.auth.actor, "search", target_scope=context.scope, detail=auth)
        return merged

    def _collective_operator(
        self,
        dimension: Dimension,
        security: RequestSecurityContext,
        operation: str,
        operator_scope: Scope | None = None,
        *,
        initialize: bool = False,
        read_only: bool = False,
    ) -> Scope | None:
        target = Scope(org=dimension.org, space=dimension.space)
        self._require_trusted_context(
            security, _TrustedRequestTarget(Action.MANAGE_SPACE, operation, target)
        )
        actor = security.auth.actor
        auth = security.auth
        admin = not auth.delegation_id and (
            auth.role is Role.ROOT or (auth.role is Role.ADMIN and actor.org == dimension.org)
        )
        if admin:
            self._authorize(security, target, Action.MANAGE_SPACE, operation, require_space=False)
            return None
        if initialize or actor.org != dimension.org or actor.space not in ("", dimension.space):
            self._log(actor, operation, dimension.id, target_scope=target, decision="deny")
            raise PermissionDeniedError(operation)
        default = Scope(org=actor.org, space=dimension.space, user=actor.user, agent=actor.agent)
        operator = operator_scope if operator_scope is not None else default
        if (
            (operator.org, operator.space) != (dimension.org, dimension.space)
            or (auth.delegation_id and not read_only)
        ):
            self._log(actor, operation, dimension.id, target_scope=target, decision="deny")
            raise PermissionDeniedError(operation)
        _, effective = self._authorize_with_context(
            security,
            operator,
            Action.READ,
            operation,
            require_space=False,
        )
        if not auth.delegation_id:
            attributes = effective.metadata if effective is not None else {}
            path = PrincipalPath(
                attributes.get(ATTR_PRINCIPAL_PATH, PrincipalPath.USER_AGENT.value),
            )
            if not scope_covers(default, operator, principal_path=path):
                self._log(actor, operation, dimension.id, target_scope=target, decision="deny")
                raise PermissionDeniedError(operation)
        return operator

    def init_collective_dimension(
        self,
        dimension: Dimension,
        members: Sequence[Member],
        *,
        security: RequestSecurityContext,
        operator_scope: Scope | None = None,
    ) -> tuple[Member, ...]:
        operation = "init_collective_dimension"
        self._collective_operator(dimension, security, operation, operator_scope, initialize=True)
        self._ensure_audit_integrity_healthy()
        host_managed = security.auth.actor.user == COLLECTIVE_MANAGER_ID
        enrolled = self._member_store().initialize(dimension, members, host_managed=host_managed)
        self._log(security.auth.actor, operation, dimension.id)
        return enrolled

    def add_collective_members(
        self,
        dimension: Dimension,
        members: Sequence[Member],
        *,
        security: RequestSecurityContext,
        operator_scope: Scope | None = None,
    ) -> tuple[Member, ...]:
        operation = "add_collective_members"
        operator = self._collective_operator(dimension, security, operation, operator_scope)
        self._ensure_audit_integrity_healthy()
        enrolled = self._member_store().upsert(dimension, members, operator=operator)
        self._log(security.auth.actor, operation, dimension.id)
        return enrolled

    def remove_collective_members(
        self,
        dimension: Dimension | None,
        targets: Sequence[Scope],
        *,
        security: RequestSecurityContext,
        operator_scope: Scope | None = None,
    ) -> int:
        operation = "remove_collective_members"
        if dimension is None:
            return self._retire_collective_subjects(targets, security, operator_scope)
        operator = self._collective_operator(dimension, security, operation, operator_scope)
        self._ensure_audit_integrity_healthy()
        removed = self._member_store().depart(dimension, targets, operator=operator)
        self._log(security.auth.actor, operation, dimension.id)
        return removed

    def _retire_collective_subjects(self, targets, security, operator_scope) -> int:
        operation = "remove_collective_members"
        actor = security.auth.actor
        self._require_trusted_context(
            security, _TrustedRequestTarget(Action.MANAGE_SPACE, operation, actor),
        )
        if (
            operator_scope is not None or security.auth.delegation_id
            or security.auth.role not in (Role.ADMIN, Role.ROOT)
        ):
            raise PermissionDeniedError("retiring an expert requires an organization admin")
        if not targets or any(t.session or not t.agent or t.org != actor.org for t in targets):
            raise ValidationError("retirement requires stable experts in the current organization")
        homes = {(t.org, t.space) for t in targets}
        for org, space in homes:
            self._authorize(security, Scope(org=org, space=space), Action.MANAGE_SPACE,
                            operation, require_space=False)
        self._ensure_audit_integrity_healthy()
        members = self._member_store()
        removed = 0
        for subject in targets:
            for dimension in members.active_dimensions(subject):
                if dimension.kind in ("team", "group"):
                    removed += members.depart(dimension, [subject])
        self._log(actor, operation, detail={"departed_memberships": str(removed)})
        return removed

    def list_collective_members(
        self,
        dimension: Dimension,
        *,
        status: MemberStatus | None = None,
        security: RequestSecurityContext,
        operator_scope: Scope | None = None,
    ) -> tuple[Member, ...]:
        operation = "list_collective_members"
        operator = self._collective_operator(
            dimension, security, operation, operator_scope, read_only=True,
        )
        rows = self._member_store().members(dimension)
        if operator is not None and not any(
            row.scope == operator and row.status == "active" for row in rows
        ):
            self._log(security.auth.actor, operation, dimension.id, decision="deny")
            raise PermissionDeniedError(operation)
        self._log(security.auth.actor, operation, dimension.id)
        return tuple(row for row in rows if status is None or row.status == status)
