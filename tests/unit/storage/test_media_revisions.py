"""Immutable chunk preparation and atomic source/body publication contracts."""

import hashlib
import json
from copy import deepcopy

import pytest

from jiuwen_memory.common.errors import ConflictError, ValidationError
from jiuwen_memory.common.type_def import LifecycleState, MemoryUnit, Modality, Scope, Segment
from jiuwen_memory.common.type_def.image_evidence import ImageInput, asset_identity
from jiuwen_memory.common.type_def.memory_codec import dumps, loads
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.kv_impl.media_revision_kv import MediaRevisionKV
from jiuwen_memory.storage.media_revisions import MediaRevisionStore, source_key

pytestmark = pytest.mark.unit
SCOPE = Scope(org="o", user="u", agent="a", session="s")


def original(data=b"image bytes", source="file:///image.png"):
    return ImageInput(data, "image/png", hashlib.sha256(data).hexdigest(), source)


def candidate(content="OCR table content"):
    return MemoryUnit(
        scope=SCOPE,
        segments=[Segment(content=content, source=Modality.IMAGE)],
        user_metadata={"owner-note": "preserve"},
    )


@pytest.fixture
def stores():
    raw = InMemoryKVStore()
    media = MediaRevisionStore(raw, allow_volatile=True, chunk_bytes=4)
    return raw, MediaRevisionKV(raw), media


def publish(media, unit, image, expected=None):
    return media.publish(
        unit, image, expected, text_vector=[1.0], image_vector=[1.0],
        vector_space="test/v1", text_vector_space="test/text-v1",
    )


def test_chunked_original_and_atomic_body_replacement_keep_identity(stores):
    raw, view, media = stores
    first = publish(media, candidate(), original())
    key = f'/memory/{first.id}'
    assert first.id == asset_identity(SCOPE, first.source_ref)
    assert media.read_blob(SCOPE, first.assets[0]) == original().original
    expected, saved = media.snapshot(SCOPE, first.source_ref)
    next_unit = candidate("changed body")
    next_unit.user_metadata = {"overwrite": "must not replace existing note"}
    second = publish(media, next_unit, original(b"changed"), expected)
    assert second.id == first.id
    assert second.system_metadata["media_revision"] != first.system_metadata["media_revision"]
    assert second.user_metadata == first.user_metadata
    assert loads(view.get(SCOPE, key)).content == "changed body"
    assert (
        json.loads(raw.get(SCOPE, source_key(first.source_ref)))["active_revision"]
        == second.system_metadata["media_revision"]
    )
    assert media.read_blob(SCOPE, first.assets[0]) == original().original


def test_failed_new_original_does_not_replace_body_or_original(stores, monkeypatch):
    raw, view, media = stores
    first = publish(media, candidate(), original())
    expected, _ = media.snapshot(SCOPE, first.source_ref)
    put = raw.compare_and_swap

    def fail(scope, key, old, value):
        if key.endswith("/chunks/1"):
            raise OSError("capacity exhausted")
        return put(scope, key, old, value)

    monkeypatch.setattr(raw, "compare_and_swap", fail)
    with pytest.raises(OSError):
        publish(media, candidate("new"), original(b"different"), expected)
    assert loads(view.get(SCOPE, f'/memory/{first.id}')).content == first.content
    assert media.snapshot(SCOPE, first.source_ref)[0] == expected
    assert media.read_blob(SCOPE, first.assets[0]) == original().original


def test_manual_edit_and_concurrent_image_update_conflict(stores):
    raw, view, media = stores
    first = publish(media, candidate(), original())
    expected, _ = media.snapshot(SCOPE, first.source_ref)
    edited = deepcopy(first)
    edited.segments[0].content = "human edited"
    view.update(SCOPE, f'/memory/{first.id}', dumps(edited))
    with pytest.raises(ConflictError):
        publish(media, candidate("must not win"), original(b"changed"), expected)
    assert loads(view.get(SCOPE, f'/memory/{first.id}')).content == "human edited"
    next_expected, _ = media.snapshot(SCOPE, first.source_ref)
    publish(media, candidate("winner"), original(b"winner"), next_expected)
    with pytest.raises(ConflictError):
        publish(media, candidate("loser"), original(b"loser"), next_expected)


@pytest.mark.parametrize("hard", [False, True])
def test_deleted_or_forgotten_image_never_revives(stores, hard):
    raw, view, media = stores
    first = publish(media, candidate(), original())
    if hard:
        view.delete(SCOPE, f'/memory/{first.id}')
    else:
        first.lifecycle = LifecycleState.FORGOTTEN
        view.update(SCOPE, f'/memory/{first.id}', dumps(first))
    with pytest.raises(ConflictError):
        media.snapshot(SCOPE, first.source_ref)


def test_same_digest_is_idempotent_and_preserves_human_content(stores):
    raw, view, media = stores
    first = publish(media, candidate(), original())
    expected, _ = media.snapshot(SCOPE, first.source_ref)
    again = publish(media, candidate("must not replace"), original(), expected)
    assert again.system_metadata["media_revision"] == first.system_metadata["media_revision"]
    assert again.content == first.content
    assert media.snapshot(SCOPE, first.source_ref)[0] == expected


def test_persistence_and_single_value_budget_are_explicit(stores):
    raw, view, media = stores
    with pytest.raises(ValidationError, match="persistent"):
        MediaRevisionStore(raw)
    media.max_value_bytes = 3
    with pytest.raises(ValidationError, match="single value"):
        publish(media, candidate(), original())


def test_complete_scope_changes_identity():
    first = asset_identity(SCOPE, "file:///image.png")
    for dimension in ("org", "space", "user", "agent", "session"):
        other = deepcopy(SCOPE)
        setattr(other, dimension, "other")
        assert asset_identity(other, "file:///image.png") != first


def test_stale_lifecycle_update_never_revives_forgotten_source(stores):
    raw, view, media = stores
    first = publish(media, candidate(), original())
    stale = deepcopy(first)
    stale.lifecycle = LifecycleState.ARCHIVED
    first.lifecycle = LifecycleState.FORGOTTEN
    view.update(SCOPE, f'/memory/{first.id}', dumps(first))
    with pytest.raises(ConflictError, match="inactive"):
        view.update(SCOPE, f'/memory/{stale.id}', dumps(stale))
    with pytest.raises(ConflictError):
        media.snapshot(SCOPE, stale.source_ref)


def test_revision_view_list_keeps_kv_default_arguments(stores):
    raw, view, media = stores
    first = publish(media, candidate(), original())
    assert [loads(value).id for _, value in view.list(SCOPE, limit=10).entries] == [first.id]


def test_revision_survives_sqlite_reopen_without_asset_files(tmp_path):
    from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore

    path = str(tmp_path / "media.db")
    raw = SQLiteKVStore(path)
    media = MediaRevisionStore(raw, chunk_bytes=4)
    first = publish(media, candidate(), original())
    raw.close()
    reopened = SQLiteKVStore(path)
    try:
        view = MediaRevisionKV(reopened)
        restored = loads(view.get(SCOPE, f'/memory/{first.id}'))
        assert restored.content == first.content
        assert (
            MediaRevisionStore(reopened, chunk_bytes=4).read_blob(SCOPE, restored.assets[0])
            == original().original
        )
        assert {entry.suffix for entry in tmp_path.iterdir()} <= {".db", ".db-wal", ".db-shm"}
    finally:
        reopened.close()


def test_corrupt_chunk_is_rejected_without_changing_active_record(stores):
    raw, view, media = stores
    first = publish(media, candidate(), original())
    expected, _ = media.snapshot(SCOPE, first.source_ref)
    raw.update(SCOPE, f'{first.assets[0]}/chunks/0', b"evil")
    with pytest.raises(ValidationError, match="verification"):
        media.read_blob(SCOPE, first.assets[0])
    assert media.snapshot(SCOPE, first.source_ref)[0] == expected


@pytest.mark.parametrize("state", ["expired", "future", "archived", "historical", "event"])
def test_image_recall_reuses_native_time_and_lifecycle_guards(stores, state):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from jiuwen_memory.common.type_def import ParsedQuery
    from jiuwen_memory.construction.image_projection import ImageProjection
    from jiuwen_memory.retrieval.types import RetrievalQuery

    _, _, media = stores
    now = datetime.now(UTC)
    unit = candidate()
    unit.temporal.t_valid = now - timedelta(days=1)
    if state == "expired":
        unit.temporal.t_invalid = now - timedelta(hours=1)
    elif state == "future":
        unit.temporal.t_valid = now + timedelta(days=1)
    elif state == "archived":
        unit.lifecycle = LifecycleState.ARCHIVED
    elif state == "event":
        unit.temporal.t_event = now - timedelta(days=10)
    publish(media, unit, original())
    embedder = SimpleNamespace(
        embed_query=lambda _text: [1.0], dimension=lambda: 1, space=lambda: "test/text-v1",
    )
    encoder = SimpleNamespace(space=lambda: "test/v1")
    projection = ImageProjection(media, embedder, encoder)
    query = RetrievalQuery(text="OCR")
    if state == "historical":
        query.as_of = now - timedelta(days=2)
    parsed = ParsedQuery(raw="OCR", as_of=query.as_of)
    if state == "event":
        parsed.time_from = now - timedelta(days=2)
        parsed.time_to = now
    assert not projection.recall(SCOPE, query, parsed=parsed)
    if state == "archived":
        query.include_archived = True
        parsed.include_archived = True
        assert len(projection.recall(SCOPE, query, parsed=parsed)) == 1


def test_image_kv_keeps_atomic_text_forget_and_compare_exchange(stores):
    raw, view, media = stores
    first = MemoryUnit(id="text-one", scope=SCOPE, segments=[Segment("first")])
    second = MemoryUnit(id="text-two", scope=SCOPE, segments=[Segment("second")])
    view.insert(SCOPE, "/memory/text-one", dumps(first))
    view.insert(SCOPE, "/memory/text-two", dumps(second))
    assert view.supports_atomic_batch
    old_first, old_second = dumps(first), dumps(second)
    first.lifecycle = second.lifecycle = LifecycleState.FORGOTTEN
    assert view.compare_and_swap_many(
        [
            (SCOPE, "/memory/text-one", old_first, dumps(first)),
            (SCOPE, "/memory/text-two", old_second, dumps(second)),
        ]
    )
    assert loads(view.get(SCOPE, "/memory/text-two")).lifecycle == LifecycleState.FORGOTTEN
    assert not view.compare_exchange(SCOPE, "/memory/text-one", old_first, old_first)
    assert view.compare_exchange(SCOPE, "/memory/text-one", dumps(first), None)
    assert not view.exists(SCOPE, "/memory/text-one")


def test_image_alias_cannot_be_overwritten_by_generic_atomic_batch(stores):
    raw, view, media = stores
    first = publish(media, candidate(), original())
    expected = view.get(SCOPE, f'/memory/{first.id}')
    with pytest.raises(ValidationError, match="revision publication"):
        view.compare_and_swap_many([(SCOPE, f'/memory/{first.id}', expected, b"changed")])
    assert loads(view.get(SCOPE, f'/memory/{first.id}')).content == first.content


def test_old_image_items_require_explicit_migration(stores):
    raw, view, media = stores
    legacy = candidate()
    legacy.id = "legacy-unit"
    legacy.system_metadata.update(image_item_id="item_1", image_evidence_ref="old#/items/0")
    raw.insert(SCOPE, "/memory/legacy-unit", dumps(legacy))
    with pytest.raises(ValidationError, match="migration"):
        view.get(SCOPE, "/memory/legacy-unit")
    with pytest.raises(ValidationError, match="migration"):
        view.list(SCOPE)


def test_small_original_is_raw_bytes_with_a_separate_manifest(stores):
    raw, view, _ = stores
    media = MediaRevisionStore(raw, allow_volatile=True)
    first = publish(media, candidate(), original())
    key = first.assets[0]
    assert raw.get(SCOPE, key) == original().original
    manifest = json.loads(raw.get(SCOPE, media.manifest_key(key)))
    assert manifest["original_key"] == key
    assert manifest["mime_type"] == "image/png"
    assert manifest["size_bytes"] == len(original().original)
    assert media.read_blob(SCOPE, key) == original().original


def test_delete_uses_injected_kv_and_scope(stores, monkeypatch):
    raw, _view, media = stores
    unit = publish(media, candidate(), original())
    calls = []
    cas = raw.compare_and_swap

    def record(scope, key, expected, value):
        calls.append((scope, key))
        return cas(scope, key, expected, value)

    monkeypatch.setattr(raw, "compare_and_swap", record)
    foreign = deepcopy(unit)
    foreign.scope = Scope(org="other", user="other")
    media.delete(foreign)
    assert calls == []
    assert media.snapshot(SCOPE, unit.source_ref)[1].id == unit.id
    media.delete(unit)
    media.delete(unit)
    assert all(actual_scope == SCOPE for actual_scope, _key in calls)
    assert [key for _scope, key in calls].count(source_key(unit.source_ref)) == 1
    assert raw.scan(SCOPE, f"/media/assets/{unit.id}/") == []
    assert "unit" not in json.loads(raw.get(SCOPE, source_key(unit.source_ref)))


def test_delete_cas_conflict_preserves_source(stores, monkeypatch):
    raw, _view, media = stores
    unit = publish(media, candidate(), original())
    expected = media.snapshot(SCOPE, unit.source_ref)[0]
    monkeypatch.setattr(raw, "compare_and_swap", lambda *args: False)
    with pytest.raises(ConflictError, match="concurrent"):
        media.delete(unit)
    assert media.snapshot(SCOPE, unit.source_ref)[0] == expected
