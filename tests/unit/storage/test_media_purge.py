"""Explicit HARD deletion must erase raw media values, not just hide aliases."""
import io
import json
from pathlib import PurePosixPath

import pytest

from jiuwen_memory.common.errors import ConflictError
from jiuwen_memory.common.type_def import MemoryUnit, Scope, Segment
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.kv_impl.media_revision_kv import MediaRevisionKV
from jiuwen_memory.storage.media_purge import guard_key
from jiuwen_memory.storage.media_revisions import MediaRevisionStore, source_key
from tests.unit.construction.test_audio_index_builder import reserved
from tests.unit.storage.test_media_revisions import SCOPE, candidate, original, publish

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("through_alias", [True, False])
def test_image_purge_erases_all_versions_cache_and_source_body(through_alias):
    raw = InMemoryKVStore()
    media = MediaRevisionStore(raw, allow_volatile=True, chunk_bytes=4)
    first = publish(media, candidate("secret first body"), original())
    expected, _unit = media.snapshot(SCOPE, first.source_ref)
    second = publish(media, candidate("secret second body"), original(b"new image"), expected)
    media.stage_blob(SCOPE, f"/media/assets/{first.id}/revisions/orphan/preview",
                     b"unpublished preview", "image/jpeg")
    media.cache_analysis(SCOPE, original(), "cached OCR secret")
    source = MemoryUnit(id="source", scope=SCOPE, segments=[Segment("source secret")],
                        system_metadata={"media_asset_id": first.id})
    raw.insert(SCOPE, "/messages/source", dumps(source))
    other = Scope(org="other")
    raw.insert(other, first.assets[0], b"other scope untouched")
    if through_alias:
        MediaRevisionKV(raw).delete(SCOPE, f"/memory/{first.id}")
    else:
        media.delete(second)
    assert raw.scan(SCOPE, f"/media/assets/{first.id}/") == []
    assert raw.scan(SCOPE, "/messages/") == []
    assert raw.get(other, first.assets[0]) == b"other scope untouched"
    tombstone = json.loads(raw.get(SCOPE, source_key(first.source_ref)))
    assert set(tombstone) == {"asset_id", "deleted", "generation"}
    assert tombstone["deleted"] is True
    assert raw.get(SCOPE, guard_key(first.id)) == b"purged"
    with pytest.raises(ConflictError, match="deleted"):
        publish(media, candidate(), original())
    with pytest.raises(ConflictError, match="purged"):
        media.stage_blob(SCOPE, second.assets[0], b"late write", "image/png")


def test_image_purge_failure_reports_error_and_retry_completes(monkeypatch):
    raw = InMemoryKVStore()
    media = MediaRevisionStore(raw, allow_volatile=True)
    unit = publish(media, candidate(), original())
    delete = raw.delete

    def fail(scope, key):
        if key == unit.assets[0]:
            raise OSError("storage unavailable")
        return delete(scope, key)

    monkeypatch.setattr(raw, "delete", fail)
    with pytest.raises(OSError):
        media.delete(unit)
    assert raw.get(SCOPE, guard_key(unit.id)) == b"purging"
    monkeypatch.setattr(raw, "delete", delete)
    media.delete(unit)
    assert raw.scan(SCOPE, f"/media/assets/{unit.id}/") == []
    assert raw.get(SCOPE, guard_key(unit.id)) == b"purged"


def test_late_blob_write_during_purge_cannot_leave_plaintext(monkeypatch):
    raw = InMemoryKVStore()
    media = MediaRevisionStore(raw, allow_volatile=True)
    unit = publish(media, candidate(), original())
    cas = raw.compare_and_swap
    late = f"/media/assets/{unit.id}/revisions/late/original"

    def overlap(scope, key, expected, value):
        if key == late:
            with pytest.raises(ConflictError, match="in-flight"):
                media.delete(unit)
        return cas(scope, key, expected, value)

    monkeypatch.setattr(raw, "compare_and_swap", overlap)
    with pytest.raises(ConflictError, match="purged"):
        media.put_immutable(SCOPE, late, b"late secret")
    media.delete(unit)
    assert raw.scan(SCOPE, f"/media/assets/{unit.id}/") == []


def test_audio_purge_erases_published_and_unpublished_evidence():
    store, unit = reserved()
    scope = unit.scope
    asset = unit.system_metadata["audio_asset_id"]
    raw = store.kv
    root = f"/media/assets/{asset}"
    revisions = PurePosixPath(root) / "revisions"
    store.fs.insert(scope, str(revisions / "orphan" / "original"), io.BytesIO(b"audio secret"))
    assert raw.scan(scope, root)
    assert raw.scan(scope, "/media/audio-analyses/")
    assert raw.scan(scope, "/ingest/audio-items/")
    store.purge(scope, asset)
    store.purge(scope, asset)
    assert raw.scan(scope, root) == []
    assert raw.scan(scope, "/media/audio-analyses/") == []
    assert raw.scan(scope, "/ingest/audio-items/") == []
    assert raw.scan(scope, "/media/by-source/audio/") == []
    assert raw.get(scope, guard_key(asset)) == b"purged"
    with pytest.raises(ConflictError, match="purged"):
        store.fs.insert(scope, str(revisions / "late" / "original"), io.BytesIO(b"late"))


def test_purge_does_not_remove_source_mapping_reassigned_to_another_asset(monkeypatch):
    from jiuwen_memory.storage.media_purge import purge_asset

    kv = InMemoryKVStore()
    key = "/media/by-source/audio/source-digest"
    old = json.dumps({"asset_id": "old"}).encode()
    newer = json.dumps({"asset_id": "new"}).encode()
    kv.insert(SCOPE, key, old)
    cas = kv.compare_and_swap

    def update_mapping(scope, actual, expected, value):
        if actual == key and value is None:
            kv.update(scope, key, newer)
        return cas(scope, actual, expected, value)

    monkeypatch.setattr(kv, "compare_and_swap", update_mapping)
    purge_asset(kv, SCOPE, "old")
    assert kv.get(SCOPE, key) == newer


def test_image_purge_survives_sqlite_restart(tmp_path):
    from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore

    path = str(tmp_path / "purge.db")
    kv = SQLiteKVStore(path)
    media = MediaRevisionStore(kv, chunk_bytes=4)
    unit = publish(media, candidate(), original())
    media.delete(unit)
    kv.close()
    reopened = SQLiteKVStore(path)
    try:
        assert reopened.scan(SCOPE, f"/media/assets/{unit.id}/") == []
        assert reopened.get(SCOPE, guard_key(unit.id)) == b"purged"
        assert not MediaRevisionKV(reopened).exists(SCOPE, f"/memory/{unit.id}")
    finally:
        reopened.close()


def test_unreconciled_writer_never_reports_successful_purge():
    from jiuwen_memory.storage.media_purge import purge_asset

    kv = InMemoryKVStore()
    kv.insert(SCOPE, guard_key("asset"), json.dumps({"state": "open", "writers": 1}).encode())
    kv.insert(SCOPE, "/media/assets/asset/revisions/r/original", b"pending original")
    with pytest.raises(ConflictError, match="reconciliation"):
        purge_asset(kv, SCOPE, "asset")
    assert kv.get(SCOPE, "/media/assets/asset/revisions/r/original") == b"pending original"
    assert json.loads(kv.get(SCOPE, guard_key("asset")))["state"] == "closed"
