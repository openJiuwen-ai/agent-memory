"""Audio item commits are anchored in the reserved ledger and committed domain truth."""

from copy import deepcopy

import pytest

from jiuwen_memory.common.errors import ConflictError, ValidationError
from jiuwen_memory.common.type_def import LifecycleState, MemoryUnit, Modality, Scope, Segment
from jiuwen_memory.common.type_def.audio_evidence import ledger_key
from jiuwen_memory.construction.index_builder import UnitCommitState
from jiuwen_memory.construction.index_builder_impl.audio_index_builder import AudioIndexBuilder
from jiuwen_memory.storage.audio_evidence import AudioEvidenceStore
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from tests.unit.common.test_audio_evidence_codec import semantics, transcript
from tests.unit.storage.test_audio_evidence import prepared

pytestmark = pytest.mark.unit
SCOPE = Scope(org="audio-builder")


class Domain:
    """Minimal write-bound truth reader shared by the builder and its delegate."""

    def __init__(self):
        self.units: dict[str, MemoryUnit] = {}
        self.fails_after_commit = False

    def get(self, scope, unit_ids):
        return [deepcopy(self.units[uid]) for uid in unit_ids if uid in self.units]

    def list(self, scope, *, offset, limit):
        return self.units.values()

    @staticmethod
    def scopes():
        return [SCOPE]

    def add(self, unit):
        self.units[unit.id] = deepcopy(unit)
        if self.fails_after_commit:
            raise RuntimeError("index write failed")


class Delegate:
    def __init__(self, domain):
        self.domain, self.built, self.updated = domain, [], []

    def read_domain_store(self):
        return self.domain

    @staticmethod
    def supported_write_modes():
        from jiuwen_memory.storage.types import IndexWriteMode

        return frozenset(IndexWriteMode)

    def build(self, units, *, mode):
        self.built.extend(unit.id for unit in units)
        for unit in units:
            self.domain.add(unit)

    def update(self, units, *, mode):
        self.updated.extend(unit.id for unit in units)


def reserved():
    """One published semantic item whose unit identity is reserved but not committed."""
    store = AudioEvidenceStore(InMemoryKVStore(), media_limits={"allow_volatile": True})
    ledger = prepared(store, SCOPE)
    aid, token = ledger["analysis_id"], ledger["analysis_publication"]["operation_token"]
    receipt = store.publish(
        SCOPE,
        "payload",
        aid,
        token,
        "transcript",
        {**transcript(), "analysis_id": aid},
        limit=16777216,
    )
    store.publish(
        SCOPE,
        "payload",
        aid,
        token,
        "semantic",
        {**semantics(), "analysis_id": aid, **receipt},
        limit=2097152,
    )
    item = store.get(SCOPE, ledger_key("payload"))["items"][0]
    unit = MemoryUnit(
        id=item["unit_id"],
        scope=SCOPE,
        segments=[Segment(content="提议遭反对", source=Modality.AUDIO, assets=["original"])],
        source_ref="file:///memo.wav",
        system_metadata=dict(
            pipeline="audio",
            payload_id="payload",
            audio_asset_id="asset",
            audio_analysis_id=aid,
            audio_item_id="i",
        ),
    )
    return store, unit


def item_state(store, unit_id):
    return next(
        i for i in store.get(SCOPE, ledger_key("payload"))["items"] if i["unit_id"] == unit_id
    )


def test_commit_builds_once_then_marks_the_ledger_item_ready():
    store, unit = reserved()
    domain = Domain()
    delegate = Delegate(domain)
    builder = AudioIndexBuilder(delegate, store)

    builder.build([unit])
    builder.build([unit])

    assert delegate.built == [unit.id], "a ready item is never rebuilt over the stored unit"
    assert item_state(store, unit.id) == dict(
        audio_item_id="i", unit_id=unit.id, commit_state="committed", index_state="ready"
    )
    assert builder.audio_projection() is None and builder.supports_audio_items()


def test_index_failure_after_domain_commit_keeps_the_item_for_repair():
    store, unit = reserved()
    domain = Domain()
    domain.fails_after_commit = True
    builder = AudioIndexBuilder(Delegate(domain), store)

    with pytest.raises(RuntimeError):
        builder.build([unit])

    assert domain.units[unit.id].content == "提议遭反对"
    assert item_state(store, unit.id)["commit_state"] == "committed"
    assert item_state(store, unit.id)["index_state"] == "repair_required"


def test_unreserved_or_foreign_item_is_rejected_before_any_write():
    store, unit = reserved()
    domain = Domain()
    delegate = Delegate(domain)
    builder = AudioIndexBuilder(delegate, store)

    def rejected(**metadata):
        candidate = deepcopy(unit)
        candidate.system_metadata.update(metadata)
        with pytest.raises(ValidationError):
            builder.build([candidate])

    rejected(audio_item_id="other")
    rejected(audio_asset_id="other")
    rejected(audio_analysis_id="other")
    rejected(payload_id="")
    candidate = deepcopy(unit)
    candidate.source_ref = "file:///other.wav"
    with pytest.raises(ValidationError):
        builder.build([candidate])
    assert domain.units == {} and delegate.built == []


def test_grouped_build_reports_committed_or_unknown_states():
    store, unit = reserved()
    domain = Domain()
    domain.fails_after_commit = True
    statuses = AudioIndexBuilder(Delegate(domain), store).build_grouped([unit])

    assert [(s.state, s.unit_id) for s in statuses] == [(UnitCommitState.COMMITTED, unit.id)]
    assert item_state(store, unit.id)["index_state"] == "repair_required"


def test_stored_identity_mismatch_or_closed_memory_is_a_conflict():
    store, unit = reserved()
    domain = Domain()
    delegate = Delegate(domain)
    builder = AudioIndexBuilder(delegate, store)
    builder.build([unit])

    stored = domain.units[unit.id]
    stored.system_metadata["audio_item_id"] = "changed"
    with pytest.raises(ConflictError):
        builder.build([unit])

    stored.system_metadata["audio_item_id"] = "i"
    stored.lifecycle = LifecycleState.ARCHIVED
    with pytest.raises(ConflictError):
        builder.build([unit])
    assert delegate.built == [unit.id]


def test_update_follows_the_delegate_for_lifecycle_changes():
    store, unit = reserved()
    domain = Domain()
    delegate = Delegate(domain)
    AudioIndexBuilder(delegate, store).build([unit])

    archived = deepcopy(unit)
    archived.lifecycle = LifecycleState.ARCHIVED
    builder = AudioIndexBuilder(delegate, store)
    builder.update([archived])
    assert delegate.updated == [unit.id]


@pytest.mark.parametrize("field", ["audio_analysis_id", "audio_item_id", "source_ref", "lifecycle"])
def test_grouped_preflight_conflict_does_not_claim_existing_id_committed(field):
    store, unit = reserved()
    domain = Domain()
    other = deepcopy(unit)
    if field == "source_ref":
        other.source_ref = "file:///other.wav"
    elif field == "lifecycle":
        other.lifecycle = LifecycleState.ARCHIVED
    else:
        other.system_metadata[field] = "other"
    domain.units[unit.id] = other
    delegate = Delegate(domain)
    statuses = AudioIndexBuilder(delegate, store).build_grouped([unit])
    assert statuses[0].state == UnitCommitState.FAILED
    assert isinstance(statuses[0].error, ConflictError)
    assert delegate.built == []


def test_grouped_commit_unreadable_truth_is_unknown(monkeypatch):
    store, unit = reserved()
    domain = Domain()
    delegate = Delegate(domain)

    def uncertain(_units, *, mode):
        monkeypatch.setattr(domain, "get", lambda *args: (_ for _ in ()).throw(OSError()))
        raise RuntimeError("write outcome unavailable")

    monkeypatch.setattr(delegate, "build", uncertain)
    statuses = AudioIndexBuilder(delegate, store).build_grouped([unit])
    assert statuses[0].state == UnitCommitState.UNKNOWN
    assert isinstance(statuses[0].error, RuntimeError)
