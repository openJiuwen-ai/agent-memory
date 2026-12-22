"""Level-limited Agent reads and access to explicitly selected credential fields."""

from __future__ import annotations

import time

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security.basic_sec.privacy.base import (
    PRIVACY_TOKEN as TOKEN,
)
from jiuwen_memory.common.type_def import MemoryUnit


class AgentViewMixin:
    """Resolve pinned credential fields and render agent-visible levels."""

    def credential_slots(self, unit: MemoryUnit) -> tuple[int, ...]:
        """Only authenticated, current S3 spans may be presented as references."""
        self.validate_existing(unit)
        with self._lock, self._store.transaction(unit.scope):
            manifest = self._manifest(unit)
            level = self.levels.get("S3")
            if level is None or not level.reveal:
                return ()
            candidates = set(manifest.get("credentials", manifest["tokens"]))
            slots = []
            for index, match in enumerate(TOKEN.finditer(unit.content)):
                token = match.group()
                if token in candidates and self._store.reference(unit.scope, token).level == "S3":
                    slots.append(index)
            return tuple(slots)

    def credential_fields(
        self,
        unit: MemoryUnit,
        slot: int,
        account_slot: int | None,
    ) -> tuple[str, str | None]:
        """Resolve only pinned fields. Never render the full record for an executor."""
        self.validate_existing(unit)
        matches = list(TOKEN.finditer(unit.content))
        with self._lock, self._store.transaction(unit.scope):
            manifest = self._manifest(unit)["tokens"]

            def resolve_field(index, level, category):
                if type(index) is not int or not 0 <= index < len(matches):
                    raise ValidationError("invalid credential field")
                match = matches[index]
                token = match.group()
                if (
                    token not in manifest
                    or self._store.reference(unit.scope, token).level != level
                    or not self.levels[level].reveal
                ):
                    raise ValidationError("credential field unavailable")
                value = self._store.get_fragment(unit.scope, token).decode("utf-8")
                # A unit can mix unrelated S3 data with credentials. Verify the selected
                # span itself using current rules, without opening adjacent fragments.
                start, end = match.span()
                text = unit.content[:start] + value + unit.content[end:]
                hits = self._classifier.detect(
                    text,
                    deadline=time.monotonic() + self._regex_timeout,
                    capacity=self._limit,
                    protected=[m.span() for m in TOKEN.finditer(text)],
                )
                if not any(
                    hit.start == start
                    and hit.end == start + len(value)
                    and hit.level == level
                    and any(c.startswith(category) for c in hit.categories)
                    for hit in hits
                ):
                    raise ValidationError("credential field type mismatch")
                return value

            account = None
            if account_slot is not None:
                account = resolve_field(account_slot, "S2", "pii.email")
            return resolve_field(slot, "S3", "credential."), account

    def render_agent(
        self,
        unit: MemoryUnit,
        levels: frozenset[str],
        *,
        protect_credentials: bool = False,
    ) -> str:
        self.validate_existing(unit)
        return self._render_levels(unit, levels, protect_credentials=protect_credentials)
