"""Assemble the registered regex provider and share its state across lifecycle operations."""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security.basic_sec.privacy.base import PrivacyProducer, PrivacyProtection
from jiuwen_memory.common.security.evolution_sec import inheritance
from jiuwen_memory.common.security.read_sec.agent_view import AgentViewMixin
from jiuwen_memory.common.security.read_sec.render import PrivacyRenderMixin
from jiuwen_memory.common.security.read_sec.snapshots import DisclosureSnapshots
from jiuwen_memory.common.security.storage_sec.privacy.manifest import (
    load_manifest,
    restricted_tokens,
)
from jiuwen_memory.common.security.storage_sec.privacy.persistence import PrivacyPersistenceMixin
from jiuwen_memory.common.security.storage_sec.privacy.staging import (
    FragmentStagingMixin,
    _StagedFragment,
)
from jiuwen_memory.common.security.write_sec.detection.matching import PrivacyMatchingMixin
from jiuwen_memory.common.security.write_sec.detection.policy import (
    DictPrivacyManager,
    SensitiveTaxonomy,
)
from jiuwen_memory.common.security.write_sec.detection.static_privacy_classifier import (
    StaticPrivacyClassifier,
)
from jiuwen_memory.common.security.write_sec.ingress import PrivacyIngressMixin
from jiuwen_memory.common.security.write_sec.redaction import PrivacyRedactionMixin
from jiuwen_memory.common.type_def import MemoryUnit, Scope
from jiuwen_memory.storage.privacy import (
    PrivacyStore,
    PrivacyStoreProducer,
    encrypted_sqlite_privacy_store,
)

if TYPE_CHECKING:
    from jiuwen_memory.common.security.storage_sec.cryptography import CryptographyProvider


class RegexPrivacy(
    PrivacyMatchingMixin,
    PrivacyIngressMixin,
    PrivacyRedactionMixin,
    PrivacyRenderMixin,
    AgentViewMixin,
    FragmentStagingMixin,
    PrivacyPersistenceMixin,
    PrivacyProtection,
):
    """One policy, lock, staging area and snapshot collection per configured instance."""

    def __init__(
        self,
        crypto: CryptographyProvider | None = None,
        path: str = "",
        *,
        store: PrivacyStore | None = None,
        levels=None,
        rules=None,
        use_builtin_rules: bool | None = None,
        category_levels: dict[str, str] | None = None,
        rule_overrides: dict[str, dict] | None = None,
        staging_ttl: int = 300,
        staging_limit: int = 10000,
        regex_timeout: float = 2.0,
        document_video: bool = False,
    ) -> None:
        self._document_video = document_video
        try:
            import regex as bounded_regex
        except ImportError as exc:
            raise ValidationError(
                "privacy regex requires pip install JiuwenMemory[security]"
            ) from exc
        try:
            taxonomy = SensitiveTaxonomy(levels)
            self.levels = taxonomy.levels
            self._classifier = StaticPrivacyClassifier(
                taxonomy,
                bounded_regex,
                rules=rules,
                use_builtin_rules=use_builtin_rules,
                category_levels=category_levels,
                rule_overrides=rule_overrides,
            )
            self._policy = DictPrivacyManager(taxonomy, self._classifier)
            self.rules = self._classifier.rules
            if staging_ttl <= 0 or staging_limit <= 0:
                raise ValueError
            if not isinstance(regex_timeout, (int, float)) or isinstance(regex_timeout, bool):
                raise ValueError
            if not 0 < regex_timeout <= 30:
                raise ValueError
        except (TypeError, KeyError, ValueError, bounded_regex.error) as exc:
            raise ValidationError("invalid privacy levels or regex rules") from exc
        self._regex_timeout = float(regex_timeout)
        self._owns_store = store is None
        self._store = store if store is not None else encrypted_sqlite_privacy_store(crypto, path)
        if not self._store.security.enabled():
            raise ValidationError("privacy requires an encrypted PrivacyStore")
        self._audit = None
        try:
            self._store.health()
        except BaseException:
            if self._owns_store:
                self._store.close()
            raise
        self._ttl, self._limit = staging_ttl, staging_limit
        self._pending: dict[tuple[str, str], _StagedFragment] = {}
        self._disclosures = DisclosureSnapshots()
        self._lock = threading.RLock()

    def security_dependencies(self) -> tuple:
        if self._owns_store:
            # Legacy direct construction owns its private Store, but borrows the
            # same cryptography dependency as before. Do not close it twice.
            return self._store.security_dependencies()
        return (self._store,)

    def bind_audit(self, audit) -> None:
        self._audit = audit

    @contextmanager
    def staging_scope(self, *, retain_on_success: bool = False):
        with self._capture_stage(always=not retain_on_success):
            yield

    def close(self) -> None:
        with self._lock:
            self._disclosures.clear()
            self._pending.clear()
            if self._owns_store:
                self._store.close()

    def health(self) -> None:
        self._store.health()

    def preview_echo(self, value: Any, *, label: str = "") -> Any:
        with self._matching_scope():
            return super().preview_echo(value, label=label)

    def _strongest(self, names: set[str]) -> str:
        return self._policy.taxonomy.max_level(names)

    def inherit_classification(self, unit, sources) -> None:
        inheritance.inherit_classification(self._policy, self.levels, unit, sources)

    def _restricted_tokens(self, scope: Scope, manifest: dict) -> set[str]:
        return restricted_tokens(self._store, scope, manifest)

    def _manifest(self, unit: MemoryUnit) -> dict:
        return load_manifest(self._store, unit)


@PrivacyProducer.register("regex")
def _build(config):
    from jiuwen_memory.config.document_flag import should_write_document

    if config.get("llm_enabled", False):
        raise ValidationError("privacy LLM classification is not implemented")
    return RegexPrivacy(
        store=PrivacyStoreProducer.for_privacy(config),
        levels=config.get("levels"),
        rules=config.get("rules"),
        use_builtin_rules=config.get("use_builtin_rules"),
        category_levels=config.get("category_levels"),
        rule_overrides=config.get("rule_overrides"),
        staging_ttl=int(config.get("staging_ttl", 300)),
        staging_limit=int(config.get("staging_limit", 10000)),
        regex_timeout=config.get("regex_timeout", 2.0),
        document_video=should_write_document(config.get("write_document")),
    )
