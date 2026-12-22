"""Authenticated binding of protected projections, fragments and revisions."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security.basic_sec.privacy.base import (
    PRIVACY_TOKEN as TOKEN,
)
from jiuwen_memory.common.security.basic_sec.privacy.metadata import _RESERVED, REVISION_KEY
from jiuwen_memory.common.type_def import MemoryUnit, Scope
from jiuwen_memory.storage.privacy import PrivacySnapshot

if TYPE_CHECKING:
    from jiuwen_memory.storage.privacy import PrivacyStore


@dataclass
class _FragmentIndex:
    """One lazy lookup per snapshot. Restrictions never grant token ownership."""

    known: set[str] | None = None
    restricted: set[str] = field(default_factory=set)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _texts(unit: MemoryUnit) -> dict[str, Any]:
    texts: dict[str, Any] = {
        "segments": [segment.content for segment in unit.segments],
        "layers": asdict(unit.layers),
        "tags": unit.tags,
        "entities": unit.entities,
        "user_metadata": unit.user_metadata,
        "system_metadata": {
            key: value
            for key, value in unit.system_metadata.items()
            if key not in _RESERVED and isinstance(value, (str, int, float, bool, list, type(None)))
        },
        "facts": [fact.text for fact in unit.tree_memory.facts] if unit.tree_memory else [],
    }
    if unit.tree_memory and any(fact.message_role for fact in unit.tree_memory.facts):
        texts["fact_roles"] = [fact.message_role for fact in unit.tree_memory.facts]
    return texts


def _digest(unit: MemoryUnit) -> str:
    # Index builders add technical system metadata. It is protected separately,
    # but is not part of the human sentence or its version fingerprint.
    values = _texts(unit)
    values.pop("system_metadata")
    return hashlib.sha256(_json(values).encode()).hexdigest()


def _decode_manifest(snapshot: PrivacySnapshot) -> dict:
    manifest = json.loads(snapshot.value)
    if manifest["digest"] != snapshot.digest:
        raise ValidationError("privacy reference manifest mismatch")
    return manifest


def restricted_tokens(store: PrivacyStore, scope: Scope, manifest: dict) -> set[str]:
    if "credentials" in manifest:
        return set(manifest["credentials"])
    # Older stores did not distinguish an account paired with a credential.
    # Carry that uncertainty forward only on the inherited tokens, never on
    # new text or independently classified records.
    tokens = manifest["tokens"]
    if any(store.reference(scope, token).level == "S3" for token in tokens):
        return set(tokens)
    return set(manifest.get("unconfirmed_sources", ()))


def build_manifest(
    unit: MemoryUnit,
    tokens: list[str],
    references: _FragmentIndex,
    record_id: str,
    revision: str,
    digest: str,
) -> PrivacySnapshot:
    positions = {token: [] for token in tokens}
    for index, segment in enumerate(unit.segments):
        for match in TOKEN.finditer(segment.content):
            positions[match.group()].append(
                {
                    "index": index,
                    "start": match.start(),
                    "end": match.end(),
                }
            )
    # Bind restrictions to the protected token itself. A future read never
    # needs to find a deleted parent or enumerate unrelated credentials.
    restricted = sorted(references.restricted.intersection(tokens))
    return PrivacySnapshot(
        record_id,
        revision,
        digest,
        _json(
            {
                "tokens": tokens,
                "digest": digest,
                "segments": positions,
                "credentials": restricted,
            }
        ).encode(),
    )


def load_manifest(store: PrivacyStore, unit: MemoryUnit) -> dict:
    rows = store.search(
        unit.scope,
        ["memory/" + unit.id],
        revision=unit.system_metadata.get(REVISION_KEY, ""),
    )
    if not rows or rows[0].digest != _digest(unit):
        raise ValidationError("privacy snapshot is no longer available")
    return _decode_manifest(rows[0])
