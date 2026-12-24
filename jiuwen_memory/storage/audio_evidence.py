"""Scoped audio directory with resumable, immutable dual-attachment publication."""

from __future__ import annotations

import hashlib
import io
import json
import uuid
from datetime import UTC, datetime

from jiuwen_memory.common.errors import ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.ingest_cancellation import check_ingest_cancelled
from jiuwen_memory.common.type_def.audio_evidence import (
    analysis_key,
    asset_key,
    attachment_key,
    ledger_key,
)
from jiuwen_memory.common.type_def.audio_evidence_codec import (
    dumps,
    encode,
    loads,
    validate_attachment,
)
from jiuwen_memory.storage.scoped_evidence_ledger import ScopedEvidenceLedger


def now_iso():
    return datetime.now(UTC).isoformat()



class AudioEvidenceStore(ScopedEvidenceLedger):
    def __init__(self, kv, *, media_limits=None):
        super().__init__(kv, dumps=dumps, loads=loads, ledger_key=ledger_key)
        self.fs = AudioKVBlobs(kv, **(media_limits or {}))

    def require_open(self, scope, asset_id):
        from jiuwen_memory.storage.media_purge import require_asset_open

        require_asset_open(self.kv, scope, asset_id)

    def get(self, scope, key):
        value = super().get(scope, key)
        if value.get("asset_id"):
            self.require_open(scope, value["asset_id"])
        return value

    def create(self, scope, key, value):
        from jiuwen_memory.storage.media_purge import asset_write

        with asset_write(self.kv, scope, value["asset_id"]):
            result = super().create(scope, key, value)
            self._check_after_write(scope, key, value["asset_id"])
            return result

    def _check_after_write(self, scope, key, asset_id):
        try:
            self.require_open(scope, asset_id)
        except ConflictError:
            try:
                current = self.kv.get(scope, key)
            except NotFoundError:
                pass
            else:
                if json.loads(current).get("asset_id") == asset_id:
                    if not self.kv.compare_and_swap(scope, key, current, None):
                        raise ConflictError("audio purge", asset_id, "cleanup changed") from None
            raise

    def mutate_key(self, scope, key, change):
        def guarded(value):
            self.require_open(scope, value["asset_id"])
            change(value)
        from jiuwen_memory.storage.media_purge import asset_write

        asset_id = self.get(scope, key)["asset_id"]
        with asset_write(self.kv, scope, asset_id):
            result = super().mutate_key(scope, key, guarded)
            self._check_after_write(scope, key, result["asset_id"])
            return result

    def compare_record(self, scope, key, expected, value, asset_id):
        from jiuwen_memory.storage.media_purge import asset_write

        with asset_write(self.kv, scope, asset_id):
            changed = self.kv.compare_and_swap(scope, key, expected, value)
            self._check_after_write(scope, key, asset_id)
            return changed

    def purge(self, scope, asset_id):
        from jiuwen_memory.storage.media_purge import purge_asset

        purge_asset(self.kv, scope, asset_id)

    def published(self, scope, payload_id, source_ref):
        ledger = self.get(scope, ledger_key(payload_id))
        if ledger["source_ref"] != source_ref:
            raise ConflictError("audio payload", payload_id, "source changed")
        if ledger["preparation"]["phase"] != "asset_published":
            raise ConflictError("audio payload", payload_id, "preparation requires reconciliation")
        asset = self.get(scope, asset_key(ledger["asset_id"]))
        if asset["state"] != "available":
            raise ValidationError("audio asset access is closed")
        return ledger, asset

    def reserve_analysis(self, scope, payload_id):
        def reserve(value):
            if value["analysis_id"] is None:
                aid = value["preparation"]["operation_token"]
                value.update(analysis_id=aid, analysis_created_at=now_iso())
                value["analysis_publication"] = {
                    "operation_token": uuid.uuid4().hex,
                    "transcript_key": attachment_key(value["asset_id"], aid, "transcript"),
                    "semantic_key": attachment_key(value["asset_id"], aid, "semantics"),
                }

        ledger = self.mutate(scope, payload_id, reserve)
        record = dict(
            record_type="audio_analysis",
            schema_version=1,
            scope=ledger["scope"],
            asset_id=ledger["asset_id"],
            analysis_id=ledger["analysis_id"],
            pipeline_version="audio-v1",
            producer={},
            created_at=ledger["analysis_created_at"],
            analysis_state="reserved",
            transcript_ref=None,
            transcript_sha256=None,
            semantic_ref=None,
            semantic_sha256=None,
        )
        key = analysis_key(ledger["asset_id"], ledger["analysis_id"])
        try:
            if not self.compare_record(scope, key, None, dumps(record, scope), ledger["asset_id"]):
                raise ConflictError("audio analysis", ledger["analysis_id"])
        except ConflictError:
            existing = self.get(scope, key)
            if any(
                existing[k] != record[k]
                for k in ("asset_id", "analysis_id", "created_at", "pipeline_version")
            ):
                raise ConflictError("audio analysis", ledger["analysis_id"]) from None
        self._check_after_write(scope, key, ledger["asset_id"])
        return ledger

    def _owned(self, scope, payload_id, analysis_id, token):
        ledger = self.get(scope, ledger_key(payload_id))
        self.published(scope, payload_id, ledger["source_ref"])
        if (
            ledger["analysis_id"] != analysis_id
            or ledger["analysis_publication"]["operation_token"] != token
        ):
            raise ConflictError("audio publication ownership", payload_id)
        return ledger

    def read_attachment(self, scope, ref, sha, limit):
        with self.fs.get(scope, ref) as source:
            raw = source.read(limit + 1)
        if len(raw) > limit or hashlib.sha256(raw).hexdigest() != sha:
            raise ValidationError("audio attachment integrity or budget mismatch")
        try:
            return validate_attachment(json.loads(raw))
        except (ValueError, TypeError) as exc:
            raise ValidationError("corrupt audio attachment") from exc

    def cached(self, scope, payload_id, kind, *, limit):
        ledger = self.get(scope, ledger_key(payload_id))
        pub = ledger["analysis_publication"]
        sha = pub.get(kind + "_sha256")
        if not sha:
            return None
        key = pub[kind + "_key"]
        try:
            ref = pub.get(kind + "_ref") or self.fs.ref_for_key(scope, key)
            result = self.read_attachment(scope, ref, sha, limit)
        except NotFoundError:
            return None
        # Repair a file committed before either directory update completed.
        self.publish(
            scope,
            payload_id,
            ledger["analysis_id"],
            pub["operation_token"],
            kind,
            result,
            limit=limit,
        )
        return result

    def publish(self, scope, payload_id, analysis_id, token, kind, attachment, *, limit):
        if kind not in {"transcript", "semantic"}:
            raise ValidationError("invalid audio publication kind")
        check_ingest_cancelled()
        ledger = self._owned(scope, payload_id, analysis_id, token)
        if (attachment.get("asset_id"), attachment.get("analysis_id")) != (
            ledger["asset_id"],
            analysis_id,
        ):
            raise ValidationError("audio attachment identity mismatch")
        if kind == "semantic":
            pub = ledger["analysis_publication"]
            if not pub.get("transcript_ref") or any(
                attachment.get(k) != pub[k] for k in ("transcript_ref", "transcript_sha256")
            ):
                raise ValidationError("semantic transcript binding mismatch")
            transcript = self.read_attachment(
                scope, pub["transcript_ref"], pub["transcript_sha256"], 16777216
            )
            validate_attachment(attachment, transcript=transcript, max_items=256)
        else:
            validate_attachment(attachment)
        raw = encode(attachment)
        if len(raw) > limit:
            raise ValidationError("audio attachment exceeds budget")
        sha = hashlib.sha256(raw).hexdigest()

        def reserve(value):
            pub = value["analysis_publication"]
            if value["analysis_id"] != analysis_id or pub["operation_token"] != token:
                raise ConflictError("audio publication ownership", payload_id)
            if pub.get(kind + "_sha256", sha) != sha:
                raise ConflictError("audio evidence", analysis_id, "reconstructed evidence changed")
            pub[kind + "_sha256"] = sha
            pub[kind + "_byte_size"] = len(raw)
            if kind == "semantic":
                item_ids = [i["audio_item_id"] for i in attachment["items"]]
                if value["items"] and [i["audio_item_id"] for i in value["items"]] != item_ids:
                    raise ConflictError("audio items", payload_id)
                if not value["items"]:
                    value["items"] = [
                        dict(
                            audio_item_id=i,
                            unit_id=str(uuid.uuid4()),
                            commit_state="pending",
                            index_state="pending",
                        )
                        for i in item_ids
                    ]

        ledger = self.mutate(scope, payload_id, reserve)
        key = ledger["analysis_publication"][kind + "_key"]
        try:
            ref = self.fs.ref_for_key(scope, key)
            self.read_attachment(scope, ref, sha, limit)
        except NotFoundError:
            try:
                ref = self.fs.insert(scope, key, io.BytesIO(raw), mime_type="application/json")
            except ConflictError:
                ref = self.fs.ref_for_key(scope, key)
            self.read_attachment(scope, ref, sha, limit)
        check_ingest_cancelled()
        self._owned(scope, payload_id, analysis_id, token)

        def manifest(value):
            if value.get(kind + "_sha256") not in (None, sha):
                raise ConflictError("audio manifest", analysis_id)
            value[kind + "_ref"], value[kind + "_sha256"] = ref, sha
            if kind == "transcript":
                if value["analysis_state"] == "reserved":
                    value["analysis_state"] = "transcript_ready"
            else:
                value["analysis_state"] = transcript["coverage"]["state"]
            value["producer"][kind] = attachment.get("producer", {})

        self.mutate_key(scope, analysis_key(ledger["asset_id"], analysis_id), manifest)

        def finish(value):
            if value["analysis_publication"]["operation_token"] != token:
                raise ConflictError("audio publication ownership", payload_id)
            value["analysis_publication"][kind + "_ref"] = ref

        self.mutate(scope, payload_id, finish)
        if kind == "semantic":
            self.publish_analysis(scope, payload_id)
        check_ingest_cancelled()
        return {kind + "_ref": ref, kind + "_sha256": sha}

    def publish_analysis(self, scope, payload_id):
        from jiuwen_memory.common.type_def.audio_evidence import source_key

        ledger, asset = self.published(
            scope, payload_id, self.get(scope, ledger_key(payload_id))["source_ref"]
        )
        record = self.get(scope, analysis_key(asset["asset_id"], ledger["analysis_id"]))
        size = asset["byte_size"] if asset["original_ref"] else 0
        size += sum(
            ledger["analysis_publication"][kind + "_byte_size"]
            for kind in ("transcript", "semantic")
        )
        if size > self.fs.media.max_revision_bytes:
            raise ValidationError("audio revision exceeds KV capacity")
        for kind in ("transcript", "semantic"):
            self.read_attachment(scope, record[kind + "_ref"], record[kind + "_sha256"], 16777216)
        if asset["original_ref"]:
            self.fs.media.read_blob(scope, asset["original_ref"])
        manifest = encode({"asset_id": asset["asset_id"], "active_revision": ledger["analysis_id"],
                           "analysis": record, "original_key": asset["original_ref"]})
        key = (
            f"/media/assets/{asset['asset_id']}/revisions/{ledger['analysis_id']}/analysis-manifest"
        )
        self.fs.media.put_immutable(scope, key, manifest)
        marker = hashlib.sha256(manifest).hexdigest().encode()
        if self.kv.exists(scope, f'{key}/published'):
            if self.kv.get(scope, f'{key}/published') != marker:
                raise ValidationError("audio publication integrity mismatch")
            return
        mapping = source_key(asset["source_ref"])
        expected = ledger.get("source_expected")
        expected = expected.encode() if expected is not None else None
        current = self.kv.get(scope, mapping) if self.kv.exists(scope, mapping) else None
        if current != manifest and not self.compare_record(
            scope, mapping, expected, manifest, asset["asset_id"],
        ):
            raise ConflictError(
                "audio analysis publication", payload_id, "source changed concurrently"
            )
        self._check_after_write(scope, mapping, asset["asset_id"])
        self.fs.media.put_immutable(scope, f'{key}/published', marker)

    def require_published_analysis(self, scope, asset_id, analysis_id):
        key = f"/media/assets/{asset_id}/revisions/{analysis_id}/analysis-manifest"
        raw = self.kv.get(scope, key)
        marker = self.kv.get(scope, f'{key}/published')
        if marker != hashlib.sha256(raw).hexdigest().encode():
            raise ValidationError("audio analysis publication integrity mismatch")
        manifest = json.loads(raw)
        if (manifest["asset_id"], manifest["active_revision"]) != (asset_id, analysis_id):
            raise ValidationError("audio publication identity mismatch")
        return manifest

    def save_semantics(self, scope, payload_id, attachment, *, limit=2097152):
        from jiuwen_memory.control.audio_ingest import require_audio_submission

        ledger = self.get(scope, ledger_key(payload_id))
        require_audio_submission(scope, payload_id, ledger["source_ref"])
        pub = ledger["analysis_publication"]
        receipt = self.publish(
            scope,
            payload_id,
            ledger["analysis_id"],
            pub["operation_token"],
            "semantic",
            attachment,
            limit=limit,
        )
        return self.get(scope, ledger_key(payload_id)), receipt["semantic_ref"]

    def mark(self, scope, payload_id, unit_id, *, ready):
        def change(value):
            for item in value["items"]:
                if item["unit_id"] == unit_id:
                    item.update(
                        commit_state="committed",
                        index_state="ready" if ready else "repair_required",
                    )
                    return
            raise ValidationError("audio commit is absent from reserved items")

        self.mutate(scope, payload_id, change)


class AudioKVBlobs:
    """Bounded immutable audio bytes/JSON; keys never grant read authorization."""

    def __init__(self, kv, **limits):
        from jiuwen_memory.storage.media_revisions import MediaRevisionStore

        options = {"max_asset_bytes": 134217728, "max_revision_bytes": 167772160}
        options.update(limits)
        self.media = MediaRevisionStore(kv, **options)

    def insert(self, scope, key, source, *, mime_type="application/octet-stream"):
        raw = source.read(self.media.max_asset_bytes + 1)
        if len(raw) > self.media.max_asset_bytes:
            raise ValidationError("audio KV blob exceeds capacity")
        self.media.stage_blob(scope, key, raw, mime_type)
        if self.media.read_blob(scope, key) != raw:
            raise ValidationError("audio KV blob readback mismatch")
        return key

    def ref_for_key(self, scope, key):
        self.media.manifest(scope, key)
        return key

    def get(self, scope, key):
        return io.BytesIO(self.media.read_blob(scope, key))
