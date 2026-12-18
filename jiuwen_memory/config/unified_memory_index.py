# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""统一记忆索引的严格配置解析。

`unified_memory_index.<name>.params` 承载完整模板；`enabled=true` 时先复制内置全开模板，
再逐字段覆盖。解析结果不可变，并携带内容指纹作为配置版本。未绑定或 `enabled=false`
时不产生运行时对象，旧链路保持原样。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.factory.factory import Factory

BUILD_KEYS = (
    "source",
    "entity",
    "resolve_entity",
    "event",
    "resolve_event",
    "infer_relation",
    "associate",
    "hierarchy",
    "temporal",
    "role_projection",
    "stored",
    "session_tree",
    "session_pairs",
)
SEED_CHANNELS = ("keyword", "memory", "source", "entity", "event", "relation", "summary")
EDGE_KEYS = (
    "stored",
    "shared_entity",
    "scene",
    "hierarchy",
    "entity",
    "event",
    "semantic",
    "temporal",
    "evidence",
    "role",
    "session_pair",
)
EXPAND_KEYS = (
    "source",
    "rules",
    "time_bonus",
    "bfs",
    "ppr",
    "rollup",
    "down",
    "role_view",
    "related_children",
    "session_dense",
    "session_hierarchy",
    "session_graph",
)
EVIDENCE_KEYS = ("ordered_pack",)
RULES_SCORE_MODES = ("max", "additive")
SEED_POLICIES = ("union", "vector_then_keyword", "fixed")
TREE_ORDERS = ("parallel", "tree_first", "graph_first")
BUDGET_KEYS = (
    "nodes",
    "edges",
    "fanout",
    "hops",
    "tree_depth",
    "candidates",
    "timeout_ms",
)

FULL_TEMPLATE: dict[str, Any] = {
    "version": 1,
    "enabled": True,
    "build": {key: True for key in BUILD_KEYS},
    "seeds": {key: True for key in SEED_CHANNELS},
    "edges": {key: True for key in EDGE_KEYS},
    "expand": {key: True for key in EXPAND_KEYS},
    "evidence": {"ordered_pack": True},
    "rules": {"score_mode": "max"},
    "seed_policy": "union",
    "tree_order": "parallel",
    "seed_k": {
        "keyword": 20,
        "memory": 20,
        "source": 20,
        "entity": 10,
        "event": 10,
        "relation": 20,
        "summary": 10,
    },
    "seed_weight": {
        "keyword": 1.0,
        "memory": 1.0,
        "source": 1.0,
        "entity": 0.8,
        "event": 1.0,
        "relation": 0.8,
        "summary": 1.0,
    },
    "ppr": {"alpha": 0.85, "iterations": 100, "tolerance": 1e-8, "bidirectional": True},
    "budget": {
        "nodes": 2000,
        "edges": 8000,
        "fanout": 32,
        "hops": 3,
        "tree_depth": 1,
        "candidates": 100,
        "timeout_ms": 1500,
    },
    "strict": True,
}

_TOP_KEYS = frozenset(FULL_TEMPLATE)


class UnifiedMemoryIndexProducer(Factory):
    """Configuration-only namespace for named unified index templates.

    Instances are resolved by :func:`resolve_unified_index_config`; there is no
    runtime plugin target to build. Registering the top name keeps the strict
    config parser from rejecting ``unified_memory_index`` sections.
    """

    TOP_NAME = "unified_memory_index"


def _bool(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        raise ValidationError(f"{path} must be a boolean")
    return value


def _positive_int(value: Any, path: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValidationError(f"{path} must be a positive integer")
    return value


def _finite_number(value: Any, path: str, *, positive: bool = False) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValidationError(f"{path} must be a finite number")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise ValidationError(f"{path} must be a finite number")
    if positive and number <= 0:
        raise ValidationError(f"{path} must be positive")
    return number


def _mapping(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValidationError(f"{path} must be a mapping")
    return value


def _reject_unknown(value: Mapping[str, Any], allowed: frozenset[str], path: str) -> None:
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        raise ValidationError(f"{path} has unknown fields: {', '.join(unknown)}")


def _checked_bool_group(value: Any, allowed: tuple[str, ...], path: str) -> dict[str, bool]:
    mapping = _mapping(value, path)
    _reject_unknown(mapping, frozenset(allowed), path)
    result: dict[str, bool] = {}
    for key, item in mapping.items():
        result[key] = _bool(item, f"{path}.{key}")
    return result


def _checked_channel_map(
    value: Any,
    path: str,
    *,
    positive: bool,
    integer: bool,
) -> dict[str, Any]:
    mapping = _mapping(value, path)
    _reject_unknown(mapping, frozenset(SEED_CHANNELS), path)
    result: dict[str, Any] = {}
    for key, item in mapping.items():
        child = f"{path}.{key}"
        result[key] = (
            _positive_int(item, child) if integer else _finite_number(item, child, positive=True)
        )
    return result


def _merge(base: dict[str, Any], override: Mapping[str, Any], path: str) -> None:
    for key, value in override.items():
        child = f"{path}.{key}"
        if isinstance(base.get(key), dict):
            if not isinstance(value, Mapping):
                raise ValidationError(f"{child} must be a mapping")
            nested = _mapping(value, child)
            _reject_unknown(nested, frozenset(base[key]), child)
            _merge(base[key], nested, child)
        else:
            base[key] = value


@dataclass(frozen=True)
class UnifiedIndexConfig:
    """解析后的不可变配置。"""

    enabled: bool
    build: Mapping[str, bool]
    seeds: Mapping[str, bool]
    edges: Mapping[str, bool]
    expand: Mapping[str, bool]
    evidence_ordered_pack: bool
    rules_score_mode: str
    seed_policy: str
    tree_order: str
    seed_k: Mapping[str, int]
    seed_weight: Mapping[str, float]
    ppr_alpha: float
    ppr_iterations: int
    ppr_tolerance: float
    ppr_bidirectional: bool
    budget_nodes: int
    budget_edges: int
    budget_fanout: int
    budget_hops: int
    budget_tree_depth: int
    budget_candidates: int
    budget_timeout_ms: int
    strict: bool
    version: int = 1
    name: str = ""
    domain: str = ""
    raw: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def to_dict(self) -> dict[str, Any]:
        """Return the effective complete configuration (without binding metadata)."""
        return {
            "version": self.version,
            "enabled": self.enabled,
            "build": dict(self.build),
            "seeds": dict(self.seeds),
            "edges": dict(self.edges),
            "expand": dict(self.expand),
            "evidence": {"ordered_pack": self.evidence_ordered_pack},
            "rules": {"score_mode": self.rules_score_mode},
            "seed_policy": self.seed_policy,
            "tree_order": self.tree_order,
            "seed_k": dict(self.seed_k),
            "seed_weight": dict(self.seed_weight),
            "ppr": {
                "alpha": self.ppr_alpha,
                "iterations": self.ppr_iterations,
                "tolerance": self.ppr_tolerance,
                "bidirectional": self.ppr_bidirectional,
            },
            "budget": {
                "nodes": self.budget_nodes,
                "edges": self.budget_edges,
                "fanout": self.budget_fanout,
                "hops": self.budget_hops,
                "tree_depth": self.budget_tree_depth,
                "candidates": self.budget_candidates,
                "timeout_ms": self.budget_timeout_ms,
            },
            "strict": self.strict,
        }

    @property
    def fingerprint(self) -> str:
        payload = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()

    def build_enabled(self, key: str) -> bool:
        return bool(self.build.get(key, False))

    def seed_enabled(self, key: str) -> bool:
        return bool(self.seeds.get(key, False))

    def edge_enabled(self, key: str) -> bool:
        return bool(self.edges.get(key, False))

    def expand_enabled(self, key: str) -> bool:
        return bool(self.expand.get(key, False))


def _empty_disabled() -> UnifiedIndexConfig:
    template = deepcopy(FULL_TEMPLATE)
    return _build_config(template, enabled=False, raw={"version": 1, "enabled": False})


def _build_config(
    params: dict[str, Any], *, enabled: bool, raw: Mapping[str, Any]
) -> UnifiedIndexConfig:
    build = {key: bool(params["build"][key]) for key in BUILD_KEYS}
    seeds = {key: bool(params["seeds"][key]) for key in SEED_CHANNELS}
    edges = {key: bool(params["edges"][key]) for key in EDGE_KEYS}
    expand = {key: bool(params["expand"][key]) for key in EXPAND_KEYS}
    return UnifiedIndexConfig(
        enabled=enabled,
        build=MappingProxyType(build),
        seeds=MappingProxyType(seeds),
        edges=MappingProxyType(edges),
        expand=MappingProxyType(expand),
        evidence_ordered_pack=bool(params["evidence"]["ordered_pack"]),
        rules_score_mode=str(params["rules"]["score_mode"]),
        seed_policy=params["seed_policy"],
        tree_order=params["tree_order"],
        seed_k=MappingProxyType({key: int(params["seed_k"][key]) for key in SEED_CHANNELS}),
        seed_weight=MappingProxyType(
            {key: float(params["seed_weight"][key]) for key in SEED_CHANNELS}
        ),
        ppr_alpha=float(params["ppr"]["alpha"]),
        ppr_iterations=int(params["ppr"]["iterations"]),
        ppr_tolerance=float(params["ppr"]["tolerance"]),
        ppr_bidirectional=bool(params["ppr"]["bidirectional"]),
        budget_nodes=int(params["budget"]["nodes"]),
        budget_edges=int(params["budget"]["edges"]),
        budget_fanout=int(params["budget"]["fanout"]),
        budget_hops=int(params["budget"]["hops"]),
        budget_tree_depth=int(params["budget"]["tree_depth"]),
        budget_candidates=int(params["budget"]["candidates"]),
        budget_timeout_ms=int(params["budget"]["timeout_ms"]),
        strict=bool(params["strict"]),
        version=int(params["version"]),
        raw=MappingProxyType(deepcopy(dict(raw))),
    )


def parse_unified_index_config(params: Any) -> UnifiedIndexConfig:
    """严格解析 `params`；未知字段、错误类型、非有限数与无效枚举均抛 ValidationError。"""

    mapping = _mapping(params, "unified_memory_index.<name>.params")
    _reject_unknown(mapping, _TOP_KEYS, "unified_memory_index.<name>.params")

    if "version" in mapping:
        version = _positive_int(mapping["version"], "version")
        if version != 1:
            raise ValidationError("version must be 1")
    enabled_value = mapping.get("enabled", True)
    enabled = _bool(enabled_value, "enabled")
    if not enabled:
        return _empty_disabled()

    merged = deepcopy(FULL_TEMPLATE)
    _merge(merged, mapping, "unified_memory_index")

    _checked_bool_group(merged["build"], BUILD_KEYS, "build")
    _checked_bool_group(merged["seeds"], SEED_CHANNELS, "seeds")
    _checked_bool_group(merged["edges"], EDGE_KEYS, "edges")
    _checked_bool_group(merged["expand"], EXPAND_KEYS, "expand")
    _checked_bool_group(merged["evidence"], EVIDENCE_KEYS, "evidence")
    rules = _mapping(merged["rules"], "rules")
    _reject_unknown(rules, frozenset(("score_mode",)), "rules")
    if rules["score_mode"] not in RULES_SCORE_MODES:
        raise ValidationError("rules.score_mode must be one of: " + ", ".join(RULES_SCORE_MODES))
    _checked_channel_map(merged["seed_k"], "seed_k", positive=True, integer=True)
    _checked_channel_map(merged["seed_weight"], "seed_weight", positive=True, integer=False)

    if set(merged["seeds"]) != set(merged["seed_k"]) or set(merged["seeds"]) != set(
        merged["seed_weight"]
    ):
        raise ValidationError("seeds, seed_k and seed_weight must declare the same channels")
    if not any(merged["seeds"].values()):
        raise ValidationError("at least one seed channel must be enabled")

    if merged["seed_policy"] not in SEED_POLICIES:
        raise ValidationError("seed_policy must be one of: " + ", ".join(SEED_POLICIES))
    if merged["tree_order"] not in TREE_ORDERS:
        raise ValidationError("tree_order must be one of: " + ", ".join(TREE_ORDERS))

    ppr = _mapping(merged["ppr"], "ppr")
    _reject_unknown(ppr, frozenset(("alpha", "iterations", "tolerance", "bidirectional")), "ppr")
    alpha = _finite_number(ppr["alpha"], "ppr.alpha")
    if not 0.0 <= alpha < 1.0:
        raise ValidationError("ppr.alpha must be in [0, 1)")
    _positive_int(ppr["iterations"], "ppr.iterations")
    _finite_number(ppr["tolerance"], "ppr.tolerance", positive=True)
    _bool(ppr["bidirectional"], "ppr.bidirectional")

    budget = _mapping(merged["budget"], "budget")
    _reject_unknown(budget, frozenset(BUDGET_KEYS), "budget")
    for key in BUDGET_KEYS:
        _positive_int(budget[key], f"budget.{key}")

    _bool(merged["strict"], "strict")
    _positive_int(merged["version"], "version")
    return _build_config(merged, enabled=True, raw=mapping)


def resolve_unified_index_config(
    source: Any,
    *,
    domain: str = "default",
    name: str | None = None,
) -> UnifiedIndexConfig | None:
    """Resolve a bound named profile from an AssemblyContext/ComponentConfig/mapping.

    Binding forms (all trusted assembly config):
    - ``globals.unified_memory_index: "full"`` (all domains)
    - ``globals.unified_memory_index: {default: "full", document: "full"}``
    - ``globals.unified_memory_index: {name: "full", domains: ["document"]}``
    - named profile ``default`` is used when no global binding is present.
    A `name` argument selects an explicit named profile (tests/tools).
    Returns None when unbound or disabled.
    """

    ctx = getattr(source, "ctx", source)
    namespaces = getattr(ctx, "namespaces", None)
    globals_map = getattr(ctx, "globals", None)
    if namespaces is None or globals_map is None:
        if isinstance(source, Mapping):
            namespaces = {
                "unified_memory_index": source.get("unified_memory_index", {}),
            }
            globals_map = source.get("globals", {})
        else:
            return None
    profiles = namespaces.get("unified_memory_index", {}) or {}
    if name is None:
        binding = (
            globals_map.get("unified_memory_index") if isinstance(globals_map, Mapping) else None
        )
        if binding is None:
            name = "default" if "default" in profiles else None
        elif isinstance(binding, str):
            name = binding or None
        elif isinstance(binding, Mapping):
            if domain in binding:
                selected = binding[domain]
                if selected is False or selected is None:
                    return None
                name = selected if isinstance(selected, str) else None
            elif "name" in binding:
                domains = binding.get("domains")
                if domains is not None and domain not in domains:
                    return None
                name = binding["name"]
            else:
                return None
        elif binding is False:
            return None
    if not name:
        return None
    entry = profiles.get(name)
    if entry is None:
        raise ValidationError(f"unified_memory_index profile not found: {name}")
    if isinstance(entry, Mapping):
        params = entry.get("params", entry)
    else:
        params = getattr(entry, "params", entry)
    config = parse_unified_index_config(params)
    if not config.enabled:
        return None
    return replace(config, name=name, domain=domain)


__all__ = [
    "BUILD_KEYS",
    "EDGE_KEYS",
    "EXPAND_KEYS",
    "FULL_TEMPLATE",
    "SEED_CHANNELS",
    "SEED_POLICIES",
    "TREE_ORDERS",
    "UnifiedIndexConfig",
    "parse_unified_index_config",
    "resolve_unified_index_config",
]
