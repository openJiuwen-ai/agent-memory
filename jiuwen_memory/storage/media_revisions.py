"""Bounded immutable media objects and atomic source/body revision publication."""

import hashlib
import json
import uuid
from copy import deepcopy

from jiuwen_memory.common.errors import ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.type_def import LifecycleState, memory_key
from jiuwen_memory.common.type_def.image_evidence import asset_identity, canonical_source_ref
from jiuwen_memory.common.type_def.memory_codec import dumps, loads


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def source_key(source_ref):
    digest = hashlib.sha256(canonical_source_ref(source_ref).encode()).hexdigest()
    return f'/media/by-source/image/{digest}'


class MediaRevisionStore:
    """All keys are scoped; the KV must enforce atomic single-value CAS.

    The by-source record is the only active pointer and contains the matching
    memory snapshot. Revision-aware KV resolves stable /memory aliases through
    it, including reads, manual edits and tombstones. No multi-key transaction
    or local filesystem is required.
    """

    def __init__(
        self,
        kv,
        *,
        max_value_bytes=1024 * 1024,
        chunk_bytes=256 * 1024,
        max_asset_bytes=20000000,
        max_revision_bytes=24000000,
        allow_volatile=False,
    ):
        budgets = (max_value_bytes, chunk_bytes, max_asset_bytes, max_revision_bytes)
        if any(type(value) is not int or value <= 0 for value in budgets):
            raise ValidationError("media KV budgets must be positive integers")
        if not isinstance(allow_volatile, bool):
            raise ValidationError("allow_volatile must be an explicit boolean")
        if not kv.supports_compare_and_swap():
            raise ValidationError("media KV requires atomic compare_and_swap")
        if not allow_volatile and not kv.persistent_atomic_records:
            raise ValidationError("media KV requires fixed persistent storage")
        if not 0 < chunk_bytes <= max_value_bytes or max_asset_bytes <= 0:
            raise ValidationError("invalid media KV value or asset budget")
        if max_revision_bytes < max_asset_bytes:
            raise ValidationError("media revision capacity is below original budget")
        self.kv = kv
        self.max_value_bytes, self.chunk_bytes = max_value_bytes, chunk_bytes
        self.max_asset_bytes, self.max_revision_bytes = max_asset_bytes, max_revision_bytes

    def delete(self, unit):
        """Tombstone only the expected body revision; repeated deletes are idempotent."""
        key = source_key(unit.source_ref)
        try:
            expected = self.kv.get(unit.scope, key)
        except NotFoundError:
            return
        record = json.loads(expected)
        if record.get("asset_id") != unit.id:
            raise ConflictError("image delete", unit.id, "source identity differs")
        from jiuwen_memory.storage.media_purge import purge_image_source

        purge_image_source(self.kv, unit.scope, key, expected,
                           expected_revision=unit.system_metadata.get("media_revision"))

    def iter_active_records(self, scope):
        for key, raw in self.kv.scan(scope, "/media/by-source/image/"):
            record = json.loads(raw)
            if record.get("deleted") or not record.get("unit"):
                continue
            if record["unit"].get("lifecycle") not in {"active", "archived"}:
                continue
            yield key, raw

    def active_records(self, scope, limit):
        records = []
        for entry in self.iter_active_records(scope):
            records.append(entry)
            if len(records) > limit:
                raise ValidationError("image exact-recall capacity exceeded; narrow the scope")
        return records

    def snapshot(self, scope, source_ref):
        try:
            raw = self.kv.get(scope, source_key(source_ref))
        except NotFoundError:
            return None, None
        record = json.loads(raw)
        if record.get("deleted"):
            raise ConflictError("image source", source_ref, "deleted source cannot be revived")
        if record.get("asset_id") != asset_identity(scope, source_ref) or not isinstance(
            record.get("active_revision"), str
        ):
            raise ValidationError("invalid image source identity")
        unit = loads(encode(record["unit"]))
        invalid_request = (
            unit is None
            or unit.scope != scope
            or unit.source_ref != canonical_source_ref(source_ref)
            or unit.id != record["asset_id"]
            or unit.system_metadata.get("media_asset_id") != unit.id
            or unit.system_metadata.get("media_revision") != record["active_revision"]
        )
        if (
            invalid_request
        ):
            raise ValidationError("image body does not match scoped source revision")
        if unit.lifecycle not in {LifecycleState.ACTIVE, LifecycleState.ARCHIVED}:
            raise ConflictError("image source", source_ref, "inactive memory cannot be revived")
        return raw, unit

    @staticmethod
    def _cache_key(scope, image_input):
        asset_id = asset_identity(scope, image_input.source_ref)
        return f"/media/assets/{asset_id}/analysis-cache/{image_input.sha256}"

    def cached_analysis(self, scope, image_input):
        key = self._cache_key(scope, image_input)
        if not self.kv.exists(scope, self.manifest_key(key)):
            return None
        return self.read_blob(scope, key).decode("utf-8")

    def cache_analysis(self, scope, image_input, content):
        self.stage_blob(
            scope,
            self._cache_key(scope, image_input),
            content.encode("utf-8"),
            "text/plain; charset=utf-8",
        )

    def put_immutable(self, scope, key, value):
        from jiuwen_memory.storage.media_purge import key_asset

        asset = key_asset(key)
        if key.startswith("/messages/"):
            meta = json.loads(value).get("system_metadata", {})
            asset = meta.get("media_asset_id") or meta.get("audio_asset_id")
        from contextlib import nullcontext

        from jiuwen_memory.storage.media_purge import asset_write

        with asset_write(self.kv, scope, asset) if asset else nullcontext():
            self._put_immutable(scope, key, value, asset)

    def _put_immutable(self, scope, key, value, asset):
        from jiuwen_memory.storage.media_purge import require_asset_open

        if len(value) > self.max_value_bytes:
            raise ValidationError("media KV single value budget exceeded")
        if not self.kv.compare_and_swap(scope, key, None, value):
            if self.kv.get(scope, key) != value:
                raise ConflictError("media immutable object", key)
        if asset:
            try:
                require_asset_open(self.kv, scope, asset)
            except ConflictError:
                self.kv.delete(scope, key)
                raise
        if self.kv.get(scope, key) != value:
            raise ValidationError("media KV readback verification failed")

    def stage_blob(self, scope, prefix, original, mime_type):
        if len(original) > self.max_asset_bytes:
            raise ValidationError("media original exceeds capacity")
        chunks = []
        for position in range(0, len(original), self.chunk_bytes):
            data = original[position:position + self.chunk_bytes]
            key = prefix if len(original) <= self.chunk_bytes else f"{prefix}/chunks/{len(chunks)}"
            self.put_immutable(scope, key, data)
            chunks.append(
                {"key": key, "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            )
        manifest = {
            "mime_type": mime_type,
            "size_bytes": len(original),
            "sha256": hashlib.sha256(original).hexdigest(),
            "original_key": prefix,
            "chunks": chunks,
        }
        self.put_immutable(scope, self.manifest_key(prefix), encode(manifest))
        return manifest

    @staticmethod
    def manifest_key(key):
        if key.endswith("/original"):
            return f"{key.removesuffix('/original')}/manifest"
        return f'{key}/manifest'

    def manifest(self, scope, key):
        return json.loads(self.kv.get(scope, self.manifest_key(key)))

    def read_blob(self, scope, key):
        manifest = self.manifest(scope, key)
        if manifest.get("original_key") != key:
            raise ValidationError("media manifest identity mismatch")
        if not 0 < manifest["size_bytes"] <= self.max_asset_bytes:
            raise ValidationError("invalid media manifest size")
        if (
            len(manifest["chunks"])
            > (self.max_asset_bytes + self.chunk_bytes - 1) // self.chunk_bytes
        ):
            raise ValidationError("media manifest exceeds chunk budget")
        data = bytearray()
        for position, chunk in enumerate(manifest["chunks"]):
            direct = manifest["size_bytes"] <= self.chunk_bytes and len(manifest["chunks"]) == 1
            expected_key = key if direct else f"{key}/chunks/{position}"
            if chunk["key"] != expected_key:
                raise ValidationError("media chunk outside revision")
            raw = self.kv.get(scope, chunk["key"])
            if (
                len(raw) != chunk["size_bytes"]
                or len(raw) > self.chunk_bytes
                or hashlib.sha256(raw).hexdigest() != chunk["sha256"]
            ):
                raise ValidationError("media chunk verification failed")
            data.extend(raw)
            if len(data) > manifest["size_bytes"]:
                raise ValidationError("media chunks exceed manifest size")
        if (
            len(data) != manifest["size_bytes"]
            or hashlib.sha256(data).hexdigest() != manifest["sha256"]
        ):
            raise ValidationError("media original verification failed")
        return bytes(data)

    def publish(
        self,
        unit,
        image_input,
        expected,
        *,
        text_vector,
        image_vector,
        vector_space,
        text_vector_space=None,
        force_revision=False,
        preserve_previous=True,
        before_publish=None,
        provenance_source=None,
        preview=None,
    ):
        """Prepare everything, verify, then CAS active_revision and its body together."""
        scope, source_ref = unit.scope, image_input.source_ref
        asset_id = asset_identity(scope, source_ref)
        revision = uuid.uuid4().hex
        current, previous = self.snapshot(scope, source_ref)
        if current != expected:
            raise ConflictError(
                "image source", source_ref, "concurrent image update or manual edit"
            )
        if (
            not force_revision
            and previous is not None
            and previous.system_metadata.get("media_sha256") == image_input.sha256
        ):
            return previous
        if previous is not None and preserve_previous:
            unit.user_metadata = deepcopy(previous.user_metadata)
            unit.lifecycle = previous.lifecycle
            for key in ("author_principal", "author_agent"):
                if key in previous.system_metadata:
                    unit.system_metadata[key] = previous.system_metadata[key]
                else:
                    unit.system_metadata.pop(key, None)
        unit.id, unit.source_ref = asset_id, source_ref
        unit.system_metadata.update(
            pipeline="image",
            media_asset_id=asset_id,
            media_revision=revision,
            media_sha256=image_input.sha256,
        )
        prefix = f"/media/assets/{asset_id}/revisions/{revision}"
        original_key = f'{prefix}/original'
        unit.segments[0].assets = [original_key]
        body = dumps(unit)
        attachment = encode(
            {
                "text_vector": text_vector,
                "text_vector_space": text_vector_space,
                "image_vector": image_vector,
                "vector_space": vector_space,
                "unit": json.loads(body),
            }
        )
        if (len(body) + len(attachment) + len(image_input.original) + len(preview or b"")
                > self.max_revision_bytes):
            raise ValidationError("media revision exceeds configured capacity")
        self.stage_blob(scope, original_key, image_input.original, image_input.mime_type)
        if preview is not None:
            self.stage_blob(scope, f'{prefix}/preview', preview, "image/jpeg")
        self.stage_blob(scope, f'{prefix}/analysis', attachment, "application/json")
        if provenance_source is not None:
            source = deepcopy(provenance_source)
            source.segments = deepcopy(unit.segments)
            source.system_metadata.update(unit.system_metadata)
            source.system_metadata["origin"] = "original"
            self.put_immutable(scope, f'/messages/{source.id}', dumps(source))
        if self.read_blob(scope, original_key) != image_input.original:
            raise ValidationError("media original readback failed")
        alias = encode({"media_source_key": source_key(source_ref)})
        try:
            existing_alias = self.kv.get(scope, memory_key(asset_id))
        except NotFoundError:
            existing_alias = None
        # The write port for aliases must be the physical KV, not its resolving view.
        if existing_alias is not None and existing_alias != alias:
            raise ConflictError("image memory identity", asset_id)
        if existing_alias is None:
            self.put_immutable(scope, memory_key(asset_id), alias)
        record = {
            "asset_id": asset_id,
            "active_revision": revision,
            "generation": json.loads(expected)["generation"] + 1 if expected else 1,
            "deleted": False,
            "unit": json.loads(body),
        }
        value = encode(record)
        if len(value) > self.max_value_bytes:
            raise ValidationError("image body exceeds atomic publication value budget")
        if before_publish is not None:
            before_publish()
        if not self.kv.compare_and_swap(scope, source_key(source_ref), expected, value):
            raise ConflictError("image source", source_ref, "expected_revision mismatch")
        return unit
