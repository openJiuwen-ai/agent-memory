"""Audio publication faults, scope isolation and CAS ownership."""

import io
from dataclasses import asdict

import pytest

from jiuwen_memory.common.errors import ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.common.type_def.audio_evidence import (
    analysis_key,
    asset_identity,
    asset_key,
    attachment_key,
    ledger_key,
)
from jiuwen_memory.storage.audio_evidence import AudioEvidenceStore, AudioKVBlobs
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from tests.unit.common.test_audio_evidence_codec import semantics, transcript

pytestmark = pytest.mark.unit


def prepared(store, scope):
    import uuid
    token = uuid.uuid4().hex
    store.create(
        scope,
        asset_key("asset"),
        dict(
            record_type="audio_asset",
            schema_version=1,
            scope=asdict(scope),
            asset_id="asset",
            original_ref=None,
            source_ref="file:///memo.wav",
            sha256="a" * 64,
            byte_size=2,
            duration_ms=10000,
            sample_rate_hz=16000,
            channels=1,
            mime_type="audio/wav",
            container="wav",
            codec="pcm",
            created_at="now",
            state="available",
        ),
    )
    store.create(
        scope,
        ledger_key("payload"),
        dict(
            record_type="audio_ingest_ledger",
            schema_version=1,
            scope=asdict(scope),
            asset_id="asset",
            source_ref="file:///memo.wav",
            payload_id="payload",
            preparation=dict(
                phase="asset_published",
                operation_token=token,
                sha256="a" * 64,
                fs_key=f"/media/assets/asset/revisions/{token}/original",
                byte_size=2,
            ),
            analysis_id=None,
            analysis_publication={},
            items=[],
            history=[],
        ),
    )
    return store.reserve_analysis(scope, "payload")


def test_transcript_orphan_file_is_recovered_without_asr(monkeypatch):
    store = AudioEvidenceStore(InMemoryKVStore(), media_limits={"allow_volatile": True})
    scope = Scope(org="a")
    ledger = prepared(store, scope)
    attachment = transcript()
    attachment["analysis_id"] = ledger["analysis_id"]
    token = ledger["analysis_publication"]["operation_token"]
    original = store.mutate_key
    monkeypatch.setattr(
        store,
        "mutate_key",
        lambda *args: (
            (_ for _ in ()).throw(RuntimeError("crash"))
            if "/media/audio-analyses/" in args[1]
            else original(*args)
        ),
    )
    with pytest.raises(RuntimeError):
        store.publish(
            scope, "payload", ledger["analysis_id"], token, "transcript", attachment, limit=16777216
        )
    monkeypatch.setattr(store, "mutate_key", original)
    assert store.cached(scope, "payload", "transcript", limit=16777216) == attachment
    record = store.get(scope, analysis_key("asset", ledger["analysis_id"]))
    assert record["analysis_state"] == "transcript_ready"
    assert record["semantic_ref"] is None
    changed = {**attachment, "raw_asr": [{"text": "changed"}]}
    with pytest.raises(ConflictError):
        store.publish(
            scope, "payload", ledger["analysis_id"], token, "transcript", changed, limit=16777216
        )


def test_scope_and_publication_token_are_enforced():
    store = AudioEvidenceStore(InMemoryKVStore(), media_limits={"allow_volatile": True})
    a, b = Scope(org="a"), Scope(org="b")
    la, lb = prepared(store, a), prepared(store, b)
    assert la["asset_id"] == lb["asset_id"] and la["analysis_id"] != lb["analysis_id"]
    value = transcript()
    value["analysis_id"] = la["analysis_id"]
    with pytest.raises(ConflictError):
        store.publish(
            a, "payload", la["analysis_id"], "expired", "transcript", value, limit=16777216
        )
    with pytest.raises(ConflictError):
        store.publish(
            b,
            "payload",
            la["analysis_id"],
            la["analysis_publication"]["operation_token"],
            "transcript",
            value,
            limit=16777216,
        )


def test_semantic_orphan_recovery_and_stable_item_ids(monkeypatch):
    store = AudioEvidenceStore(InMemoryKVStore(), media_limits={"allow_volatile": True})
    scope = Scope(org="a")
    ledger = prepared(store, scope)
    aid, token = ledger["analysis_id"], ledger["analysis_publication"]["operation_token"]
    tr = {**transcript(), "analysis_id": aid}
    receipt = store.publish(scope, "payload", aid, token, "transcript", tr, limit=16777216)
    value = {**semantics(), "analysis_id": aid, **receipt}
    original = store.mutate_key
    monkeypatch.setattr(
        store,
        "mutate_key",
        lambda *args: (
            (_ for _ in ()).throw(RuntimeError("crash"))
            if "/media/audio-analyses/" in args[1]
            else original(*args)
        ),
    )
    with pytest.raises(RuntimeError):
        store.publish(scope, "payload", aid, token, "semantic", value, limit=2097152)
    ids = store.get(scope, ledger_key("payload"))["items"]
    monkeypatch.setattr(store, "mutate_key", original)
    assert store.cached(scope, "payload", "semantic", limit=2097152) == value
    assert store.get(scope, ledger_key("payload"))["items"] == ids
    assert store.get(scope, analysis_key("asset", aid))["analysis_state"] == "completed"


def test_audio_kv_blob_is_chunked_verified_and_scoped():
    kv = InMemoryKVStore()
    blobs = AudioKVBlobs(kv, allow_volatile=True, chunk_bytes=16)
    scope = Scope(org="o", user="u")
    key = attachment_key(asset_identity(scope, "payload"), "revision", "transcript")
    raw = b"audio-transcript" * 20
    assert blobs.insert(scope, key, io.BytesIO(raw)) == key
    with blobs.get(scope, key) as stream:
        assert stream.read() == raw
    assert len(blobs.media.manifest(scope, key)["chunks"]) > 1
    with pytest.raises(NotFoundError):
        blobs.get(Scope(org="o", user="other"), key)
    with pytest.raises(ConflictError):
        blobs.insert(scope, key, io.BytesIO(b"changed"))
    with blobs.get(scope, key) as stream:
        assert stream.read() == raw


def test_audio_asset_namespace_is_independent():
    scope = Scope(org="o", user="u")
    from jiuwen_memory.common.type_def.image_evidence import asset_identity as image_identity

    assert asset_identity(scope, "payload") != image_identity(scope, "file:///payload")


def test_revision_capacity_prevents_publication_after_both_attachments_are_staged():
    from jiuwen_memory.common.type_def.audio_evidence import source_key
    from jiuwen_memory.common.type_def.audio_evidence_codec import encode

    store = AudioEvidenceStore(InMemoryKVStore(), media_limits={"allow_volatile": True})
    scope = Scope(org="a")
    ledger = prepared(store, scope)
    aid, token = ledger["analysis_id"], ledger["analysis_publication"]["operation_token"]
    tr = {**transcript(), "analysis_id": aid}
    receipt = store.publish(scope, "payload", aid, token, "transcript", tr, limit=16777216)
    value = {**semantics(), "analysis_id": aid, **receipt}
    total = len(encode(tr)) + len(encode(value))
    store.fs.media.max_revision_bytes = total - 1
    with pytest.raises(ValidationError, match="revision exceeds KV capacity"):
        store.publish(scope, "payload", aid, token, "semantic", value, limit=2097152)
    assert not store.kv.exists(scope, source_key("file:///memo.wav"))
    assert not store.kv.exists(
        scope, f"/media/assets/asset/revisions/{aid}/analysis-manifest"
    )
    manifest = store.fs.media.manifest(scope, receipt["transcript_ref"])
    assert manifest["mime_type"] == "application/json"


def test_audio_blob_limits_are_configurable_and_enforced():
    blobs = AudioKVBlobs(
        InMemoryKVStore(), allow_volatile=True, max_asset_bytes=32, max_revision_bytes=64
    )
    with pytest.raises(ValidationError, match="capacity"):
        blobs.insert(Scope(org="o"), "/media/blob", io.BytesIO(b"x" * 33))
