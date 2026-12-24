"""Approved audio admission, private snapshots and scoped execution capabilities."""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
import tempfile
import uuid
import wave
from contextvars import ContextVar
from dataclasses import asdict
from pathlib import Path

from jiuwen_memory.common.errors import ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.ingest_cancellation import check_ingest_cancelled
from jiuwen_memory.common.security.protection.local_media import LocalMediaImports
from jiuwen_memory.common.type_def.audio_evidence import (
    AudioInput,
    asset_identity,
    asset_key,
    ledger_key,
    original_key,
    source_key,
)
from jiuwen_memory.common.type_def.audio_evidence_codec import dumps
from jiuwen_memory.storage.audio_evidence import AudioEvidenceStore, now_iso
from jiuwen_memory.storage.store_manager import StoreManagerProducer, resolve_name

_SUBMISSION = ContextVar("approved_audio_submission", default=None)


def run_audio_submission(task, scope, payload_id, source_ref):
    token = _SUBMISSION.set((scope, payload_id, source_ref))
    try:
        return task()
    finally:
        _SUBMISSION.reset(token)


def require_audio_submission(scope, payload_id, source_ref):
    from jiuwen_memory.common.image_input import image_snapshot_authorizer

    if (
        _SUBMISSION.get() != (scope, payload_id, source_ref)
        and image_snapshot_authorizer.get() is None
    ):
        raise ValidationError("automatic audio requires an authorized add request")


def audio_info(path):
    try:
        with wave.open(str(path), "rb") as source:
            frames, rate, channels = (
                source.getnframes(),
                source.getframerate(),
                source.getnchannels(),
            )
            # Read the complete waveform to reject truncated PCM containers.
            remaining = frames * channels * source.getsampwidth()
            while remaining:
                chunk = source.readframes(min(frames, 65536))
                if not chunk:
                    raise ValidationError("truncated audio")
                remaining -= len(chunk)
            return dict(
                duration_ms=round(frames * 1000 / rate),
                sample_rate_hz=rate,
                channels=channels,
                container="wav",
                codec="pcm",
                mime_type="audio/wav",
            )
    except (wave.Error, EOFError):
        pass
    probe, decoder = shutil.which("ffprobe"), shutil.which("ffmpeg")
    if not probe or not decoder:
        raise ValidationError("non-PCM audio requires ffprobe and ffmpeg")
    try:
        result = subprocess.run(
            [probe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
            capture_output=True,
            check=True,
            timeout=60,
        )
        info = json.loads(result.stdout)
        streams = info["streams"]
        audio = [s for s in streams if s["codec_type"] == "audio"]
        if len(audio) != 1 or any(s["codec_type"] == "video" for s in streams):
            raise ValidationError("audio admission requires one audio stream and no video")
        s = audio[0]
        container = info["format"]["format_name"]
        codec = s["codec_name"]
        if container == "mp3" and codec == "mp3":
            mime = "audio/mpeg"
        elif "mp4" in container and codec in {"aac", "alac"}:
            mime = "audio/mp4"
        elif container == "wav" and codec.startswith("pcm_"):
            mime = "audio/wav"
        else:
            raise ValidationError("unsupported audio container and codec combination")
        subprocess.run(
            [decoder, "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-"],
            capture_output=True,
            check=True,
            timeout=300,
        )
        return dict(
            duration_ms=round(float(info["format"]["duration"]) * 1000),
            sample_rate_hz=int(s["sample_rate"]),
            channels=int(s["channels"]),
            container=container,
            codec=codec,
            mime_type=mime,
        )
    except (ValueError, KeyError, subprocess.SubprocessError) as exc:
        raise ValidationError("audio cannot be decoded") from exc


def file_digest(path):
    with Path(path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


class AudioIngestService:
    def __init__(
        self,
        evidence,
        *,
        local_media_roots=None,
        max_bytes=134217728,
        max_duration_seconds=14400,
        reserve_bytes=0,
        projection=None,
        retain_original=False,
        timeout_seconds=1800,
    ):
        if (
            not 0 < max_bytes <= 134217728
            or not 0 < max_duration_seconds <= 14400
            or reserve_bytes < 0
        ):
            raise ValidationError("invalid audio admission limits")
        if not isinstance(retain_original, bool):
            raise ValidationError("retain_original must be a boolean")
        invalid_request = (
            isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds) or timeout_seconds <= 0
        )
        if invalid_request:
            raise ValidationError("audio timeout_seconds must be finite and positive")
        self.timeout_seconds = timeout_seconds
        self.retain_original = retain_original
        self.evidence, self.projection = evidence, projection
        self.imports = LocalMediaImports(local_media_roots)
        self.max_bytes, self.max_duration_seconds, self.reserve_bytes = (
            max_bytes,
            max_duration_seconds,
            reserve_bytes,
        )

    def prepare(self, uri, scope, payload_id, source_ref):
        from jiuwen_memory.common.audio_input import audio_upload
        upload = audio_upload.get()
        trusted = upload is not None and upload[:2] == (uri, scope)
        canonical = uri if trusted else self.imports.preflight_audio(uri, scope)
        if uri != canonical or source_ref != canonical:
            raise ValidationError("audio content and source_ref must equal the canonical file URI")
        with tempfile.TemporaryDirectory(prefix="audio-admission-") as root:
            if trusted:
                if len(upload[2]) > self.max_bytes:
                    raise ValidationError("audio upload exceeds admission budget")
                staged = Path(root) / "upload.wav"
                staged.write_bytes(upload[2])
            else:
                staged = self.imports.stage(
                    uri, scope, Path(root), max_bytes=self.max_bytes,
                    reserve_bytes=self.reserve_bytes,
                )
            info = audio_info(staged)
            if not 0 < info["duration_ms"] <= self.max_duration_seconds * 1000:
                raise ValidationError("audio duration exceeds limit")
            sha, size = file_digest(staged), staged.stat().st_size
            aid, token = asset_identity(scope, payload_id), uuid.uuid4().hex
            self.evidence.require_open(scope, aid)
            prior_source = (
                self.evidence.kv.get(scope, source_key(canonical))
                if self.evidence.kv.exists(scope, source_key(canonical))
                else None
            )
            ledger = dict(
                source_expected=prior_source.decode() if prior_source else None,
                record_type="audio_ingest_ledger",
                schema_version=1,
                scope=asdict(scope),
                payload_id=payload_id,
                asset_id=aid,
                source_ref=canonical,
                preparation=dict(
                    phase="reserved",
                    operation_token=token,
                    fs_key=original_key(aid, token),
                    retain_original=self.retain_original or trusted,
                    sha256=sha,
                    byte_size=size,
                ),
                analysis_id=None,
                analysis_publication={},
                items=[],
                history=[],
                asset_info=info,
                created_at=now_iso(),
            )
            try:
                if not self.evidence.compare_record(
                    scope, ledger_key(payload_id), None, dumps(ledger, scope), aid,
                ):
                    raise ConflictError("audio payload", payload_id)
            except ConflictError:
                old = self.evidence.get(scope, ledger_key(payload_id))
                if (old["source_ref"], old["preparation"]["sha256"]) != (canonical, sha):
                    raise ConflictError(
                        "audio payload", payload_id, "source or content changed"
                    ) from None
                _, asset = self.evidence.published(scope, payload_id, canonical)
                if asset["original_ref"]:
                    self.with_original(scope, asset, lambda path: None)
                self.evidence.reserve_analysis(scope, payload_id)
                return canonical
            try:
                self.evidence.require_open(scope, aid)
            except ConflictError:
                self.evidence.kv.delete(scope, ledger_key(payload_id))
                raise
            check_ingest_cancelled()
            if self.retain_original or trusted:
                with staged.open("rb") as stream:
                    self.evidence.fs.insert(
                        scope, original_key(aid, token), stream, mime_type=info["mime_type"]
                    )
            self.recover_preparation(scope, payload_id, retired_token=token)
        self.evidence.reserve_analysis(scope, payload_id)
        return canonical

    def with_original(self, scope, asset, consumer):
        with tempfile.TemporaryDirectory(prefix="audio-model-") as root:
            if not asset.get("original_ref"):
                path = self.imports.stage(
                    asset["source_ref"],
                    scope,
                    Path(root),
                    max_bytes=self.max_bytes,
                    reserve_bytes=self.reserve_bytes,
                )
                if (
                    path.stat().st_size != asset["byte_size"]
                    or file_digest(path) != asset["sha256"]
                ):
                    raise ValidationError("original audio integrity mismatch")
                check_ingest_cancelled()
                return consumer(path)
            suffix = {"audio/wav": ".wav", "audio/mpeg": ".mp3", "audio/mp4": ".m4a"}.get(
                asset.get("mime_type"), ""
            )
            path = Path(root) / ("original" + suffix)
            size = 0
            with (
                self.evidence.fs.get(scope, asset["original_ref"]) as source,
                path.open("xb") as target,
            ):
                while True:
                    chunk = source.read(min(1048576, self.max_bytes - size + 1))
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise ValidationError("original audio exceeds budget")
                    target.write(chunk)
            if size != asset["byte_size"] or file_digest(path) != asset["sha256"]:
                raise ValidationError("original audio integrity mismatch")
            check_ingest_cancelled()
            return consumer(path)

    def recover_preparation(self, scope, payload_id, *, retired_token):
        ledger = self.evidence.get(scope, ledger_key(payload_id))
        prep = ledger["preparation"]
        if prep["operation_token"] != retired_token:
            raise ConflictError("audio recovery", payload_id, "ownership changed")
        if prep["phase"] == "asset_published":
            return
        if not prep.get("retain_original", True):
            self.with_original(
                scope, {**prep, "source_ref": ledger["source_ref"]}, lambda path: None
            )
            ref = None
        else:
            try:
                ref = self.evidence.fs.ref_for_key(scope, prep["fs_key"])
            except NotFoundError as missing_original:
                # This explicit operator recovery is called only after the old writer retired.
                # Restore a missing file through admission again, never overwrite a partial file.
                with tempfile.TemporaryDirectory(prefix="audio-recovery-") as root:
                    staged = self.imports.stage(
                        ledger["source_ref"],
                        scope,
                        Path(root),
                        max_bytes=self.max_bytes,
                        reserve_bytes=self.reserve_bytes,
                    )
                    if (
                        staged.stat().st_size != prep["byte_size"]
                        or file_digest(staged) != prep["sha256"]
                    ):
                        raise ConflictError(
                            "audio recovery", payload_id, "source content changed"
                        ) from missing_original
                    with staged.open("rb") as source:
                        ref = self.evidence.fs.insert(
                            scope, prep["fs_key"], source,
                            mime_type=ledger["asset_info"]["mime_type"],
                        )
            provisional = dict(original_ref=ref, byte_size=prep["byte_size"], sha256=prep["sha256"])
            self.with_original(scope, provisional, lambda path: None)

        def advance(value, phase):
            if value["preparation"]["operation_token"] != retired_token:
                raise ConflictError("audio recovery", payload_id, "ownership changed")
            value["preparation"]["phase"] = phase

        self.evidence.mutate(scope, payload_id, lambda v: advance(v, "file_verified"))
        asset = dict(
            record_type="audio_asset",
            schema_version=1,
            scope=ledger["scope"],
            asset_id=ledger["asset_id"],
            original_ref=ref,
            source_ref=ledger["source_ref"],
            byte_size=prep["byte_size"],
            sha256=prep["sha256"],
            **ledger["asset_info"],
            created_at=ledger["created_at"],
            state="available",
        )
        try:
            existing = self.evidence.get(scope, asset_key(ledger["asset_id"]))
            if any(existing[k] != asset[k] for k in asset if k != "state"):
                raise ConflictError("audio recovery", payload_id, "asset differs")
        except NotFoundError:
            self.evidence.create(scope, asset_key(ledger["asset_id"]), asset)
        self.evidence.mutate(scope, payload_id, lambda v: advance(v, "asset_published"))

    def reconcile(self, job, domain):
        # Same item-level domain reconciliation as images, with independent audio keys.
        ledger, _ = self.evidence.published(job.scope, job.payload_id, job.source_ref)
        if set(job.unit_ids) - {i["unit_id"] for i in ledger["items"]}:
            raise ConflictError("audio retry", job.payload_id, "unaccounted semantic writes")
        for item in ledger["items"]:
            stored = domain.get(job.scope, [item["unit_id"]])
            if stored:
                unit = stored[0]
                invalid_request = (
                    unit.scope != job.scope
                    or unit.source_ref != job.source_ref
                    or unit.lifecycle.value != "active"
                    or unit.system_metadata.get("audio_asset_id") != ledger["asset_id"]
                    or unit.system_metadata.get("audio_analysis_id") != ledger["analysis_id"]
                )
                if (
                    invalid_request
                ):
                    raise ConflictError("audio retry", item["unit_id"], "domain identity differs")
            elif item["commit_state"] == "committed":
                raise ConflictError("audio retry", item["unit_id"], "committed memory is missing")


def audio_payload_metadata(engine, item, meta):
    binding = engine.audio_write_binding()
    payload_id = str(meta.get("payload_id", ""))
    if not payload_id:
        raise ValidationError("audio add requires an explicit payload_id")
    from jiuwen_memory.common.image_input import image_snapshot_authorizer
    if image_snapshot_authorizer.get() is None:
        raise ValidationError("audio requires an authorized add context")
    engine.audio_ingest.prepare(item.content, item.scope, payload_id, item.source_ref)
    require_audio_submission(item.scope, payload_id, item.source_ref)
    if (
        str(meta.get("infer", "")).lower() != "true"
        or item.content != item.source_ref
        or any(str(meta.get(k, "")).lower() == "true" for k in ("middle", "procedural"))
    ):
        raise ValidationError("invalid automatic audio execution")
    service = engine.audio_ingest
    ledger, asset = service.evidence.published(item.scope, payload_id, item.source_ref)
    if asset["original_ref"]:
        service.with_original(item.scope, asset, lambda path: None)
    from types import SimpleNamespace
    service.reconcile(
        SimpleNamespace(
            scope=item.scope, payload_id=payload_id, source_ref=item.source_ref, unit_ids=[]
        ),
        engine.document_store,
    )
    for reserved in ledger["items"]:
        previous = engine.document_store.get(item.scope, [reserved["unit_id"]])
        if previous:
            image_snapshot_authorizer.get()(previous[0], True)
    pub = ledger["analysis_publication"]

    def publish(attachment):
        require_audio_submission(item.scope, payload_id, item.source_ref)
        return service.evidence.publish(
            item.scope,
            payload_id,
            ledger["analysis_id"],
            pub["operation_token"],
            "transcript",
            attachment,
            limit=16777216,
        )

    cached = service.evidence.cached(item.scope, payload_id, "transcript", limit=16777216)
    receipt = service.evidence.get(item.scope, ledger_key(payload_id))["analysis_publication"]
    trusted = AudioInput(
        asset["asset_id"],
        ledger["analysis_id"],
        asset["duration_ms"],
        lambda consume: service.with_original(item.scope, asset, consume),
        publish,
        {"attachment": cached, **receipt} if cached is not None else None,
        asset["sha256"],
    )
    return binding, asset["original_ref"], trusted


def build_audio_ingest(config):
    params = config.params.get("audio_ingest")
    if params is None:
        return None
    if not isinstance(params, dict):
        raise ValidationError("engine audio_ingest must be a configuration mapping")
    manager = StoreManagerProducer.resolve(config)
    params = dict(params)
    media_kv = params.pop("kv_store", resolve_name(config, "kv_store"))
    return AudioIngestService(
        AudioEvidenceStore(
            manager.kv(media_kv),
            media_limits=config.ctx.globals.get("audio_media_limits", {}),
        ),
        **params,
    )
