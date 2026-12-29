"""Scoped media erasure helpers, used only by explicit HARD deletion."""
import json
from contextlib import contextmanager

from jiuwen_memory.common.errors import ConflictError, NotFoundError
from jiuwen_memory.common.type_def.audio_evidence import checked_id


def guard_key(asset_id):
    return f"/media/purged/{checked_id(asset_id)}"


def _guard(kv, scope, key):
    try:
        return kv.get(scope, key)
    except NotFoundError:
        return None


def require_asset_open(kv, scope, asset_id):
    raw = _guard(kv, scope, guard_key(asset_id))
    if raw is not None and (raw in {b"purging", b"purged"} or
                            json.loads(raw)["state"] != "open"):
        raise ConflictError("media asset", asset_id, "asset was purged")


@contextmanager
def asset_write(kv, scope, asset_id):
    """Register in-flight storage writes atomically with the purge admission gate.

    A crashed writer leaves an explicit conflict requiring reconciliation; purge
    must never report success while an unaccounted writer could restore bytes.
    """
    key = guard_key(asset_id)
    for _ in range(32):
        expected = _guard(kv, scope, key)
        require_asset_open(kv, scope, asset_id)
        record = json.loads(expected) if expected else {"state": "open", "writers": 0}
        record["writers"] += 1
        if kv.compare_and_swap(scope, key, expected, json.dumps(record).encode()):
            break
    else:
        raise ConflictError("media write", asset_id, "write admission contention")
    try:
        yield
    finally:
        for _ in range(32):
            expected = kv.get(scope, key)
            record = json.loads(expected)
            record["writers"] -= 1
            if record["writers"]:
                replacement = json.dumps(record).encode()
            else:
                replacement = None if record["state"] == "open" else b"purging"
            if kv.compare_and_swap(scope, key, expected, replacement):
                break
        else:
            raise ConflictError("media write", asset_id, "write completion contention")


def key_asset(key):
    prefix = "/media/assets/"
    return key[len(prefix):].split("/", 1)[0] if key.startswith(prefix) else None


def purge_asset(kv, scope, asset_id):
    """Erase all versions through the injected KV; keep an opaque erasure guard.

    Failures propagate. Repeating the operation resumes cleanup. Shared audio
    attachments belong to the asset: surviving items lose access to that evidence,
    but this function never deletes another item's memory body.
    """
    marker = guard_key(asset_id)
    for _ in range(32):
        expected = _guard(kv, scope, marker)
        if expected in {b"purging", b"purged"}:
            break
        record = json.loads(expected) if expected else {"writers": 0}
        record["state"] = "closed"
        replacement = json.dumps(record).encode() if record["writers"] else b"purging"
        if kv.compare_and_swap(scope, marker, expected, replacement):
            if record["writers"]:
                raise ConflictError("media purge", asset_id,
                                    "in-flight media writes require reconciliation")
            break
    else:
        raise ConflictError("media purge", asset_id, "erasure admission contention")
    prefix = f"/media/assets/{asset_id}"
    for key, _raw in kv.scan(scope, prefix):
        if key == prefix or key.startswith(prefix + "/"):
            kv.delete(scope, key)
    for key, _raw in kv.scan(scope, f"/media/audio-analyses/{asset_id}/"):
        kv.delete(scope, key)
    for namespace in ("/ingest/audio-items/", "/messages/", "/media/by-source/audio/"):
        for key, raw in kv.scan(scope, namespace):
            value = json.loads(raw)
            metadata = value.get("system_metadata", {})
            if (value.get("asset_id") == asset_id or
                    metadata.get("media_asset_id") == asset_id or
                    metadata.get("audio_asset_id") == asset_id):
                if not kv.compare_and_swap(scope, key, raw, None):
                    current = _guard(kv, scope, key)
                    if current is not None and json.loads(current).get("asset_id") == asset_id:
                        raise ConflictError(
                            "media purge", asset_id, "record changed during cleanup",
                        )
    if kv.get(scope, marker) == b"purging":
        if not kv.compare_and_swap(scope, marker, b"purging", b"purged"):
            if kv.get(scope, marker) != b"purged":
                raise ConflictError("media purge", asset_id, "erasure state changed")


def purge_image_source(kv, scope, key, expected, *, expected_revision=None):
    record = json.loads(expected)
    if not record.get("deleted") and expected_revision is not None:
        if record.get("active_revision") != expected_revision:
            raise ConflictError("image delete", record["asset_id"], "revision changed")
    tombstone = {"asset_id": record["asset_id"], "deleted": True,
                 "generation": record["generation"] + 1}
    replacement = json.dumps(tombstone, sort_keys=True).encode()
    if set(record) != {"asset_id", "deleted", "generation"} or not record.get("deleted"):
        if not kv.compare_and_swap(scope, key, expected, replacement):
            raise ConflictError("image delete", record["asset_id"], "concurrent update")
    purge_asset(kv, scope, record["asset_id"])
