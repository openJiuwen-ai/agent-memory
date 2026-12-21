"""Coordinate private manifests, truth writes and recovery on failed commits."""

from __future__ import annotations

import copy
import json
import secrets
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from datetime import UTC, datetime

from jiuwen_memory.common.errors import NotFoundError, ValidationError
from jiuwen_memory.common.security.basic_sec.privacy.base import (
    PRIVACY_TOKEN as TOKEN,
)
from jiuwen_memory.common.security.basic_sec.privacy.metadata import (
    CATEGORIES_KEY,
    LEVEL_KEY,
    MESSAGE_REVISION_KEY,
    REVISION_KEY,
    RULES_KEY,
)
from jiuwen_memory.common.security.storage_sec.isolation import _scope, matches_scope
from jiuwen_memory.common.security.storage_sec.privacy.manifest import (
    _decode_manifest,
    _digest,
    _FragmentIndex,
    _json,
    _texts,
    build_manifest,
)
from jiuwen_memory.common.type_def import AuditEvent, MemoryUnit, Scope


class PrivacyPersistenceMixin:
    """Coordinate private records with unit writes and recovery."""

    def validate_existing(self, unit: MemoryUnit, *, channel: str = "memory") -> None:
        key = REVISION_KEY if channel == "memory" else MESSAGE_REVISION_KEY
        revision = unit.system_metadata.get(key)
        if (
            not isinstance(revision, str)
            or len(revision) != 32
            or any(ch not in "0123456789abcdef" for ch in revision)
        ):
            raise ValidationError("privacy requires migration of existing unprotected memory")
        with self.staging_scope():
            protected = copy.deepcopy(unit)
            self.prepare(protected)
            if _texts(protected) != _texts(unit):
                raise ValidationError("privacy policy changed; existing memory requires migration")

    def persist(self, unit: MemoryUnit, *, channel: str = "memory") -> None:
        if channel not in {"memory", "message"}:
            raise ValidationError("invalid privacy persistence channel")
        self.prepare(unit)
        digest = _digest(unit)
        record_id = channel + "/" + unit.id
        tokens = sorted({match.group() for match in TOKEN.finditer(_json(_texts(unit)))})
        if "[JW-PRIVATE:" in TOKEN.sub("", _json(_texts(unit))):
            raise ValidationError("malformed privacy placeholder")
        revision = secrets.token_hex(16)
        with self._lock, self._store.transaction(unit.scope):
            try:
                existing = self._store.get(unit.scope, record_id)
            except NotFoundError:
                existing = None
            if existing and existing.digest == digest:
                authenticated = _decode_manifest(existing)
                if authenticated["tokens"] == tokens:
                    key = REVISION_KEY if channel == "memory" else MESSAGE_REVISION_KEY
                    unit.system_metadata[key] = existing.revision
                    levels = {self._store.reference(unit.scope, token).level for token in tokens}
                    unit.system_metadata[LEVEL_KEY] = self._strongest(
                        levels | {unit.system_metadata[LEVEL_KEY]}
                    )
                    return
            references = _FragmentIndex()
            fragments = {token: self._fragment(unit, token, references) for token in tokens}
            manifest = build_manifest(unit, tokens, references, record_id, revision, digest)
            if existing is None:
                self._store.insert(unit.scope, manifest, fragments)
            else:
                self._store.update(unit.scope, manifest, fragments)
            key = REVISION_KEY if channel == "memory" else MESSAGE_REVISION_KEY
            unit.system_metadata[key] = revision
            unit.system_metadata[LEVEL_KEY] = self._strongest(
                {unit.system_metadata[LEVEL_KEY]}
                | {fragment.level for fragment in fragments.values()}
            )
            if self._audit is not None:
                self._audit.record(
                    AuditEvent(
                        actor=Scope(org=unit.scope.org, agent="privacy-processor"),
                        target=unit.scope,
                        target_id=unit.id,
                        action="privacy_protection",
                        layer="security",
                        decision="allow",
                        occurred_at=datetime.now(UTC),
                        detail={
                            "privacy_level": str(unit.system_metadata[LEVEL_KEY]),
                            "fragment_count": str(len(tokens)),
                            "channel": channel,
                            "rule_ids": _json(unit.system_metadata.get(RULES_KEY, [])),
                            "categories": _json(unit.system_metadata.get(CATEGORIES_KEY, [])),
                        },
                    )
                )

    def refresh_revision(self, unit: MemoryUnit) -> None:
        with self._lock:
            try:
                snapshot = self._store.get(unit.scope, "memory/" + unit.id)
            except NotFoundError:
                return
            if snapshot.digest == _digest(unit):
                unit.system_metadata[REVISION_KEY] = snapshot.revision
                if LEVEL_KEY not in unit.system_metadata:
                    # File-backed artifacts retain their manifest outside the Markdown.
                    levels = {
                        self._store.reference(unit.scope, token).level
                        for token in self._manifest(unit)["tokens"]
                    }
                    unit.system_metadata[LEVEL_KEY] = self._strongest(levels)

    def write(
        self,
        unit: MemoryUnit,
        commit: Callable[[MemoryUnit], None],
        read: Callable[[], MemoryUnit | None],
        *,
        channel: str = "memory",
    ) -> None:
        with self._writing(unit, read, channel=channel):
            commit(unit)

    def write_batch(
        self,
        units: list[MemoryUnit],
        commit: Callable[[], None],
        read: Callable[[MemoryUnit], MemoryUnit | None],
    ) -> None:
        with ExitStack() as pending:
            for unit in units:
                pending.enter_context(self._writing(unit, lambda unit=unit: read(unit)))
            commit()

    @contextmanager
    def _writing(
        self,
        unit: MemoryUnit,
        read: Callable[[], MemoryUnit | None],
        *,
        channel: str = "memory",
    ) -> Iterator[None]:
        """Keep encrypted recovery bindings until the truth write's outcome is known.

        The lock serializes this provider's truth mutations and private collection.
        Recovery rows are durable: an unavailable read-back must not destroy either
        candidate. Human disclosure still loads current truth and checks its revision.
        """
        record_id = channel + "/" + unit.id
        with self._lock:
            self._store.checkpoint(unit.scope, record_id)
            try:
                self.persist(unit, channel=channel)
                yield
            except BaseException:
                try:
                    current = read()
                    if current is None:
                        self.discard(unit.scope, [unit.id], channel=channel)
                    elif current.scope == unit.scope and current.id == unit.id:
                        self._reconcile(current, channel=channel)
                except BaseException:
                    # Preserve both encrypted candidates if truth cannot be read
                    # or reconciliation fails. Keep the original write exception.
                    pass
                raise
            else:
                self._store.confirm(unit.scope, record_id)

    def _reconcile(self, unit: MemoryUnit, *, channel: str) -> None:
        key = REVISION_KEY if channel == "memory" else MESSAGE_REVISION_KEY
        self._store.reconcile(
            unit.scope, channel + "/" + unit.id, unit.system_metadata.get(key, ""), _digest(unit)
        )

    def discard(
        self,
        scope: Scope,
        unit_ids: list[str],
        *,
        channel: str = "memory",
        commit: Callable[[], None] | None = None,
    ) -> None:
        unit_ids = [channel + "/" + uid for uid in unit_ids]
        with self._lock:
            if commit is not None:
                commit()
            self._discard_records(scope, unit_ids)

    def _discard_records(self, scope: Scope, unit_ids: list[str]) -> None:
        for token in self._store.delete(scope, unit_ids):
            self._pending.pop((_scope(scope), token), None)

    def discard_scope(self, scope: Scope) -> None:
        selected = {key: value for key, value in asdict(scope).items() if value}
        with self._lock:
            namespaces = {_scope(actual) for actual in self._store.scopes()}
            namespaces.update(key[0] for key in self._pending)
            for namespace in namespaces:
                actual = json.loads(namespace)
                if matches_scope(actual, selected):
                    actual_scope = Scope(**actual)
                    self._store.delete(actual_scope, None)
                    self._pending = {
                        key: value for key, value in self._pending.items() if key[0] != namespace
                    }
