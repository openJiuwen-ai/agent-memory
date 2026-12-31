# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Profiles & config stacking for the kernel surface (in-process assembly).

``OFFLINE`` is the no-external-deps baseline profile. ``load_config`` stacks
layers nearest-wins (later layers override earlier), mirroring how the CLI
applies repeated ``--config`` options on top of ``OFFLINE``. The result keeps
the merged settings, including the ``memory_api`` configuration for the kernel.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from jiuwen_memory.api import SECRET_PARAM_KEYS, ValidationError

OFFLINE: dict[str, Any] = {"profile": "offline"}
# ``local`` is the local-service section (data directory, default space, legacy
# storages). It is read by the entry layer, never by the kernel, but it is a legitimate
# top-level service key as long as kernel configuration stays under ``memory_api``.
_SERVICE_KEYS = frozenset({"profile", "policies", "http", "local", "memory_api"})


def _redact(obj: Any) -> Any:
    """递归把 secret 键的值替换成占位符：``repr(Config)`` 不落明文（安全能力 F04 装配不变量 7）。"""
    if isinstance(obj, dict):
        return {k: ("<redacted>" if k in SECRET_PARAM_KEYS else _redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    return obj


@dataclass
class Config:
    """Resolved configuration handed to :func:`server.build`."""

    profile: str = "offline"
    policies: dict[str, str] = field(default_factory=dict)
    settings: dict[str, Any] = field(default_factory=dict)
    config_paths: tuple[str, ...] = field(default_factory=tuple, repr=False)

    def __post_init__(self) -> None:
        misplaced = self.settings.keys() - _SERVICE_KEYS
        if misplaced:
            keys = ", ".join(sorted(map(repr, misplaced)))
            allowed = ", ".join(sorted(_SERVICE_KEYS))
            message = (
                f"unexpected top-level service configuration keys {keys}. "
                f"Allowed top-level keys are {allowed}. Put kernel configuration under memory_api."
            )
            if "storage" in misplaced:
                message += " Migrate the legacy storage section to memory_api.store_manager."
            raise ValidationError(message)
        memory_api = self.settings.get("memory_api")
        if memory_api is not None and not isinstance(memory_api, dict):
            raise ValidationError("memory_api configuration must be an object")

    def __repr__(self) -> str:
        # settings 是 env 展开后的完整配置：secret 键必须脱敏后才能进诊断输出。
        return (
            f"Config(profile={self.profile!r}, policies={self.policies!r}, "
            f"settings={_redact(self.settings)!r})"
        )


def load_config(layers: list[dict[str, Any]], spaces: Any = None) -> Config:
    """Merge config ``layers`` (nearest-wins) into a single :class:`Config`."""
    merged: dict[str, Any] = {}
    for layer in layers:
        if layer:
            merged.update(layer)
    policies = merged.get("policies")
    if policies is None:
        # 空 YAML 段（``policies:``）解析为 None；与缺省一样表示“没有策略”，
        # 不能把 None 交给 dict() 抛 TypeError——HTTP/CLI/MCP 都会在装配期崩。
        policies = {}
    if not isinstance(policies, dict):
        raise ValidationError(
            f"policies must be an object, got {type(policies).__name__}"
        )
    return Config(
        profile=str(merged.get("profile", "offline")),
        policies=dict(policies),
        settings=merged,
    )
