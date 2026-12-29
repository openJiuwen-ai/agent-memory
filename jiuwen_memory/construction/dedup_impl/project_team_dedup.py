# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Project facts and team conclusions occupy separate comparison ranges."""
from __future__ import annotations

from datetime import date

from jiuwen_memory.common.type_def import (
    MD_FILENAME_KEY,
    FilterClause,
    FilterOp,
    LifecycleState,
    MemoryUnit,
)
from jiuwen_memory.common.type_def.filter import and_merge
from jiuwen_memory.common.type_def.memory_filter import matches_memory_unit
from jiuwen_memory.construction.dedup import (
    DedupProducer,
    credential_filter_clause,
    is_credential_dedup_isolated,
    is_credential_unit,
    is_memory_class_dedup_isolated,
)
from jiuwen_memory.construction.dedup_impl.shadow_dedup import (
    ShadowDedup,
    build_shadow_dedup,
    candidate_project,
)
from jiuwen_memory.storage.markdown_impl._md_blocks import content_hash, document_line
from jiuwen_memory.storage.markdown_impl._md_path import collective_document_path
from jiuwen_memory.storage.types import FilterExpr


class ProjectTeamDedup(ShadowDedup):
    """Reuse similarity recall while separating conclusions from ordinary facts."""

    @classmethod
    def contains_exact(cls, shadow, candidate: MemoryUnit) -> bool:
        content = document_line(candidate.content)
        ids = shadow.find_unit_ids_by_content_hash(candidate.scope, content_hash(content))
        filters = cls.recall_filter(candidate)
        metadata = candidate.system_metadata
        destination = metadata.get("collective_destination")
        document = None
        if destination in {"project", "team", "agent", "group"}:
            key = candidate.scope.agent if destination == "agent" else metadata.get(destination)
            if isinstance(key, str) and key:
                filename = (
                    f"{date.today().isoformat()}.md"
                    if metadata.get("memory_class") == "daily_memory" else "MEMORY.md"
                )
                document = collective_document_path(
                    destination, key, filename,
                    project=str(metadata.get("collective_parent_project") or ""),
                    team=str(metadata.get("collective_parent_team") or ""),
                )
        return any(
            old.content == content
            and (document is None or old.system_metadata.get(MD_FILENAME_KEY) == document)
            and matches_memory_unit(old, filters)
            and not is_credential_dedup_isolated(candidate, old)
            and not is_memory_class_dedup_isolated(candidate, old)
            for old in shadow.get_units(candidate.scope, ids)
        )

    @staticmethod
    def recall_filter(candidate: MemoryUnit) -> FilterExpr | None:
        project = candidate_project(candidate)
        is_credential = is_credential_unit(candidate)
        clauses = [
            FilterClause("lifecycle", FilterOp.IN, [LifecycleState.ACTIVE.value]),
            credential_filter_clause(candidate),
        ]
        metadata = candidate.system_metadata or {}
        destination = metadata.get("collective_destination")
        memory_class = metadata.get("memory_class", "")
        destination_field = "system_metadata.collective_destination"
        class_field = "system_metadata.memory_class"
        if destination:
            dimensions = ("project", "team", "group")
            if memory_class != "daily_memory":
                dimensions = (destination,) if destination in dimensions else ()
            clauses.extend(
                FilterClause(
                    f"system_metadata.collective.{dimension}",
                    FilterOp.EQ,
                    metadata.get(dimension, ""),
                )
                for dimension in dimensions
            )
            clauses.append(FilterClause(class_field, FilterOp.EQ, memory_class))
            clauses.append(FilterClause(destination_field, FilterOp.EQ, destination))
            clauses.append(FilterClause(
                "system_metadata.collective.shareable",
                FilterOp.EQ,
                memory_class != "daily_memory" and metadata.get("shareable") is True,
            ))
        elif metadata.get("memory_class") == "team_memory":
            clauses.extend([
                FilterClause("system_metadata.project", FilterOp.EQ, project),
                FilterClause("system_metadata.team", FilterOp.EQ, metadata.get("team", "")),
                FilterClause("system_metadata.memory_class", FilterOp.EQ, "team_memory"),
            ])
        else:
            if not is_credential and memory_class == "user_profile":
                clauses.append(FilterClause(class_field, FilterOp.EQ, "user_profile"))
            elif not is_credential and memory_class == "daily_memory":
                # Match the same visibility boundary used by Team's ordinary-project search.
                personal = metadata.get("personal_daily") == "true"
                clauses.extend([
                    FilterClause(class_field, FilterOp.EQ, "daily_memory"),
                    FilterClause(destination_field, FilterOp.EQ, ""),
                    FilterClause(
                        "system_metadata.personal_daily", FilterOp.EQ if personal else FilterOp.NE,
                        "true",
                    ),
                ])
                if personal:
                    clauses.append(FilterClause("system_metadata.project", FilterOp.EQ, project))
                    return and_merge(None, clauses)
            else:
                clauses.extend([
                    FilterClause(
                        class_field,
                        FilterOp.NOT_IN,
                        ["user_profile", "daily_memory", "team_memory"],
                    ),
                    FilterClause(destination_field, FilterOp.EQ, ""),
                ])
            if project:
                clauses.append(FilterClause("system_metadata.project", FilterOp.IN, ["", project]))
        return and_merge(None, clauses)


@DedupProducer.register("project_team")
def _build(config):
    return build_shadow_dedup(config, ProjectTeamDedup)
