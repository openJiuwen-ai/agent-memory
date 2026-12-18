# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""候选解析：必须经原授权回读器复核权限、过滤、版本与状态后再进入融合。"""

from __future__ import annotations

from typing import Any

from jiuwen_memory.common.errors import AuthenticationError, PermissionDeniedError
from jiuwen_memory.common.type_def import (
    Candidate,
    ExpansionResult,
    NodeKind,
    NodeRef,
    QueryContext,
    ResolvedBatch,
    ResolvedCandidate,
    ScoredMemoryUnit,
)
from jiuwen_memory.common.type_def.retrieval_filter import is_retrieval_candidate


def _scope_key(scope) -> tuple[str, str, str, str, str]:
    return (scope.org, scope.space, scope.user, scope.agent, scope.session)


class UnifiedCandidateResolver:
    def resolve(self, ctx: QueryContext, results: list[ExpansionResult]) -> ResolvedBatch:
        merged: dict[NodeRef, Candidate] = {}
        for result in results:
            for candidate in result.candidates:
                current = merged.get(candidate.memory)
                if current is None:
                    contributions = dict(candidate.contributions)
                    contributions.setdefault(candidate.strategy, candidate.score)
                    merged[candidate.memory] = Candidate(
                        memory=candidate.memory,
                        evidence=candidate.evidence,
                        contributions=contributions,
                        path=candidate.path,
                        snapshot_version=candidate.snapshot_version,
                        score=candidate.score,
                        strategy=candidate.strategy,
                        sources=candidate.sources,
                        truncated=candidate.truncated,
                    )
                    continue
                contributions = dict(current.contributions)
                contributions[candidate.strategy] = max(
                    contributions.get(candidate.strategy, 0.0), candidate.score
                )
                best = current if current.score >= candidate.score else candidate
                merged[candidate.memory] = Candidate(
                    memory=current.memory,
                    evidence=tuple(dict.fromkeys((*current.evidence, *candidate.evidence))),
                    contributions=contributions,
                    path=best.path,
                    snapshot_version=best.snapshot_version,
                    score=max(current.score, candidate.score),
                    strategy=best.strategy,
                    sources=tuple(dict.fromkeys((*current.sources, *candidate.sources))),
                    truncated=current.truncated or candidate.truncated,
                )
        if not merged:
            return ResolvedBatch(status="empty")
        if ctx.readback is None:
            return ResolvedBatch(status="failed", diagnostics={"reason": "no_readback"})

        unit_ids = list(dict.fromkeys(ref.id for ref in merged))
        try:
            units = list(ctx.readback(ctx.scope, unit_ids))
        except (AuthenticationError, PermissionDeniedError):
            raise
        except Exception as exc:  # noqa: BLE001 - unavailable stores fail closed
            return ResolvedBatch(
                status="failed",
                diagnostics={"reason": f"readback_failed:{type(exc).__name__}"},
            )
        by_key: dict[tuple[tuple[str, str, str, str, str], str], Any] = {}
        for unit in units:
            by_key[(_scope_key(unit.scope), unit.id)] = unit

        # Cross-session graph nodes carry their own full scope. If the query-scope
        # readback did not return them, re-attempt through the same authorized reader
        # with the candidate's complete scope (the storage PEP still decides access).
        missing_by_scope: dict[tuple[str, str, str, str, str], tuple] = {}
        missing_ids: dict[tuple[str, str, str, str, str], list[str]] = {}
        for ref in merged:
            if (_scope_key(ref.scope), ref.id) in by_key:
                continue
            if ref.kind not in {NodeKind.MEMORY, NodeKind.SUMMARY}:
                continue
            key = _scope_key(ref.scope)
            missing_by_scope[key] = ref.scope
            missing_ids.setdefault(key, []).append(ref.id)
        for key, ids in missing_ids.items():
            scope = missing_by_scope[key]
            try:
                extra_units = list(ctx.readback(scope, list(dict.fromkeys(ids))))
            except (AuthenticationError, PermissionDeniedError):
                raise
            except Exception:  # noqa: BLE001 - missing cross-session readback stays missing
                continue
            for unit in extra_units:
                key = _scope_key(unit.scope)
                if key == _scope_key(scope):
                    by_key[(key, unit.id)] = unit

        resolved: list[ResolvedCandidate] = []
        missing = filtered = 0
        for memory_ref, candidate in sorted(merged.items(), key=lambda item: item[0].key()):
            unit = by_key.get((_scope_key(memory_ref.scope), memory_ref.id))
            if unit is None:
                # Session is the only relaxed dimension in readback; match same principal
                # by id only when unambiguous.
                matches = [
                    value
                    for value in units
                    if value.id == memory_ref.id
                    and value.scope.org == memory_ref.scope.org
                    and value.scope.space == memory_ref.scope.space
                    and value.scope.user == memory_ref.scope.user
                    and value.scope.agent == memory_ref.scope.agent
                ]
                if len(matches) == 1:
                    unit = matches[0]
                elif matches:
                    missing += 1
                    continue
            if unit is None:
                missing += 1
                continue
            parsed = ctx.parsed
            filters = (
                getattr(parsed, "recheck_filters", None) if ctx.filters is None else ctx.filters
            )
            if parsed is not None and not is_retrieval_candidate(unit, parsed, filters=filters):
                filtered += 1
                continue
            resolved.append(
                ResolvedCandidate(
                    memory=unit,
                    contributions=dict(candidate.contributions),
                    evidence=candidate.evidence,
                    path=candidate.path,
                    sources=candidate.sources,
                    strategies=tuple(sorted(candidate.contributions)),
                    score=candidate.score,
                )
            )
        return ResolvedBatch(
            candidates=tuple(resolved),
            dropped_unauthorized=0,
            dropped_missing=missing,
            dropped_filtered=filtered,
            status="ok",
            diagnostics={"merged": len(merged), "readback": len(units)},
        )


def to_scored(result: ResolvedCandidate, rank: int) -> ScoredMemoryUnit:
    from jiuwen_memory.common.type_def import ChannelEvidence, RecallChannel

    return ScoredMemoryUnit(
        unit=result.memory,
        score=result.score,
        channel=RecallChannel.GRAPH,
        evidence=[
            ChannelEvidence(
                channel=RecallChannel.GRAPH,
                rank=rank,
                score=result.score,
                weight=1.0,
                contribution=result.score,
            )
        ],
    )


__all__ = ["UnifiedCandidateResolver", "to_scored"]
