"""Bounded volatile ciphertext staging and transfers of opaque references."""

from __future__ import annotations

import secrets
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from jiuwen_memory.common.errors import NotFoundError, ValidationError
from jiuwen_memory.common.security.basic_sec.privacy.base import (
    PRIVACY_TOKEN as TOKEN,
)
from jiuwen_memory.common.security.storage_sec.isolation import _scope, check_relocation
from jiuwen_memory.common.security.storage_sec.privacy.manifest import (
    _decode_manifest,
    _FragmentIndex,
    _json,
    _texts,
)
from jiuwen_memory.common.type_def import MemoryUnit, Scope
from jiuwen_memory.storage.privacy import FragmentReference


@dataclass(frozen=True)
class _StagedFragment:
    created: float
    reference: FragmentReference
    owner: str
    credential: bool = False


@dataclass
class _StageCapture:
    provider: object
    parent: _StageCapture | None = None
    tokens: set[tuple[str, str]] = field(default_factory=set)
    closed: bool = False


_STAGING: ContextVar[_StageCapture | None] = ContextVar("privacy_staging_scope", default=None)


class FragmentStagingMixin:
    """Track staged fragments and clean up nested scopes on the owning provider."""

    @contextmanager
    def _capture_stage(self, *, always: bool):
        parent = _STAGING.get()
        captured = _StageCapture(self, parent if parent and parent.provider is self else None)
        token = _STAGING.set(captured)
        failed = False
        try:
            yield
        except BaseException:
            failed = True
            raise
        finally:
            with self._lock:
                captured.closed = True
                if failed or always:
                    for key in captured.tokens:
                        self._pending.pop(key, None)
            _STAGING.reset(token)

    def _stage_fragment(
        self,
        scope: Scope,
        value: str,
        level: str,
        owner: str,
        *,
        credential: bool,
    ) -> str:
        token = "[JW-PRIVATE:" + secrets.token_hex(24) + "]"
        fragment = self._store.stage_fragment(scope, token, value.encode(), level)
        with self._lock:
            now = time.monotonic()
            self._pending = {
                key: value
                for key, value in self._pending.items()
                if now - value.created <= self._ttl
            }
            if len(self._pending) >= self._limit:
                raise ValidationError("privacy staging capacity exceeded")
            namespace = _scope(scope)
            captured = _STAGING.get()
            while captured is not None and captured.provider is self:
                if captured.closed:
                    raise ValidationError("privacy staging operation is closed")
                captured.tokens.add((namespace, token))
                captured = captured.parent
            self._pending[(namespace, token)] = _StagedFragment(
                now,
                fragment,
                owner,
                credential=credential,
            )
        return token

    def _fragment(
        self,
        unit: MemoryUnit,
        token: str,
        index: _FragmentIndex,
    ) -> FragmentReference:
        owners = {unit.id, unit.source_ref, unit.supersedes, *unit.provenance} - {""}
        staged = self._pending.get((_scope(unit.scope), token))
        if staged and time.monotonic() - staged.created <= self._ttl and staged.owner in owners:
            if staged.credential:
                index.restricted.add(token)
            return staged.reference
        if index.known is None:
            index.known = set()
            keys = [prefix + "/" + uid for uid in owners for prefix in ("memory", "message")]
            for row in self._store.search(unit.scope, keys):
                manifest = _decode_manifest(row)
                index.known.update(manifest["tokens"])
                index.restricted.update(self._restricted_tokens(unit.scope, manifest))
        if token in index.known:
            try:
                return self._store.reference(unit.scope, token)
            except NotFoundError:
                pass
        raise ValidationError("unbound or expired privacy placeholder")

    def relocate(self, unit: MemoryUnit, target: Scope) -> None:
        if target == unit.scope:
            return
        check_relocation(unit.scope, target)
        tokens = {match.group() for match in TOKEN.finditer(_json(_texts(unit)))}
        with self._lock:
            now = time.monotonic()
            pending = {
                key: value
                for key, value in self._pending.items()
                if now - value.created <= self._ttl
            }
            if len(pending) + len(tokens) > self._limit:
                raise ValidationError("privacy staging capacity exceeded")
            references = _FragmentIndex()
            fragments = [(token, self._fragment(unit, token, references)) for token in tokens]
            for token, fragment in fragments:
                pending[(_scope(target), token)] = _StagedFragment(
                    now,
                    fragment,
                    unit.id,
                    credential=token in references.restricted,
                )
                captured = _STAGING.get()
                while captured is not None and captured.provider is self:
                    if captured.closed:
                        raise ValidationError("privacy staging operation is closed")
                    captured.tokens.add((_scope(target), token))
                    captured = captured.parent
            self._pending = pending
