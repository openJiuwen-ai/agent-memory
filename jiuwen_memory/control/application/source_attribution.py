# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resolve display sources for explicit and historical local installation metadata."""

from __future__ import annotations

from dataclasses import replace

from jiuwen_memory.common.type_def import MemoryUnit


def legacy_installation_host(value: object) -> str:
    """Parse the historical ``host-<16 lowercase hex>`` installation identity format."""
    if not isinstance(value, str):
        return ""
    host, separator, digest = value.rpartition("-")
    if not separator or not host:
        return ""
    if len(digest) != 16:
        return ""
    if not all(character in "0123456789abcdef" for character in digest):
        return ""
    return host


def memory_source(unit: MemoryUnit) -> str:
    """Resolve source with explicit metadata first, then historical installation identities."""
    metadata = unit.system_metadata
    source = metadata.get("source_app")
    if isinstance(source, str) and source:
        return source
    for candidate in (
        metadata.get("continuity_connector"),
        metadata.get("author_agent"),
    ):
        host = legacy_installation_host(candidate)
        if host:
            return host
    author_principal = metadata.get("author_principal")
    if isinstance(author_principal, str):
        _, separator, identity_id = author_principal.partition(":")
        return legacy_installation_host(identity_id if separator else author_principal)
    return ""


def with_memory_source(unit: MemoryUnit) -> MemoryUnit:
    """Return the public snapshot with its resolved source recorded explicitly."""
    source = memory_source(unit)
    if not source or unit.system_metadata.get("source_app") == source:
        return unit
    return replace(
        unit,
        system_metadata={**unit.system_metadata, "source_app": source},
    )
