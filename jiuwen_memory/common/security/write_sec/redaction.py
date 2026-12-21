"""Protect text projections before indexing or committing to the truth store."""

from __future__ import annotations

import json

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security.basic_sec.privacy.base import (
    PRIVACY_TOKEN as TOKEN,
)
from jiuwen_memory.common.security.basic_sec.privacy.metadata import (
    LEVEL_KEY,
    _evidence,
    _record_evidence,
)
from jiuwen_memory.common.security.storage_sec.privacy.manifest import _FragmentIndex, _json, _texts
from jiuwen_memory.common.security.write_sec.detection.matching import _walk
from jiuwen_memory.common.type_def import MemoryUnit, Modality, Scope
from jiuwen_memory.common.type_def.memory import (
    KERNEL_SYSTEM_METADATA_KEYS,
    MESSAGE_ROLE_KEY,
    TRANSIENT_SYSTEM_METADATA_KEYS,
)


class PrivacyRedactionMixin:
    """Prepare masked projections and stage their protected fragments."""

    def _mask(
        self,
        text: str,
        scope: Scope | None,
        detected: set[str],
        owner: str = "",
        label: str = "",
        evidence: dict[str, set[str]] | None = None,
    ) -> str:
        result, cursor = [], 0
        if "[JW-PRIVATE:" in TOKEN.sub("", text):
            raise ValidationError("malformed privacy placeholder")
        matches, credentials = self._mask_spans(text, label, evidence)
        for start, end, level in matches:
            detected.add(level)
            if self._policy.decide_write(level).action == "allow":
                continue
            result.append(text[cursor:start])
            if scope is None:
                result.append("[PRIVATE]")
            else:
                token = self._stage_fragment(
                    scope,
                    text[start:end],
                    level,
                    owner,
                    credential=bool(credentials) if label else (start, end) in credentials,
                )
                result.append(token)
            cursor = end
        result.append(text[cursor:])
        return "".join(result)

    def prepare(self, unit: MemoryUnit) -> None:
        with self._matching_scope():
            video_only = bool(unit.segments) and all(
                segment.source == Modality.VIDEO for segment in unit.segments
            )
            video = video_only and self._document_video
            if not video and (
                unit.assets
                or any(
                    segment.source not in {Modality.TEXT, Modality.CODE}
                    for segment in unit.segments
                )
            ):
                raise ValidationError("privacy currently supports TEXT/CODE without assets")
            before_texts = _json(_texts(unit))
            detected: set[str] = set()
            evidence = _evidence(unit.system_metadata)
            previous = unit.system_metadata.get(LEVEL_KEY)
            if previous in self.levels:
                detected.add(previous)

            def protect(text: str, *, label: str = "") -> str:
                return self._mask(text, unit.scope, detected, unit.id, label, evidence)

            for segment in unit.segments:
                if video and segment.content.lstrip().startswith("{"):
                    # The raw video envelope is JSON. Preserve its structure and numeric times.
                    try:
                        data = json.loads(segment.content)
                    except json.JSONDecodeError:
                        segment.content = protect(segment.content)
                    else:
                        segment.content = _json(_walk(data, protect))
                else:
                    segment.content = protect(segment.content)
            unit.layers.l0, unit.layers.l1 = protect(unit.layers.l0), protect(unit.layers.l1)
            unit.tags = _walk(unit.tags, protect)
            unit.entities = _walk(unit.entities, protect)
            unit.user_metadata = _walk(unit.user_metadata, protect)
            unit.system_metadata = {
                key: value
                if key in KERNEL_SYSTEM_METADATA_KEYS | TRANSIENT_SYSTEM_METADATA_KEYS
                else _walk(value, protect, label=key)
                for key, value in unit.system_metadata.items()
            }
            if unit.tree_memory:
                for fact in unit.tree_memory.facts:
                    fact.text = protect(fact.text)
                    if fact.message_role:
                        fact.message_role = protect(fact.message_role, label=MESSAGE_ROLE_KEY)
            # Original level is retained even if Normalizer/LLM drops its placeholder.
            unit.system_metadata[LEVEL_KEY] = self._strongest(detected)
            _record_evidence(unit.system_metadata, evidence)
            if before_texts != _json(_texts(unit)):
                unit.vectors.clear()
            # Index-only builders must reject foreign references too, without
            # publishing a manifest or replacing a truth snapshot.
            with self._lock:
                references = _FragmentIndex()
                for token in {match.group() for match in TOKEN.finditer(_json(_texts(unit)))}:
                    self._fragment(unit, token, references)
