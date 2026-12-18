# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bridge a private application conversation bank to the public MemoryAPI."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from threading import RLock

from idxmem import IndexConfig, RefreshResult, SearchConfig, SearchResult, TokenUsage, Turn
from idxmem.memory import READER

from jiuwen_memory.api import (
    ConflictError,
    Context,
    LifecycleState,
    MemoryAPI,
    MemoryUnit,
    NotFoundError,
    PermissionDeniedError,
    RequestSecurityContext,
    RetrievalResult,
    Scope,
    ValidationError,
)

from .bank import Bank

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class HybridEvidence:
    """Native results, lossless IdxMem evidence/provenance and budgeted reader input."""

    native: RetrievalResult
    index: SearchResult
    context: str
    tokens: int
    source_units: dict[str, tuple[str, ...]]
    native_ids: tuple[str, ...]


@dataclass(frozen=True)
class HybridAnswer:
    text: str
    retrieval: HybridEvidence
    usage: TokenUsage | None


def _is_integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _sources_changed(sources, visible):
    for refs in sources.values():
        for uid, digest in refs.items():
            if _digest(visible[uid]) != digest:
                return True
    return False


def _original(turn, units):
    for unit in units:
        if unit.content == turn.text and unit.system_metadata.get("origin") == "original":
            return unit.id
    return ""


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class _StaleSource(PermissionDeniedError):
    """A native source changed after the index was published."""


def _fingerprint(turn: Turn, infer: bool) -> str:
    return _digest(json.dumps([asdict(turn), infer], sort_keys=True))


class IdxMemRuntime:
    """Trusted assembly plugin. The API supplies its existing authorized KV port."""

    def __init__(self, *, embedder, writer, counter, reader=None, index=None, search=None):
        self.options = dict(
            embedder=embedder,
            writer=writer,
            counter=counter,
            reader=reader or writer,
            index=index or IndexConfig(),
        )
        self.config = search or SearchConfig()
        self._api = None
        self._kv = None
        self._clients = {}
        self._lock = RLock()

    @property
    def factory(self):
        # A plain function survives the config loader's deep copy without copying runtime locks.
        return lambda api, kv: self.bind(api, kv)

    def bind(self, api, kv):
        if not getattr(kv, "supports_atomic_batch", False):
            raise ValidationError("IdxMem requires an atomic KV backend")
        with self._lock:
            if self._api is not None and self._api is not api:
                raise ValidationError("Use a separate IdxMemRuntime for each API")
            self._api, self._kv = api, kv
        return self

    def client(self, scope: Scope) -> IdxMemClient:
        if not scope.org or not scope.user:
            raise ValidationError("Use an exact owner scope per bank")
        if self._api is None:
            raise ValidationError("Bind IdxMemRuntime before accessing a client")
        key = tuple(asdict(scope).values())
        with self._lock:
            if key not in self._clients:
                bank = Bank(self._kv, scope, **self.options)
                self._clients[key] = IdxMemClient(self._api, scope, bank, self.config)
            return self._clients[key]

    @staticmethod
    def _eligible(scope, security):
        if not scope or not scope.org or not scope.user:
            return False
        return security.auth.actor == scope and not security.auth.delegation_id

    def record(self, scope, units, content, security, metadata, occurred_at, operation_id, infer):
        # Dedup/extraction can commit no new unit. Only an explicitly identified,
        # owner-supplied turn can then enter the opt-in log; never invent a native ID.
        if not units and not (operation_id and metadata.get("idxmem_turn_id")):
            return
        if units:
            scope = units[0].scope
        if not self._eligible(scope, security) or any(u.scope != scope for u in units):
            return
        uid = metadata.get("idxmem_turn_id") or operation_id or units[0].id
        session = scope.session or metadata.get("idxmem_session") or "default"
        speaker = metadata.get("idxmem_speaker") or scope.user
        turn = Turn(
            str(uid),
            str(session),
            str(speaker),
            content,
            occurred_at.isoformat() if occurred_at else None,
        )
        self.client(scope).record(turn, units, infer)

    def candidates(self, scope, security, question):
        if not self._eligible(scope, security):
            return []
        try:
            return self.client(scope).candidates(question, security, self.config)
        except _StaleSource:
            return []
        except (
            ConflictError, NotFoundError, ValidationError, RuntimeError, ValueError, OSError,
        ) as exc:
            # Only the optional channel degrades. Never log query text or provider payloads.
            _LOG.warning("IdxMem candidates unavailable (%s)", type(exc).__name__)
            return []


class IdxMemClient:
    """Optional enriched view over a single owner's normal Jiuwen add and search."""

    def __init__(
        self, api: MemoryAPI, scope: Scope, memory: Bank, config: SearchConfig | None = None,
    ) -> None:
        if memory.scope != scope:
            raise PermissionDeniedError("IdxMem scope mismatch")
        self._api = api
        self._config = config or SearchConfig()
        self._scope = replace(scope)
        self._memory = memory
        self._lock = RLock()

    def _check_owner(self, security: RequestSecurityContext) -> None:
        if security.auth.actor != self._scope or security.auth.delegation_id:
            raise PermissionDeniedError("IdxMem requires the bank owner's own credentials")

    def _validate(self, security: RequestSecurityContext):
        self._check_owner(security)
        self._memory.sync()
        entries = self._memory.entries
        sources = {uid: row["refs"] for uid, row in entries.items()}
        pending = {uid for refs in sources.values() for uid in refs}
        visible = {}
        offset = 0
        while True:
            page = self._api.list(self._scope, security=security, offset=offset, limit=1000)
            for unit in page.items:
                if (
                    unit.id in pending
                    and unit.scope == self._scope
                    and unit.lifecycle == LifecycleState.ACTIVE
                ):
                    visible[unit.id] = unit.content
                    pending.remove(unit.id)
            offset += len(page.items)
            if not pending or not page.items or offset >= page.count:
                break
        if pending or _sources_changed(sources, visible):
            raise _StaleSource("IdxMem sources changed; rebuild from authorized turns")
        turns = []
        for row in entries.values():
            raw = dict(row["turn"])
            if row["reference"]:
                text = visible.get(row["reference"])
                if text is None:
                    raise _StaleSource("IdxMem original is unavailable")
                raw["text"] = text
            turns.append(Turn(**raw))
        return sources, turns

    def record(self, turn: Turn, units: list[MemoryUnit], infer: bool) -> None:
        digest = _fingerprint(turn, infer)
        refs = {u.id: _digest(u.content) for u in units}
        with self._lock:
            self._memory.sync()
            previous = self._memory.entries.get(turn.id)
            if previous:
                if previous["digest"] != digest or previous["refs"] != refs:
                    raise ValidationError("Conflicting IdxMem turn replay")
                return
            ref = _original(turn, units)
            self._memory.append(turn, digest, refs, ref)

    def add(
        self,
        turn: Turn,
        *,
        security: RequestSecurityContext,
        infer: bool = True,
    ) -> list[MemoryUnit]:
        self._check_owner(security)
        if not isinstance(turn, Turn) or not isinstance(infer, bool):
            raise ValidationError("Expected an IdxMem Turn and a boolean infer flag")
        if self._scope.session and self._scope.session != turn.session_id:
            raise ValidationError("Turn session does not match the owner scope")
        when = datetime.fromisoformat(turn.timestamp) if turn.timestamp else None
        normalized = replace(turn, timestamp=when.isoformat() if when else None)
        with self._lock:
            self._memory.sync()
            previous = self._memory.entries.get(turn.id)
            if previous:
                if previous["digest"] != _fingerprint(normalized, infer):
                    raise ValidationError("Conflicting IdxMem turn replay")
                units = []
                for uid in previous["refs"]:
                    units.append(self._api.get(uid, self._scope, security=security))
                if {u.id: _digest(u.content) for u in units} != previous["refs"]:
                    raise PermissionDeniedError("IdxMem replay source changed")
                return units
        return self._api.add(
            turn.text,
            self._scope,
            security=security,
            system_metadata={"infer": infer},
            user_metadata={
                "idxmem_session": turn.session_id,
                "idxmem_turn_id": turn.id,
                "idxmem_speaker": turn.speaker,
            },
            occurred_at=when,
            operation_id="idxmem-" + _digest(turn.id),
        )

    def refresh(self, *, security: RequestSecurityContext) -> list[RefreshResult]:
        with self._lock:
            _, turns = self._validate(security)
            return self._memory.refresh(turns)

    def candidates(self, question, security, config):
        with self._lock:
            sources, turns = self._validate(security)
            if self._memory.pending():
                self._memory.refresh(turns)
            result = self._memory.search(question, config, turns)
            return list(dict.fromkeys(uid for tid in result.source_ids for uid in sources[tid]))

    def search(
        self,
        question: str,
        *,
        security: RequestSecurityContext,
        config: SearchConfig | None = None,
        top_k: int = 10,
        native_budget: int = 0,
    ) -> HybridEvidence:
        """Use the original IdxMem packer and fill unused budget from native retrieval."""
        config = config or self._config
        if not _is_integer(native_budget) or not 0 <= native_budget <= config.budget:
            raise ValidationError("native_budget must be within the total evidence budget")
        selection = replace(config, budget=config.budget - native_budget)
        with self._lock:
            sources, turns = self._validate(security)
            result = self._memory.search(question, selection, turns)
            ids = list(dict.fromkeys(uid for tid in result.source_ids for uid in sources[tid]))
            mapping = {tid: tuple(sources[tid]) for tid in result.source_ids}
        # Native retrieval and packing use only this request's snapshot.
        native = self._api.search(
            question,
            Context(self._scope, extensions={"idxmem_candidates": ids}),
            security=security,
            top_k=top_k,
            with_trajectory=True,
            hierarchy_kind=None,
            hierarchy_role=None,
        )
        text = result.context
        seen = set(ids)
        native_ids = []
        for item in native.items:
            if item.unit_id in seen or not item.content:
                continue
            candidate = f"{text}\n[{item.unit_id}] {item.content}".strip()
            if self._memory.counter.count(candidate) <= config.budget:
                text = candidate
                seen.add(item.unit_id)
                native_ids.append(item.unit_id)
        return HybridEvidence(
            native,
            result,
            text,
            self._memory.counter.count(text),
            mapping,
            tuple(native_ids),
        )

    def ask(
        self,
        question: str,
        *,
        security: RequestSecurityContext,
        config: SearchConfig | None = None,
        top_k: int = 10,
        max_tokens: int = 512,
        native_budget: int = 0,
    ) -> HybridAnswer:
        """One reader call on the fused context, using the standalone reader prompt."""
        if not _is_integer(max_tokens) or max_tokens <= 0:
            raise ValidationError("max_tokens must be a positive integer")
        result = self.search(
            question,
            security=security,
            config=config,
            top_k=top_k,
            native_budget=native_budget,
        )
        response = self._memory.reader.complete(
            [
                {"role": "system", "content": READER},
                {
                    "role": "user",
                    "content": f"Conversation evidence:\n{result.context}\n\nQuestion: {question}",
                },
            ],
            max_tokens=max_tokens,
        )
        return HybridAnswer(response.text, result, response.usage)
