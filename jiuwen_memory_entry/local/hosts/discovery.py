# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Internal evidence model shared by local host probes."""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

LAUNCHER_EXTENSIONS = ("", ".exe", ".cmd", ".bat")


class EvidenceKind(StrEnum):
    """Kinds of local installation evidence a host probe may observe."""

    APP_BUNDLE = "app_bundle"
    WINDOWS_REGISTRATION = "windows_registration"
    EXECUTABLE = "executable"
    CONFIG = "config"


@dataclass(frozen=True)
class InstallEvidence:
    """One observed local fact about a host installation."""

    kind: EvidenceKind
    path: Path
    source: str


@dataclass(frozen=True)
class LauncherOverride:
    """Operator-selected launcher for one canonical host instance."""

    instance_key: str
    path: Path
    operator_confirmed: bool = True


@dataclass(frozen=True)
class HostPresence:
    """Installation, configuration and launcher facts kept separate by design."""

    evidence: tuple[InstallEvidence, ...]
    config_root: Path | None
    launcher: Path | None
    launcher_source: str = ""
    launcher_override: LauncherOverride | None = None
    auto_connect_eligible: bool = False

    @property
    def has_installation_evidence(self) -> bool:
        return any(
            item.kind is not EvidenceKind.CONFIG
            and not (
                item.kind is EvidenceKind.EXECUTABLE
                and item.source == "operator_override"
            )
            for item in self.evidence
        )

    @property
    def foreground_connectable(self) -> bool:
        """Installation evidence or an explicitly confirmed local launcher."""
        return self.has_installation_evidence or (
            self.launcher_override is not None
            and self.launcher_override.operator_confirmed
        )


def launcher_file_names(*names: str) -> tuple[str, ...]:
    """Public launcher candidates shared by discovery and manual validation."""
    return tuple(f"{name}{suffix}" for name in names for suffix in LAUNCHER_EXTENSIONS)


def validated_launcher(host: str, path: Path | str) -> Path | None:
    """Return an absolute executable matching one of the host's public launcher names."""
    from jiuwen_memory_entry.local.hosts.registry import HOSTS

    spec = HOSTS.get(host)
    names = spec.launcher_names if spec is not None else ()
    if not names:
        return None
    try:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            return None
        expected = {name.casefold() for name in launcher_file_names(*names)}
        resolved = candidate.resolve(strict=True)
        if (
            candidate.name.casefold() not in expected
            or not resolved.is_file()
            or not os.access(resolved, os.X_OK)
        ):
            return None
        return candidate.absolute()
    except (OSError, RuntimeError, ValueError):
        return None
