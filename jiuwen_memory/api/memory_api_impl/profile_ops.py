# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Owner-scoped Dreaming profile access and consolidation entry points."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from functools import partial
from threading import Lock

from jiuwen_memory.api.collective import Dimension, collective_coordinates
from jiuwen_memory.common.errors import (
    NotFoundError,
    PermissionDeniedError,
    UnsupportedCapabilityError,
    ValidationError,
)
from jiuwen_memory.common.loop_runner import run_coro_sync
from jiuwen_memory.common.security.basic_sec.authorization.space_roles import SpaceAction
from jiuwen_memory.common.security.basic_sec.types import Action, RequestSecurityContext
from jiuwen_memory.common.type_def import (
    MD_FILENAME_KEY,
    CandidateGroup,
    CandidateSource,
    Context,
    MemoryUnit,
    Scope,
)
from jiuwen_memory.common.type_def.memory_filter import collective_destination_of
from jiuwen_memory.construction import EvolveMode, EvolveResult
from jiuwen_memory.construction.dreaming import MemoryConsolidationOperator
from jiuwen_memory.control.jobs_impl.evolve_job import run_consolidation
from jiuwen_memory.storage.markdown_impl import profile_document
from jiuwen_memory.storage.markdown_impl._md_path import (
    collective_document_lineage,
    collective_document_target,
    memory_document_directory,
)
from jiuwen_memory.storage.security import StorageAccessContext


class ProfileOpsMixin:
    """Authorize profile operations and dispatch to the existing profile and Dreaming services."""

    @staticmethod
    def _profile_storage_access(security: RequestSecurityContext) -> StorageAccessContext:
        return StorageAccessContext(actor=security.auth.actor, attributes=dict(security.attributes))

    def _require_profile(self):
        if self._profile_summary is None:
            raise UnsupportedCapabilityError(
                "profile_summary", "document", type(self._engine).__name__,
                self._profile_unavailable_reason,
            )
        return self._profile_summary

    def memory_consolidation_activity(
        self, scope: Scope, *, security: RequestSecurityContext,
    ) -> dict:
        actor = security.auth.actor
        if scope != Scope(org=actor.org, space=actor.space, user=actor.user):
            raise PermissionDeniedError("Memory consolidation activity requires the owner")
        self._require_memory_consolidation()
        self._authorize(security, scope, Action.READ, "job_status")
        return self._dreaming.consolidation_activity(scope)

    def _require_memory_consolidation(self) -> MemoryConsolidationOperator:
        operation = self._memory_consolidation
        if operation is None:
            reason = (
                "Document storage does not support memory consolidation" if self._document_mode
                else "KV does not support atomic memory consolidation writes"
            )
            raise UnsupportedCapabilityError(
                "memory_consolidation", "storage", type(self._engine).__name__, reason,
            )
        return operation

    def _validate_consolidation_mode(
        self, mode: EvolveMode, candidate: CandidateSource | dict | None,
    ) -> None:
        if mode is EvolveMode.MEMORY_CONSOLIDATE:
            self._require_memory_consolidation()
        self._engine.validate_evolve_mode(mode, candidate)

    def _authorize_profile_owner(self, scope: Scope, security: RequestSecurityContext) -> None:
        profile_document.profile_id(scope)
        actor = security.auth.actor
        if scope != Scope(org=actor.org, space=actor.space, user=actor.user):
            raise PermissionDeniedError(message="Profile summary requires the owner identity")
        self._authorize(security, scope, Action.READ, "summary")

    def _consolidation_targets(self, scope: Scope, security: RequestSecurityContext):
        if not self._document_mode:
            actor = security.auth.actor
            if scope == Scope(org=actor.org, space=actor.space, user=actor.user):
                self._authorize(security, scope, Action.READ, "list")
                return [(None, [scope, *self._queries.candidate_scopes()])]
            coordinates = self._require_collective_subject(
                scope, security, Action.WRITE, "evolve",
            )
            members = self._member_store()
            active_dimensions = members.active_dimensions(scope)
            targets = []
            for kind in ("project", "team"):
                if kind not in coordinates:
                    continue
                dimension = Dimension(scope.org, scope.space, kind, coordinates[kind])
                if dimension in active_dimensions:
                    targets.append((dimension, [
                        member.scope for member in members.members(dimension)
                        if member.status == "active" and member.scope.user == scope.user
                    ]))
            if not targets:
                raise PermissionDeniedError("Memory consolidation requires active membership")
            return targets
        if not scope.agent and not scope.session:
            self._authorize_profile_owner(scope, security)
            return [(None, [scope, *self._queries.candidate_scopes()])]
        coordinates = collective_coordinates(security) or {}
        targets = []
        denied = None
        for target in ("project", "team", "agent"):
            if target == "agent" and scope.agent in {"", "main_agent"}:
                continue
            if target != "agent" and not coordinates.get(target):
                continue
            context = Context(scope=scope, extensions={"collective_target": target})
            try:
                paths, buckets, _ = self._collective_document_scope(
                    context, "MEMORY.md", security, Action.WRITE,
                )
            except PermissionDeniedError as exc:
                denied = exc
                continue
            writable_buckets = buckets
            if target != "agent":
                dimension = Dimension(scope.org, scope.space, target, coordinates[target])
                members = self._member_store().members(dimension)
                active = [member.scope for member in members if member.status == "active"]
                writable_buckets = [bucket for bucket in buckets if bucket in active]
            targets.extend((path, writable_buckets) for path in paths)
        if not targets:
            if denied is not None:
                raise denied
            raise PermissionDeniedError(
                "Memory consolidation requires an owner or a bound project/team",
            )
        # Write child facts before a parent publishes a summary of the subtree.
        return sorted(targets, key=lambda item: item[0].count("/"), reverse=True)

    def _consolidate_units(
        self, scope: Scope, security: RequestSecurityContext,
        check_cancelled: Callable[[], None], groups: list[CandidateGroup] | None,
        result: EvolveResult, run: ExitStack,
    ) -> list[Callable[[], list[str]]]:
        summaries = []
        published = Lock()

        def record_summary(path: str) -> None:
            with published:
                result.summary_paths.append(path)
                result.document_published = True

        access = self._profile_storage_access(security)
        for path, candidates in self._consolidation_targets(scope, security):
            check_cancelled()
            buckets = self._consolidation_buckets(scope, security, path, candidates)
            self._run_consolidation(
                scope, security, check_cancelled, groups, path, buckets, access, result, run,
            )

            if self._long_term_summary is not None and groups is None and buckets:
                summaries.append(partial(
                    self._summarize_target, scope, security, check_cancelled, path, buckets,
                    access, record_summary,
                ))
        return summaries

    def _consolidation_buckets(self, scope, security, path, candidates) -> list[Scope]:
        buckets = []
        for bucket in candidates:
            if path is None and (scope.org, scope.space, scope.user) != (
                bucket.org, bucket.space, bucket.user,
            ):
                continue
            if bucket in buckets:
                continue
            try:
                operation = "summary" if self._document_mode else "list"
                self._authorize(security, bucket, Action.READ, operation)
            except PermissionDeniedError:
                continue
            buckets.append(bucket)
        return buckets

    def _can_read_summary_input(
        self, unit: MemoryUnit, security: RequestSecurityContext, *,
        consolidation_owner: Scope | None = None,
    ) -> bool:
        try:
            context = run_coro_sync(self._queries.permission_context_for_unit(unit.id, unit.scope))
            self._authorize(
                security, context.scope, Action.READ, "get", unit.id, context=context,
            )
            self._guard_collective_unit(unit, security, consolidation_owner=consolidation_owner)
        except (NotFoundError, PermissionDeniedError):
            return False
        return True

    def _run_consolidation(
        self, scope, security, check_cancelled, groups, path, buckets, access, result, run,
    ) -> None:
        def matches(unit: MemoryUnit) -> bool:
            metadata = unit.system_metadata
            filename = str(metadata.get(MD_FILENAME_KEY, "")).replace("\\", "/")
            if isinstance(path, Dimension):
                return (
                    collective_destination_of(metadata) == path.kind
                    and metadata.get(path.kind) == path.id
                )
            if path is None:
                return True
            return memory_document_directory(filename) == memory_document_directory(path)

        consolidation_owner = scope if path is None and not security.auth.delegation_id else None

        def authorize_read(unit: MemoryUnit) -> bool:
            return self._can_read_summary_input(
                unit, security, consolidation_owner=consolidation_owner,
            )

        def authorize_write(unit: MemoryUnit, retired: bool) -> None:
            self._ensure_space_writable(unit.scope)
            context = run_coro_sync(self._queries.permission_context_for_unit(unit.id, unit.scope))
            action = Action.DELETE if retired else Action.UPDATE
            operation = "delete" if retired else "update"
            self._authorize(security, context.scope, action, operation, unit.id, context=context)
            self._guard_collective_unit(unit, security, consolidation_owner=consolidation_owner)
            if path is not None:
                authorized = self._consolidation_targets(scope, security)
                current = [members for value, members in authorized if value == path]
                if not any(unit.scope in members for members in current):
                    raise PermissionDeniedError("Memory consolidation membership changed")

        document = path if isinstance(path, str) else None
        target = (path.kind, path.id) if isinstance(path, Dimension) else None
        operation = self._require_memory_consolidation()
        progress_options = {"run": run} if operation.supports_deferred_progress else {}
        operation.consolidate_units(
            scope, buckets, document, matches, authorize_read, authorize_write,
            check_cancelled, access, groups, collective=target, result=result,
            replay_personal=self._document_mode and consolidation_owner is not None,
            **progress_options,
        )

    def _summarize_target(
        self, scope, security, check_cancelled, path, buckets, access, record_summary,
    ) -> list[str]:
        check_cancelled()
        document = path if isinstance(path, str) else None
        coordinates = collective_document_target(document) if document else None
        if coordinates is not None and coordinates[0] == "agent":
            coordinates = None

        def inputs(candidates: list[Scope]) -> list[Scope]:
            if coordinates is not None:
                dimension = Dimension(scope.org, scope.space, *coordinates)
                members = [
                    member.scope for member in self._member_store().members(dimension)
                    if member.status == "active"
                ]
                allowed_members = self._consolidation_buckets(scope, security, path, members)
                if len(allowed_members) != len(members):
                    return []
                owners = {(m.org, m.space, m.user) for m in allowed_members}
                candidates = [*allowed_members, *(
                    bucket for bucket in self._queries.candidate_scopes()
                    if (bucket.org, bucket.space, bucket.user) in owners
                )]
            return self._consolidation_buckets(scope, security, path, candidates)

        summary_buckets = inputs(buckets)

        def authorize_publish() -> None:
            self._dreaming.check_authorization(security, scope, EvolveMode.MEMORY_CONSOLIDATE)
            current = dict(self._consolidation_targets(scope, security))
            if path not in current or inputs(current[path]) != summary_buckets:
                raise PermissionDeniedError("Long-term summary membership changed")

        def summary_matches(unit: MemoryUnit) -> bool:
            if document is None:
                return True
            filename = str(unit.system_metadata.get(MD_FILENAME_KEY) or "")
            source = memory_document_directory(filename)
            directory = memory_document_directory(document)
            if source == directory or source.startswith(f"{directory}/"):
                return True
            # An older flat document may carry the same collective coordinates.
            # Keep nested targets isolated by their enclosing project/team.
            lineage = collective_document_lineage(document)
            source_lineage = collective_document_lineage(filename)
            return bool(lineage) and all(
                source_lineage.get(kind) == identifier for kind, identifier in lineage.items()
            )

        if summary_buckets:
            return self._long_term_summary.summarize_documents(
                scope, summary_buckets, document, summary_matches,
                lambda unit: self._can_read_summary_input(unit, security),
                check_cancelled, access, authorize_publish=authorize_publish,
                on_publish=record_summary,
            )
        return []

    def _read_profile_summary(
        self, scope: Scope, *, security: RequestSecurityContext,
    ) -> dict[str, str]:
        self._authorize_profile_owner(scope, security)
        access = self._profile_storage_access(security)
        body, revision = self._require_profile().read(scope, access)
        self._log(security.auth.actor, "summary", target_scope=scope)
        body, keywords = profile_document.split_keywords(body)
        result = {"body": body, "revision": revision}
        if keywords:
            result["keywords"] = keywords
        return result

    def _read_long_term_summary(
        self, scope: Scope, documents: tuple[str, ...], *, security: RequestSecurityContext,
    ) -> dict[str, str]:
        if self._long_term_summary is None:
            raise UnsupportedCapabilityError(
                "long_term_summary", "document", type(self._engine).__name__,
            )
        access = self._profile_storage_access(security)
        for source in documents:
            snapshot = self._long_term_summary.read(
                scope, source, lambda unit: self._can_read_summary_input(unit, security), access,
            )
            if snapshot["body"]:
                return snapshot
        return {"body": "", "revision": ""}

    def _edit_profile_summary(
        self, scope: Scope, body: str, revision: str, *, security: RequestSecurityContext,
    ) -> dict[str, str]:
        if not isinstance(body, str) or not isinstance(revision, str):
            raise ValidationError("Profile summary body and revision must be strings")
        self._authorize_profile_owner(scope, security)
        self._authorize(
            security, scope, Action.WRITE, "summary", space_action=SpaceAction.UPDATE,
        )
        self._ensure_space_writable(scope)
        self._ensure_audit_integrity_healthy()
        body, revision = self._require_profile().edit(
            scope, body, revision, self._profile_storage_access(security),
        )
        self._log(security.auth.actor, "summary", target_scope=scope)
        return {"body": body, "revision": revision}

    def _execute_memory_consolidation(
        self, scope: Scope, security: RequestSecurityContext,
        check_cancelled: Callable[[], None],
        groups: list[CandidateGroup] | None, result: EvolveResult,
    ) -> None:
        self._ensure_audit_integrity_healthy()
        self._dreaming.check_authorization(security, scope, EvolveMode.MEMORY_CONSOLIDATE)
        publish_profile = (
            self._document_mode and self._profile_summary is not None
            and not (scope.agent or scope.session)
        )
        if publish_profile:
            self._authorize_profile_owner(scope, security)
            self._authorize(
                security, scope, Action.WRITE, "summary", space_action=SpaceAction.UPDATE,
            )

        def consolidate(run: ExitStack) -> list[Callable[[], list[str]]]:
            tasks = self._consolidate_units(scope, security, check_cancelled, groups, result, run)
            self._log_consolidation(scope, security, result)
            return tasks

        profile = partial(
            self._summarize_profile, scope, security, check_cancelled, groups, result,
        ) if publish_profile else None
        run_consolidation(consolidate, profile, check_cancelled, result)

    def _summarize_profile(
        self, scope: Scope, security: RequestSecurityContext, check_cancelled: Callable[[], None],
        groups: list[CandidateGroup] | None, result: EvolveResult,
    ) -> str | None:
        def authorized(scopes: list[Scope]) -> list[Scope]:
            readable = []
            for bucket in scopes:
                check_cancelled()
                try:
                    self._authorize(security, bucket, Action.READ, "summary")
                except PermissionDeniedError:
                    continue
                readable.append(bucket)
            return readable

        access = self._profile_storage_access(security)
        summary = self._require_profile()
        if groups is not None and (result.updated_ids or result.superseded_ids):
            groups = summary.refresh_consolidated_groups(scope, groups, result, authorized, access)

        def record_profile(path: str) -> None:
            result.profile_path = path
            result.profile_updated = True
            result.document_published = True

        path = summary.summary(
            scope, authorized, check_cancelled, access, groups,
            authorize_read=lambda unit: self._can_read_summary_input(
                unit, security, consolidation_owner=scope,
            ),
            on_publish=record_profile,
        )
        self._log(security.auth.actor, "summary", target_scope=scope)
        return path

    def _log_consolidation(
        self, scope: Scope, security: RequestSecurityContext, result: EvolveResult,
    ) -> None:
        self._log(security.auth.actor, "evolve", target_scope=scope, detail={
            "updated_ids": ",".join(result.updated_ids),
            "archived_ids": ",".join(result.archived_ids),
            "superseded_ids": ",".join(result.superseded_ids),
            "deferred_ids": ",".join(result.deferred_ids),
        })
