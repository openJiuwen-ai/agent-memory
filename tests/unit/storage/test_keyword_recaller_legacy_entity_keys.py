# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Recall must still find entities indexed under the pre-NFKC key."""

from __future__ import annotations

from types import SimpleNamespace

import jiuwen_memory.storage.domain_store_impl.keyword_recaller as keyword_recaller
from jiuwen_memory.common.type_def import ScoredUnit
from jiuwen_memory.common.type_def.entity import EntityRecord, EntityStoreFilters, hash_entity_text
from jiuwen_memory.common.type_def.normalizer import EntityNormalizer
from jiuwen_memory.common.type_def.scope import Scope
from jiuwen_memory.storage.domain_store_impl.keyword_recaller import KeywordRecaller


class _EntityStore:
    def __init__(self, legacy_hash: str, record: EntityRecord) -> None:
        self.legacy_hash = legacy_hash
        self.record = record
        self.queries: list[tuple[str, ...]] = []

    def find_by_entity_text_hash(self, _space_id, hashes, **_kwargs):
        self.queries.append(tuple(hashes))
        if self.legacy_hash in hashes:
            return [self.record]
        return []


def test_entity_expansion_falls_back_to_legacy_hash(monkeypatch) -> None:
    raw = "ＡＢＣ"
    legacy_hash = hash_entity_text(EntityNormalizer.normalize_legacy(raw))
    new_hash = hash_entity_text(EntityNormalizer.normalize(raw))
    assert legacy_hash != new_hash

    record = EntityRecord(
        id="e1",
        space_id="space",
        entity_text="abc",
        entity_type="PROPER",
        linked_memory_ids=("u2",),
        filters=EntityStoreFilters(),
        entity_text_hash=legacy_hash,
    )
    store = _EntityStore(legacy_hash, record)
    recaller = object.__new__(KeywordRecaller)
    # White-box fixture state; CodeCheck forbids direct protected-member access.
    monkeypatch.setattr(recaller, "_layer", "l2", raising=False)
    monkeypatch.setattr(recaller, "_entity_store", store, raising=False)
    monkeypatch.setattr(recaller, "_kv", object(), raising=False)

    monkeypatch.setattr(
        recaller, "_load_entity_candidates", lambda *_args: {"u2": SimpleNamespace(id="u2")}
    )
    monkeypatch.setattr(keyword_recaller, "is_retrieval_candidate", lambda *_args, **_kwargs: True)
    query = SimpleNamespace(
        as_of=None,
        time_from=None,
        time_to=None,
        scalar_filters=None,
        include_archived=False,
        extensions={},
    )
    result = getattr(recaller, "_expand_by_entities")(
        Scope(user="alice"),
        query,
        [SimpleNamespace(metadata={"entities": [raw]})],
        [ScoredUnit(unit_id="u1", score=1.0)],
    )

    assert store.queries[0] == (new_hash,)
    assert legacy_hash in store.queries[1]
    assert [unit.unit_id for unit in result] == ["u2"]


class _NewHitLegacyFailureStore:
    """New-key query succeeds; the legacy follow-up fails."""

    def __init__(self, new_hash: str, record: EntityRecord) -> None:
        self.new_hash = new_hash
        self.record = record

    def find_by_entity_text_hash(self, _space_id, hashes, **_kwargs):
        if self.new_hash in hashes:
            return [self.record]
        raise RuntimeError("legacy lookup timed out")


def test_legacy_lookup_failure_keeps_the_new_key_hits(monkeypatch) -> None:
    raw = "ＡＢＣ"
    new_hash = hash_entity_text(EntityNormalizer.normalize(raw))
    record = EntityRecord(
        id="e-new",
        space_id="space",
        entity_text="abc",
        entity_type="PROPER",
        linked_memory_ids=("u2",),
        filters=EntityStoreFilters(),
        entity_text_hash=new_hash,
    )
    store = _NewHitLegacyFailureStore(new_hash, record)
    recaller = object.__new__(KeywordRecaller)
    monkeypatch.setattr(recaller, "_layer", "l2", raising=False)
    monkeypatch.setattr(recaller, "_entity_store", store, raising=False)
    monkeypatch.setattr(recaller, "_kv", object(), raising=False)

    monkeypatch.setattr(
        recaller, "_load_entity_candidates", lambda *_args: {"u2": SimpleNamespace(id="u2")}
    )
    monkeypatch.setattr(keyword_recaller, "is_retrieval_candidate", lambda *_args, **_kwargs: True)
    query = SimpleNamespace(
        as_of=None,
        time_from=None,
        time_to=None,
        scalar_filters=None,
        include_archived=False,
        extensions={},
    )
    result = getattr(recaller, "_expand_by_entities")(
        Scope(user="alice"),
        query,
        [SimpleNamespace(metadata={"entities": [raw]})],
        [ScoredUnit(unit_id="u1", score=1.0)],
    )

    assert [unit.unit_id for unit in result] == ["u2"]
