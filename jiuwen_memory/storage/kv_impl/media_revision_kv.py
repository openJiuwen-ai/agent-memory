"""Resolve stable image memory aliases through the single CAS publication record.

The source record holds both active_revision and the corresponding MemoryUnit.
Publishing this one value makes body/original revision changes atomic; aliases
never contain a second mutable body copy. Ordinary KV records pass through.
"""

import json
from copy import deepcopy

from jiuwen_memory.common.errors import ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.type_def.image_evidence import LEGACY_IMAGE_KEYS
from jiuwen_memory.common.type_def.memory_codec import loads
from jiuwen_memory.storage.kv import KvProducer, KVStore
from jiuwen_memory.storage.kv_impl.memory_list import list_memory_entries


def alias_source(raw):
    try:
        record = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if isinstance(record, dict) and set(record) == {"media_source_key"}:
        return record["media_source_key"]
    return None


class MediaRevisionKV(KVStore):
    @property
    def media_revision_view(self):
        return True

    def __init__(self, delegate):
        if not delegate.supports_compare_and_swap():
            raise ValidationError("image revision KV requires atomic compare_and_swap")
        self.delegate = delegate

    def store_type(self):
        return self.delegate.store_type()

    def health(self):
        self.delegate.health()

    def capabilities(self):
        from jiuwen_memory.storage.capability import StoreCapability

        return frozenset(
            {StoreCapability.RESOURCE_DESCRIPTOR}.intersection(self.delegate.capabilities())
        )

    @property
    def security(self):
        return self.delegate.security

    def resource_descriptor(self):
        return self.delegate.resource_descriptor()

    def claim_single_writer(self, namespace):
        return self.delegate.claim_single_writer(namespace)

    def release_single_writer(self, namespace):
        return self.delegate.release_single_writer(namespace)

    def backend_info(self):
        return self.delegate.backend_info()

    def coordination_key(self):
        return self.delegate.coordination_key()

    @property
    def persistent_atomic_records(self):
        return self.delegate.persistent_atomic_records

    def supports_compare_and_swap(self):
        return True

    @property
    def supports_atomic_batch(self):
        return self.delegate.supports_atomic_batch

    @staticmethod
    def _check_ordinary_write(key, expected):
        if key.startswith("/media/"):
            raise ValidationError("media revisions require their publication boundary")
        if key.startswith("/memory/") and expected is not None:
            try:
                value = json.loads(expected)
            except (ValueError, TypeError):
                return
            metadata = value.get("system_metadata", {}) if isinstance(value, dict) else {}
            if alias_source(expected) or (
                isinstance(metadata, dict) and metadata.get("media_asset_id")
            ):
                raise ValidationError("image aliases require their revision publication boundary")

    def compare_exchange(self, scope, key, expected, replacement):
        self._check_ordinary_write(key, expected)
        return self.delegate.compare_exchange(scope, key, expected, replacement)

    def compare_and_swap_many(self, writes):
        writes = list(writes)
        for _, key, expected, _ in writes:
            self._check_ordinary_write(key, expected)
        return self.delegate.compare_and_swap_many(writes)

    def remaining_ttl(self, scope, key):
        return self.delegate.remaining_ttl(scope, key)

    def compare_and_swap(self, scope, key, expected, value):
        if expected is not None and alias_source(expected):
            raise ValidationError("image aliases must publish through their source record")
        return self.delegate.compare_and_swap(scope, key, expected, value)

    def insert(self, scope, key, value, ttl=0.0):
        return self.delegate.insert(scope, key, value, ttl)

    def get(self, scope, key):
        raw = self.delegate.get(scope, key)
        source = alias_source(raw) if key.startswith("/memory/") else None
        if source is None:
            if key.startswith("/memory/"):
                try:
                    record = json.loads(raw)
                except (ValueError, TypeError):
                    record = None
                if isinstance(record, dict) and isinstance(record.get("system_metadata"), dict):
                    legacy = LEGACY_IMAGE_KEYS.intersection(record["system_metadata"])
                    image = any(
                        isinstance(segment, dict) and segment.get("source") == "image"
                        for segment in record.get("segments", [])
                    )
                    if legacy and image:
                        raise ValidationError("legacy image items require explicit migration")
            return raw
        record = json.loads(self.delegate.get(scope, source))
        if record.get("deleted") or not record.get("unit"):
            raise NotFoundError("image memory", key)
        unit = loads(json.dumps(record["unit"]).encode())
        invalid_request = (
            not source.startswith("/media/by-source/image/")
            or unit is None
            or unit.scope != scope
            or key != f"/memory/{unit.id}"
            or unit.id != record.get("asset_id")
            or unit.system_metadata.get("media_revision") != record.get("active_revision")
        )
        if invalid_request:
            raise ValidationError("invalid scoped image memory alias")
        return json.dumps(record["unit"], ensure_ascii=False).encode()

    def update(self, scope, key, value, ttl=0.0):
        source = alias_source(self.delegate.get(scope, key)) if key.startswith("/memory/") else None
        if source is None:
            return self.delegate.update(scope, key, value, ttl)
        if ttl:
            raise ValidationError("image memory revisions do not accept TTL updates")
        expected = self.delegate.get(scope, source)
        record = json.loads(expected)
        unit = loads(value)
        previous = loads(json.dumps(record["unit"]).encode())
        if previous.lifecycle.value in {"forgotten", "superseded"}:
            raise ConflictError("image memory", key, "inactive source cannot be revived")
        invalid_request = (
            record.get("deleted")
            or unit is None
            or unit.scope != scope
            or unit.id != record["asset_id"]
            or unit.system_metadata.get("media_revision") != record["active_revision"]
        )
        if invalid_request:
            raise ConflictError("image memory", key, "revision or lifecycle changed")
        changed = deepcopy(record)
        changed["unit"] = json.loads(value)
        changed["generation"] += 1
        if not self.delegate.compare_and_swap(
            scope, source, expected, json.dumps(changed).encode()
        ):
            raise ConflictError("image memory", key, "concurrent edit")

        return None

    def delete(self, scope, key):
        if not key.startswith("/memory/"):
            return self.delegate.delete(scope, key)
        try:
            raw = self.delegate.get(scope, key)
        except NotFoundError:
            return self.delegate.delete(scope, key)
        source = alias_source(raw) if key.startswith("/memory/") else None
        if source is None:
            return self.delegate.delete(scope, key)
        expected = self.delegate.get(scope, source)
        from jiuwen_memory.storage.media_purge import purge_image_source

        purge_image_source(self.delegate, scope, source, expected)
        return None

    def mget(self, scope, keys):
        return [self.get(scope, key) for key in keys]

    def exists(self, scope, key):
        try:
            self.get(scope, key)
            return True
        except NotFoundError:
            return False

    def scan(self, scope, prefix=""):
        result = []
        for key, raw in self.delegate.scan(scope, prefix):
            try:
                result.append((key, self.get(scope, key) if key.startswith("/memory/") else raw))
            except NotFoundError:
                continue
        return result

    def scan_prefix(self, scope, prefix, *, limit):
        result = []
        for key, raw in self.delegate.scan_prefix(scope, prefix, limit=limit):
            try:
                result.append((key, self.get(scope, key) if key.startswith("/memory/") else raw))
            except NotFoundError:
                continue
        return result

    def list(self, scope, *, offset=0, limit=100, memory_types=None, filters=None, extensions=None):
        return list_memory_entries(
            self.scan(scope, "/memory/"),
            scope,
            offset=offset,
            limit=limit,
            memory_types=memory_types,
            filters=filters,
            extensions=extensions,
        )

    def scopes(self):
        return self.delegate.scopes()

    def close(self):
        # Delegate lifecycle belongs to the assembly cache.
        return None


@KvProducer.register("media_revision")
def _build(config):
    return MediaRevisionKV(KvProducer.dep(config, "delegate"))
