"""Shared server-owned privacy metadata and bounded classification evidence."""

from __future__ import annotations

LEVEL_KEY = "privacy_level"
REVISION_KEY = "privacy_revision"
MESSAGE_REVISION_KEY = "privacy_message_revision"
RULES_KEY = "privacy_rule_ids"
CATEGORIES_KEY = "privacy_categories"
_RESERVED = {LEVEL_KEY, REVISION_KEY, MESSAGE_REVISION_KEY, RULES_KEY, CATEGORIES_KEY}


def _evidence(metadata: dict) -> dict[str, set[str]]:
    return {
        key: {value for value in metadata.get(key, []) if isinstance(value, str)}
        if isinstance(metadata.get(key, []), list)
        else set()
        for key in (RULES_KEY, CATEGORIES_KEY)
    }


def _record_evidence(metadata: dict, evidence: dict[str, set[str]]) -> None:
    for key, values in evidence.items():
        metadata[key] = sorted(values)[:64]
