"""Bounded classification, field-sensitive spans and non-persistent previews."""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security.basic_sec.privacy.base import (
    PRIVACY_TOKEN as TOKEN,
)
from jiuwen_memory.common.security.basic_sec.privacy.metadata import CATEGORIES_KEY, RULES_KEY
from jiuwen_memory.common.security.write_sec.detection.static_privacy_classifier import (
    outside_tokens,
)

_MATCH_BUDGET: ContextVar[tuple[object, float] | None] = ContextVar(
    "privacy_match_budget", default=None
)


def _walk(value: Any, transform: Callable[..., str], *, label: str = "") -> Any:
    if isinstance(value, str):
        return transform(value, label=label)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        protected = transform(str(value), label=label)
        return protected if protected != str(value) else value
    if isinstance(value, list):
        return [_walk(item, transform, label=label) for item in value]
    if isinstance(value, dict):
        # Metadata names can themselves contain PII. Preserve technical names
        # only when they are safe under the same classifier.
        return {
            transform(str(key)): _walk(item, transform, label=str(key))
            for key, item in value.items()
        }
    return value


class PrivacyMatchingMixin:
    """Share the regex time budget across nested operations on this provider."""

    @contextmanager
    def _matching_scope(self):
        current = _MATCH_BUDGET.get()
        if current is not None and current[0] is self:
            yield
            return
        token = _MATCH_BUDGET.set((self, time.monotonic() + self._regex_timeout))
        try:
            with self._capture_stage(always=False):
                yield
        finally:
            _MATCH_BUDGET.reset(token)

    def _matches(
        self,
        text: str,
        *,
        evidence: dict[str, set[str]] | None = None,
        credential_spans: set[tuple[int, int]] | None = None,
    ) -> list[tuple[int, int, str]]:
        budget = _MATCH_BUDGET.get()
        deadline = (
            budget[1] if budget and budget[0] is self else time.monotonic() + self._regex_timeout
        )
        hits = self._classifier.detect(
            text,
            deadline=deadline,
            capacity=self._limit,
            protected=[match.span() for match in TOKEN.finditer(text)],
        )
        mark = self._policy.classify(hits)
        if evidence is not None:
            evidence[RULES_KEY].update(mark.matched_rules)
            evidence[CATEGORIES_KEY].update(mark.categories)
        merged = self._classifier.merge(hits)
        if credential_spans is not None:
            credential_spans.update(
                (hit.start, hit.end)
                for hit in merged
                if any(c.startswith("credential.") for c in hit.categories)
            )
            # Keep account emails paired with credentials in the same protected text
            # out of ordinary S2 projections, including copies in summaries.
            if credential_spans:
                credential_spans.update(
                    (hit.start, hit.end) for hit in merged if "pii.email" in hit.categories
                )
        return [(hit.start, hit.end, hit.level) for hit in merged]

    def _mask_spans(
        self,
        text: str,
        label: str,
        evidence: dict[str, set[str]] | None,
    ) -> tuple[list[tuple[int, int, str]], set[tuple[int, int]]]:
        offset = len(label) + 1 if label else 0
        labeled = label + "=" + text if label else text
        credentials = set()
        spans = self._matches(labeled, evidence=evidence, credential_spans=credentials)
        matches = [
            (max(0, start - offset), end - offset, level)
            for start, end, level in spans
            if end > offset
        ]
        plain_matches = set(self._matches(text, evidence=evidence)) if label else set()
        if label and any(match not in plain_matches for match in matches):
            # A credential field protects its entire value, including whitespace;
            # a normal note containing a phone number still masks only that span.
            strongest = self._strongest({item[2] for item in matches})
            protected = [match.span() for match in TOKEN.finditer(text)]
            intervals = outside_tokens(0, len(text), protected, [span[0] for span in protected])
            matches = [(start, end, strongest) for start, end in intervals]
        return matches, credentials

    def preview(self, text: str, *, label: str = "") -> str:
        with self._matching_scope():
            if "[JW-PRIVATE:" in text:
                raise ValidationError("privacy placeholders are reserved for server use")
            return self._mask(text, None, set(), label=label)
