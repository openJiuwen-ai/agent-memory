"""One-use human disclosure and rendering of verified, permitted fragments."""

from __future__ import annotations

from jiuwen_memory.common.errors import NotFoundError, ValidationError
from jiuwen_memory.common.security.basic_sec.privacy.base import (
    PRIVACY_TOKEN as TOKEN,
)
from jiuwen_memory.common.security.basic_sec.privacy.base import HumanViewContent
from jiuwen_memory.common.security.basic_sec.privacy.metadata import REVISION_KEY
from jiuwen_memory.common.security.storage_sec.privacy.manifest import (
    _digest,
)
from jiuwen_memory.common.type_def import LifecycleState, MemoryUnit


class PrivacyRenderMixin:
    """Render authenticated human snapshots and level-limited projections."""

    def stage_disclosure(self, unit: MemoryUnit) -> str:
        with self._lock:
            if unit.lifecycle is not LifecycleState.ACTIVE:
                raise ValidationError("memory is not active; request a current snapshot")
            self.validate_existing(unit)
            return self._disclosures.stage(unit)

    def cancel_disclosure(self, operation: str) -> None:
        self._disclosures.discard(operation)

    def render_disclosure(self, operation: str, current: MemoryUnit) -> HumanViewContent:
        with self._lock:
            snapshot = self._disclosures.consume(operation)
            if current.lifecycle is not LifecycleState.ACTIVE:
                raise ValidationError("memory is not active; request a current snapshot")
            if current.id != snapshot.id or current.scope != snapshot.scope:
                raise ValidationError("memory changed; request a new human verification")
            revision = current.system_metadata.get(REVISION_KEY)
            if revision != snapshot.system_metadata.get(REVISION_KEY):
                raise ValidationError("memory changed; request a new human verification")
            if _digest(current) != _digest(snapshot):
                raise ValidationError("memory changed; request a new human verification")
            return HumanViewContent(snapshot.id, self.render(snapshot))

    def render(self, unit: MemoryUnit) -> str:
        return self._render_levels(unit, None)

    def _render_levels(
        self,
        unit: MemoryUnit,
        levels: frozenset[str] | None,
        *,
        protect_credentials: bool = False,
    ) -> str:
        # The human disclosure boundary (including its dedicated engine return
        # path) owns proof/PEP checks. Ordinary query paths never call this method.
        with self._lock, self._store.transaction(unit.scope):
            values = {}
            manifest = self._manifest(unit)
            excluded = self._restricted_tokens(unit.scope, manifest) if protect_credentials else ()
            for token in manifest["tokens"]:
                if token in excluded:
                    continue
                try:
                    fragment = self._store.reference(unit.scope, token)
                except NotFoundError as exc:
                    raise ValidationError("privacy fragment is no longer available") from exc
                if fragment.level not in self.levels:
                    raise ValidationError("privacy fragment is no longer available")
                permitted = levels is None or fragment.level in levels
                if permitted and self.levels[fragment.level].reveal and token in unit.content:
                    values[token] = self._store.get_fragment(unit.scope, token).decode("utf-8")
            return TOKEN.sub(lambda match: values.get(match.group(), match.group()), unit.content)
