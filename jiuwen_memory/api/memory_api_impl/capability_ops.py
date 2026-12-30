"""Authorization and persistence for reviewed Agent capability samples."""

import asyncio
import hashlib
import json
from dataclasses import replace

from jiuwen_memory.api.capability import AGENT_CAPABILITY, CAPABILITY_ACTOR, CAPABILITY_HOST
from jiuwen_memory.common.errors import ConflictError, PermissionDeniedError
from jiuwen_memory.common.security.types import Action, Surface
from jiuwen_memory.common.type_def import Modality
from jiuwen_memory.common.type_def.filter import FilterClause, FilterOp, and_merge
from jiuwen_memory.control.executor import ExecutorLane

from .local_support import _recall_permission_context, _with_author_marks, _write_permission_context
from .personal_memory import PERSONAL_OPERATOR_VIEW, PERSONAL_PROJECT_SPACE

CAPABILITY_TYPE_FIELD = "system_metadata.memory_type"
EXCLUDE_CAPABILITIES = FilterClause(CAPABILITY_TYPE_FIELD, FilterOp.NOT_IN, [AGENT_CAPABILITY])


def _is_autoswarm_installation(security) -> bool:
    return (
        security.has_valid_origin()
        and security.attributes.get(CAPABILITY_HOST) == "autoswarm"
        and security.auth.auth_method == "local_token"
        and not security.auth.delegation_id
        and bool(security.auth.actor.agent)
    )


def can_view_agent_capabilities(security, scope) -> bool:
    return (
        security.surface is Surface.HTTP
        and _is_autoswarm_installation(security)
        and security.attributes.get("personal.portal") == "true"
        and security.attributes.get(PERSONAL_OPERATOR_VIEW) == "true"
        and security.attributes.get(PERSONAL_PROJECT_SPACE) == scope.space
        and scope == replace(security.auth.actor, space=scope.space)
    )


class CapabilityOpsMixin:
    @staticmethod
    def _agent_capability_actor(scope, security):
        main = security.attributes.get(CAPABILITY_ACTOR, "")
        trusted_main = (
            main and security.surface is Surface.INTERNAL and _is_autoswarm_installation(security)
        )
        if not trusted_main or scope != security.auth.actor or not scope.space:
            raise PermissionDeniedError("agent capabilities require a bound main Agent")
        return main

    async def _add_agent_capability(self, sources, scope, security, target, user_metadata):
        main = self._agent_capability_actor(scope, security)
        sample = dict(user_metadata)
        slot = [main, target, sample["task_id"], sample["review_version"]]
        key = hashlib.sha256(json.dumps(slot, separators=(",", ":")).encode()).hexdigest()
        sample_key = hashlib.sha256(
            json.dumps(slot[:-1], separators=(",", ":")).encode()
        ).hexdigest()
        content = sources[0]["text"].strip()
        digest = hashlib.sha256(
            json.dumps([content, sample], sort_keys=True).encode()
        ).hexdigest()
        sample["agent_id"] = target
        metadata = _with_author_marks({
            "memory_class": "long_term_memory",
            "project": scope.space,
            "capability_target": target,
            "capability_reviewer": main,
            "capability_operation": key,
            "capability_sample": sample_key,
            "capability_digest": digest,
            "memory_type": AGENT_CAPABILITY,
            "source_app": "autoswarm",
            "shareable": False,
            "infer": False,
        }, security.auth.actor)
        await self._run_blocking(ExecutorLane.IO, self._ensure_audit_integrity_healthy)
        auth = await self._run_blocking(
            ExecutorLane.IO, self._authorize_and_check, security, scope,
            _write_permission_context(scope, None, metadata), None, metadata,
        )
        with self._receipt_claim(scope, key):
            existing, _ = await self._queries.list_with_permission_contexts(
                scope, limit=1, memory_types=[AGENT_CAPABILITY],
                filters=and_merge(None, [
                    FilterClause("system_metadata.capability_operation", FilterOp.EQ, key)
                ]),
            )
            if existing.items:
                unit = existing.items[0]
                if unit.system_metadata.get("capability_digest") != digest:
                    raise ConflictError("agent capability review version already exists")
                units = [unit]
            else:
                if self._privacy is not None:
                    content = self._privacy.preview(content)
                units = await self._commands.write(
                    content, scope, Modality.TEXT, system_metadata=metadata, user_metadata=sample,
                    merge_extract=False,
                )
        self._log(security.auth.actor, "add", target_scope=scope, detail={
            **auth, "profile_reviewer": main, "profile_target": target,
        })
        return units

    async def _latest_capability_hits(self, scope, items, top_k):
        current = []
        seen = set()
        for item in items:
            key = item.system_metadata.get("capability_sample")
            if not key or key in seen:
                continue
            version = item.user_metadata["review_version"]
            newer, _ = await self._queries.list_with_permission_contexts(
                scope, limit=1, memory_types=[AGENT_CAPABILITY],
                filters=and_merge(None, [
                    FilterClause("system_metadata.capability_sample", FilterOp.EQ, key),
                    FilterClause("user_metadata.review_version", FilterOp.GT, version),
                ]),
            )
            if newer.items:
                continue
            seen.add(key)
            current.append(item)
            if len(current) == top_k:
                break
        return current

    def _search_agent_capabilities(self, context, query, security):
        main = self._agent_capability_actor(context.scope, security)
        policy = _recall_permission_context(
            context, query.filters, self._authorizer.routing_fields(),
        )
        auth, _ = self._authorize_with_context(
            security, context.scope, Action.READ, "search", context=policy, require_space=True,
        )
        clauses = (
            FilterClause(CAPABILITY_TYPE_FIELD, FilterOp.EQ, AGENT_CAPABILITY),
            FilterClause("system_metadata.project", FilterOp.IN, ["", context.scope.space]),
        )

        async def recall():
            result = await self._queries.recall(context.scope, replace(
                query, filters=and_merge(query.filters, clauses), top_k=min(query.top_k * 3, 100),
            ))
            result.items = await self._latest_capability_hits(
                context.scope, result.items, query.top_k,
            )
            return result

        result = asyncio.run(recall())
        self._log(security.auth.actor, "search", target_scope=context.scope, detail={
            **auth, "profile_reviewer": main,
        })
        return result
