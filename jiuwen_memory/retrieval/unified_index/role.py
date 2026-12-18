# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""角色请求的策略边界：普通查询没有角色策略，因而不能遍历角色专属边。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RolePolicy:
    authorized: bool = False
    duties: tuple[str, ...] = ()
    allowed_relation_types: tuple[str, ...] = ()
    allowed_kinds: tuple[str, ...] = ()
    direction: str = "forward"
    max_steps: int = 1
    role: str = ""

    def allows_edge(self, edge: Any, step: int) -> bool:
        if not self.authorized or step > max(1, self.max_steps):
            return False
        if self.role and edge.properties.get("role") and edge.properties.get("role") != self.role:
            return False
        required_duty = str(edge.properties.get("required_duty", ""))
        if required_duty and required_duty not in self.duties and "*" not in self.duties:
            return False
        relation_type = str(edge.properties.get("relation_type", ""))
        if self.allowed_relation_types and relation_type not in self.allowed_relation_types:
            return False
        if self.allowed_kinds:
            value = getattr(edge.kind, "value", str(edge.kind))
            if value not in self.allowed_kinds:
                return False
        edge_step = int(edge.properties.get("max_steps", 1))
        return step <= edge_step

    def allows_direction(self, edge: Any, forward: bool) -> bool:
        if not self.direction or self.direction == "both":
            return True
        if self.direction == "forward":
            return forward
        if self.direction == "backward":
            return not forward
        return False


def role_policy_from_extension(parsed: Any) -> RolePolicy | None:
    raw = None
    if parsed is not None:
        extensions = getattr(parsed, "extensions", {}) or {}
        raw = extensions.get("role_policy") or extensions.get("unified_role_policy")
    if raw is None:
        return None
    if isinstance(raw, RolePolicy):
        return raw
    if isinstance(raw, bool):
        return RolePolicy(authorized=raw)
    if isinstance(raw, dict):
        duties = raw.get("duties") or raw.get("duty") or ()
        if isinstance(duties, str):
            duties = (duties,)
        return RolePolicy(
            authorized=bool(raw.get("authorized", True)),
            duties=tuple(str(item) for item in duties),
            allowed_relation_types=tuple(
                str(item) for item in raw.get("allowed_relation_types", ())
            ),
            allowed_kinds=tuple(str(item) for item in raw.get("allowed_kinds", ())),
            direction=str(raw.get("direction", "forward")),
            max_steps=int(raw.get("max_steps", 1)),
            role=str(raw.get("role", "")),
        )
    return None


__all__ = ["RolePolicy", "role_policy_from_extension"]
