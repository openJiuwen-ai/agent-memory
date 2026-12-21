"""Classify trusted input and preserve sensitive spans across input chunks."""

from __future__ import annotations

import copy
import secrets

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security.basic_sec.privacy.base import (
    PRIVACY_TOKEN as TOKEN,
)
from jiuwen_memory.common.security.basic_sec.privacy.metadata import (
    LEVEL_KEY,
    _evidence,
    _record_evidence,
)
from jiuwen_memory.common.security.write_sec.detection.matching import _walk
from jiuwen_memory.common.type_def import Modality, RawPayload
from jiuwen_memory.common.type_def.memory import (
    KERNEL_SYSTEM_METADATA_KEYS,
    TRANSIENT_SYSTEM_METADATA_KEYS,
)


class PrivacyIngressMixin:
    """Validate incoming payloads and keep sensitive spans intact when splitting."""

    def ingress(self, payload: RawPayload) -> RawPayload:
        with self._matching_scope():
            if (
                payload.modality not in {Modality.TEXT, Modality.CODE}
                or payload.assets
                or payload.uri
            ):
                raise ValidationError("privacy currently supports inline TEXT/CODE without assets")
            result = copy.copy(payload)
            result.id = payload.id or secrets.token_hex(16)
            detected: set[str] = set()
            evidence = _evidence({})

            def inspect(text: str, *, label: str = "") -> str:
                if "[JW-PRIVATE:" in text:
                    raise ValidationError("privacy placeholders are reserved for server use")
                # Classification is retained, but trusted processing receives the
                # original text. Ciphertext staging starts at the persistence boundary.
                labeled = label + "=" + text if label else text
                detected.update(level for _, _, level in self._matches(labeled, evidence=evidence))
                return text

            result.data = inspect(payload.data.decode("utf-8")).encode("utf-8")
            result.user_metadata = _walk(result.user_metadata, inspect)
            result.system_metadata = {
                key: value
                if key in KERNEL_SYSTEM_METADATA_KEYS | TRANSIENT_SYSTEM_METADATA_KEYS
                else _walk(value, inspect, label=key)
                for key, value in result.system_metadata.items()
            }
            result.system_metadata[LEVEL_KEY] = self._strongest(detected)
            _record_evidence(result.system_metadata, evidence)
            return result

    def split_input(self, text: str, limit: int) -> list[str]:
        if limit <= 0 or len(text) <= limit:
            return [text]
        with self._matching_scope():
            spans = [
                (start, end)
                for start, end, level in self._matches(text)
                if self.levels[level].write == "redact"
            ]
        spans.extend(match.span() for match in TOKEN.finditer(text))
        spans.sort()
        pieces, offset = [], 0
        while offset < len(text):
            end = min(offset + limit, len(text))
            for start, stop in spans:
                if start < end < stop:
                    end = start
                    break
            if end <= offset:
                raise ValidationError("sensitive span exceeds configured text limit")
            pieces.append(text[offset:end])
            offset = end
        return pieces
