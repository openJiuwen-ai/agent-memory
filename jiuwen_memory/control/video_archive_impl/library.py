"""Persistent, scope-bound HTTP video resources, separate from native memory storage."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

from jiuwen_memory.common.errors import NotFoundError, PermissionDeniedError, ValidationError
from jiuwen_memory.common.media.categories import VIDEO_CATEGORIES, video_category
from jiuwen_memory.common.media.media_impl.previews import build_sprite, generation
from jiuwen_memory.common.media.media_impl.tools import resolve_executable
from jiuwen_memory.common.type_def import LifecycleState, Modality, Scope
from jiuwen_memory.control.types import DeleteMode, DeleteSelector
from jiuwen_memory.control.video_resources import (
    VIDEO_RESOURCE_PREFIX as PREFIX,
)
from jiuwen_memory.control.video_resources import (
    VideoResourceError as VideoError,
)
from jiuwen_memory.storage.video_impl.video_resources import resource_database, resource_lease

from .native import NativeVideoMixin
from .storyboards import StoryboardLibraryMixin


def read_personal_record(api, scope, unit_id, *, security):
    return api.get(unit_id, scope, security=security)


def scope_key(scope):
    return json.dumps(asdict(scope), sort_keys=True, separators=(",", ":"))


class VideoLibrary(NativeVideoMixin, StoryboardLibraryMixin):
    owner_key = staticmethod(scope_key)

    def __init__(self, settings):
        self.init_storyboards(settings)
        self.root = Path(settings["root"])
        if not self.root.is_absolute() or self.root.is_symlink():
            raise ValidationError("video root must be an absolute local directory")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root = self.root.resolve()
        self.bindings = {}
        for item in settings.get("bindings", []):
            scope = Scope(**item["scope"])
            path = Path(item["root"])
            if not path.is_absolute() or path.is_symlink():
                raise ValidationError("invalid video import root")
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not path.resolve().is_relative_to(self.root):
                raise ValidationError("video import root must be inside video root")
            self.bindings[scope_key(scope)] = path.resolve()
        self.max_bytes = int(settings.get("max_bytes", 512 * 1024 * 1024))
        self.max_duration = float(settings.get("max_duration", 1800))
        self.reserve_bytes = int(settings.get("reserve_bytes", 2 * 1024**3))
        self.parse_missing = settings.get("parse_missing", [])
        self.database = self.root / "resources.db"
        self.lock = threading.RLock()
        self.native_condition = threading.Condition(self.lock)
        self.native_preparing = set()
        self.uploading = set()
        self.upload_scopes = set()
        self.preview_slots = threading.BoundedSemaphore(3)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="video-poster")
        self.sprite_slots = threading.BoundedSemaphore(3)
        self.sprite_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="video-sprite")
        self.archive_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="native-video-archive"
        )
        self.native_running_scopes = set()
        self.native_scope_versions = {}
        self.models = None
        self.model_updates = None
        self.archive_closed = False
        self.native_leases = {}
        self.native_lease_scopes = {}
        backfill = []
        with self._db() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS resources "
                "(id TEXT PRIMARY KEY, owner TEXT, created REAL, hidden INTEGER, data TEXT)"
            )
            # Interrupted uploads/previews are not silently treated as complete after restart.
            for owner, raw in db.execute("SELECT owner,data FROM resources").fetchall():
                item = json.loads(raw)
                lease = resource_lease(self.root, item["id"])
                if lease is None:
                    continue
                try:
                    current = db.execute(
                        "SELECT data FROM resources WHERE id=? AND owner=?",
                        (item["id"], owner),
                    ).fetchone()
                    if current is None:
                        continue
                    item = json.loads(current[0])
                    changed = False
                    if item.get("native_ingest"):
                        changed = self.apply_completion(item, Scope(**json.loads(owner)))
                    if (item.get("native_ingest") or item.get("direct_write")) and item[
                        "parse_state"
                    ] in {"pending", "running"}:
                        item.update(
                            parse_state="failed",
                            retry_requires_reconciliation=True,
                            error="native_write_interrupted_reconcile_required",
                        )
                        changed = True
                    if self.storyboard_mode:
                        item["storyboard_mode"] = True
                        item.setdefault("storyboard_state", "not_requested")
                        item.setdefault("original_state", "present")
                        item.setdefault("temporary_until", time.time() + self.retention_seconds)
                        if item["storyboard_state"] == "running":
                            item["storyboard_state"] = "not_requested"
                        if item["original_state"] == "releasing" and owner in self.bindings:
                            if not self._path(item, Scope(**json.loads(owner))).exists():
                                item["original_state"] = "released"
                        changed = True
                    if item["upload_state"] == "uploading":
                        item["upload_state"] = "failed"
                        item["error"] = "upload_interrupted"
                        changed = True
                    if item["preview_state"] == "running":
                        item["preview_state"] = "failed"
                        changed = True
                    if item.get("sprite_state") == "running" or (
                        item.get("sprite_state") == "pending" and item["upload_state"] == "uploaded"
                    ):
                        item["sprite_state"] = "failed"
                        changed = True
                    eligible = not item.get("hidden") and owner in self.bindings
                    uploaded = item["upload_state"] == "uploaded"
                    has_media = bool(item.get("sha256") and item.get("duration"))
                    stale = item.get("sprite_state") == "ready" and (
                        item.get("sprite", {}).get("generation") != generation(item)
                    )
                    needs_preview = "sprite_state" not in item or stale
                    if eligible and uploaded and has_media:
                        needs_preview = bool(needs_preview)
                    else:
                        needs_preview = False
                    if needs_preview:
                        item["sprite_state"] = "not_requested"
                        changed = True
                        backfill.append((item["id"], Scope(**json.loads(owner))))
                    if changed:
                        if owner in self.bindings:
                            partial = self._path(item, Scope(**json.loads(owner)))
                            partial = partial.with_suffix(partial.suffix + ".part")
                            if partial.exists() or partial.is_symlink():
                                partial.unlink()
                        db.execute(
                            "UPDATE resources SET data=? WHERE id=?", (json.dumps(item), item["id"])
                        )
                finally:
                    if lease:
                        lease.close()
        # Legacy resources: only a bounded batch is queued at startup, never native ingest.
        for resource_id, scope in [] if self.storyboard_mode else backfill[:3]:
            with self.lock:
                self._schedule_sprite(self._owned(resource_id, scope), scope)

    def _db(self):
        # Caller uses connection context for transaction plus closing via helper below.
        return resource_database(self.database)

    def bind_native(self, imports, updates):
        """Accept dependencies from the trusted runtime composition root."""
        self.native_imports = imports
        self.model_updates = updates

    def close(self):
        with self.lock:
            self.archive_closed = True
            self.native_condition.wait_for(lambda: not self.native_preparing)
        self.stop_archiving()
        self.archive_executor.shutdown(wait=True)
        self.executor.shutdown(wait=True)
        self.sprite_executor.shutdown(wait=True)
        updates = getattr(self, "model_updates", None)
        if updates is not None:
            updates.close()
        with self.lock:
            for lease in self.native_leases.values():
                lease.close()
            self.native_leases.clear()
            self.native_lease_scopes.clear()

    def _save(self, item):
        data = json.dumps(item)
        with self._db() as db:
            db.execute(
                "UPDATE resources SET data=CASE WHEN json_extract(data,'$.category_manual')=1 "
                "THEN json_set(?, '$.category',json_extract(data,'$.category'), "
                "'$.category_manual',json('true')) ELSE ? END,hidden=? WHERE id=?",
                (data, data, int(item.get("hidden", False)), item["id"]),
            )

    def _owned(self, resource_id, scope):
        try:
            if uuid.UUID(resource_id).hex != resource_id:
                raise ValueError
        except ValueError:
            raise VideoError(404, "video resource not found") from None
        with self._db() as db:
            row = db.execute(
                "SELECT data FROM resources WHERE id=? AND owner=?", (resource_id, scope_key(scope))
            ).fetchone()
        if row is None:
            raise VideoError(404, "video resource not found")
        item = json.loads(row[0])
        if item.get("hidden"):
            raise VideoError(404, "video resource not found")
        return item

    def _path(self, item, scope, kind="original"):
        root = self.bindings.get(scope_key(scope))
        if root is None:
            raise PermissionDeniedError(message="video import scope is unavailable")
        suffix = item["suffix"] if kind == "original" else ".jpg"
        if suffix not in {".mp4", ".webm", ".jpg", ".mov", ".mkv", ".avi", ".m4v", ".mpeg", ".mpg"}:
            raise VideoError(404, "video resource not found")
        marker = "-poster" if kind == "poster" else ""
        if kind == "sprite":
            version = item.get("sprite", {}).get("generation", "")
            if len(version) != 20 or any(char not in "0123456789abcdef" for char in version):
                raise VideoError(404, "video preview not ready")
            marker = "-sprite-" + version
        path = root / (item["id"] + marker + suffix)
        if path.is_symlink() or path.parent.resolve() != root:
            raise VideoError(404, "video resource not found")
        return path

    def capabilities(self, api):
        missing = [name for name in ("ffmpeg", "ffprobe") if not shutil.which(name)]
        resources = api.media_resources
        caps = resources.capabilities() if resources is not None else None
        if caps is None or not caps.video_embedding_configured:
            missing.append("embedding")
        parsing = [*missing, *self.parse_missing]
        updates = getattr(self, "model_updates", None)
        if updates is not None:
            parsing.extend(name + "_disabled" for name, enabled in updates.enabled.items()
                           if not enabled)
        if caps is None or not caps.video:
            parsing.append("native_video_pipeline")
        return {
            "available": True,
            "upload_enabled": not missing,
            "parse_enabled": not parsing,
            "missing": sorted(set(parsing)),
            "max_bytes": self.max_bytes,
            "max_duration": self.max_duration,
            "extensions": [".mp4", ".webm"],
        }

    def _new_resource(self, name, size, **values):
        item = {
            "id": uuid.uuid4().hex,
            "name": name,
            "size": size,
            "suffix": Path(name).suffix.lower(),
            "created": time.time(),
            "project": "",
            "tags": [],
            "upload_state": "uploading",
            "parse_state": "not_submitted",
            "preview_state": "pending",
            "sprite_state": "not_requested" if self.storyboard_mode else "pending",
            "storyboard_mode": self.storyboard_mode,
            "storyboard_state": "not_requested",
            "original_state": "present",
            "temporary_until": time.time() + self.retention_seconds,
            "job_id": None,
            "unit_ids": [],
            "duration": None,
            "error": None,
            "partial_write": False,
            "retry_requires_reconciliation": False,
        }
        item.update(values)
        return item

    def create(self, body, scope, api, security):
        self.require_embedding(api)
        if not isinstance(body, dict) or body.keys() - {"name", "size", "project", "tags"}:
            raise ValidationError("invalid video upload fields")
        name = body.get("name")
        size = body.get("size")
        if not isinstance(name, str) or not name:
            raise ValidationError("invalid video filename")
        if len(name) > 255 or any(ord(c) < 32 for c in name):
            raise ValidationError("invalid video filename")
        suffix = Path(name).suffix.lower()
        if suffix not in {".mp4", ".webm"}:
            raise ValidationError("only MP4 and WebM uploads are supported")
        if not isinstance(size, int) or isinstance(size, bool):
            raise VideoError(413, "video exceeds the upload size limit")
        if not 0 < size <= self.max_bytes:
            raise VideoError(413, "video exceeds the upload size limit")
        project = body.get("project", "")
        tags = body.get("tags", [])
        if not isinstance(project, str) or len(project) > 128 or any(c in project for c in "/\\"):
            raise ValidationError("invalid video project")
        if (
            not isinstance(tags, list)
            or len(tags) > 20
            or any(not isinstance(tag, str) or not tag.strip() or len(tag) > 80 for tag in tags)
        ):
            raise ValidationError("invalid video tags")
        if scope_key(scope) not in self.bindings:
            raise PermissionDeniedError(message="video uploads are not enabled for this scope")
        api.check_write(
            scope, security, tags=tags, system_metadata={"source_app": "portal", "project": project}
        )
        with self.lock, self._db() as db:
            rows = db.execute("SELECT owner,data FROM resources WHERE hidden=0").fetchall()
            reserved = 0
            for owner, raw in rows:
                pending = json.loads(raw)
                if (
                    pending["upload_state"] == "uploading"
                    and time.time() - pending["created"] < 900
                ):
                    if owner == scope_key(scope):
                        raise VideoError(409, "another video upload is in progress")
                    reserved += pending["size"]
            if shutil.disk_usage(self.root).free < self.reserve_bytes + reserved + size * 2:
                raise VideoError(507, "insufficient video storage space")
            item = self._new_resource(name, size, project=project, tags=tags)
            db.execute(
                "INSERT INTO resources VALUES (?,?,?,?,?)",
                (item["id"], scope_key(scope), item["created"], 0, json.dumps(item)),
            )
        return self.dto(item)

    def upload(self, resource_id, scope, api, security, stream, length, set_timeout):
        self.require_embedding(api)
        with self.lock:
            item = self._owned(resource_id, scope)
            api.check_write(scope, security)
            if length != item["size"] or length > self.max_bytes:
                raise VideoError(413, "upload length does not match the selected video")
            if resource_id in self.uploading or item["upload_state"] != "uploading":
                raise VideoError(409, "video upload is already active or complete")
            if time.time() - item["created"] >= 900:
                item.update(upload_state="failed", error="upload_reservation_expired")
                self._save(item)
                raise VideoError(410, "upload reservation expired; select the video again")
            if scope_key(scope) in self.upload_scopes:
                raise VideoError(409, "another video upload is active in this scope")
            if shutil.disk_usage(self.root).free < self.reserve_bytes + length * 2:
                raise VideoError(507, "insufficient video storage space")
            path = self._path(item, scope)
            self.uploading.add(resource_id)
            self.upload_scopes.add(scope_key(scope))
        temporary = path.with_suffix(path.suffix + ".part")
        start = time.monotonic()
        digest = hashlib.sha256()
        try:
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(temporary, flags, 0o600), "wb") as target:
                remaining = length
                while remaining:
                    budget = 900 - (time.monotonic() - start)
                    if budget <= 0:
                        raise VideoError(408, "video upload timed out")
                    set_timeout(min(60, budget))
                    read = getattr(stream, "read1", stream.read)
                    data = read(min(1024 * 1024, remaining))
                    if not data:
                        raise VideoError(400, "video upload was interrupted")
                    target.write(data)
                    digest.update(data)
                    remaining -= len(data)
                target.flush()
                os.fsync(target.fileno())
            probe = subprocess.run(
                [
                    resolve_executable("ffprobe"),
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-f",
                    "mov" if item["suffix"] == ".mp4" else "matroska",
                    "-show_entries",
                    "format=duration,format_name:stream=codec_type,codec_name,width,height",
                    "-of",
                    "json",
                    str(temporary),
                ],
                capture_output=True,
                check=True,
                timeout=20,
            )
            media = json.loads(probe.stdout)
            video = next(s for s in media["streams"] if s.get("codec_type") == "video")
            allowed = {".mp4": {"h264"}, ".webm": {"vp8", "vp9"}}
            formats = set(media["format"].get("format_name", "").split(","))
            expected_formats = {"mp4", "mov"} if item["suffix"] == ".mp4" else {"webm", "matroska"}
            if not formats.intersection(expected_formats):
                raise VideoError(415, "the uploaded file is not an MP4 or WebM container")
            duration = float(media["format"]["duration"])
            if video.get("codec_name") not in allowed.get(item["suffix"], set()):
                raise VideoError(415, "unsupported video codec; use H.264 MP4 or VP8/VP9 WebM")
            if not math.isfinite(duration) or not 0 < duration <= self.max_duration:
                raise VideoError(415, "video duration is invalid or exceeds the limit")
            if max(int(video.get("width", 0)), int(video.get("height", 0))) > 7680:
                raise VideoError(415, "video resolution exceeds the limit")
            os.replace(temporary, path)
            item.update(
                upload_state="uploaded",
                duration=duration,
                sha256=digest.hexdigest(),
                preview_state="running",
                error=None,
            )
            with self.lock:
                self._save(item)
                self._schedule_poster(item, scope)
                if not self.storyboard_mode:
                    self._schedule_sprite(item, scope)
            return self.dto(item)
        except Exception as error:
            item.update(upload_state="failed", error="upload_or_media_validation_failed")
            with self.lock:
                self._save(item)
            if isinstance(error, VideoError):
                raise
            raise VideoError(415, "video could not be validated; use MP4 or WebM") from None
        finally:
            try:
                if temporary.exists():
                    temporary.unlink()
            finally:
                with self.lock:
                    self.uploading.discard(resource_id)
                    self.upload_scopes.discard(scope_key(scope))

    def _schedule_poster(self, item, scope):
        if not self.preview_slots.acquire(blocking=False):
            item["preview_state"] = "failed"
            self._save(item)
            return
        try:
            self.executor.submit(self._poster, item["id"], scope)
        except Exception:
            self.preview_slots.release()
            raise

    def retry_poster(self, resource_id, scope, api, security):
        with self.lock:
            item = self._owned(resource_id, scope)
            api.check_write(scope, security)
            if item["upload_state"] != "uploaded":
                raise VideoError(409, "video upload has not completed")
            if self.storyboard_mode:
                return self.retry_storyboard(resource_id, scope, api, security)
            if item["preview_state"] != "running":
                item["preview_state"] = "running"
                self._save(item)
                self._schedule_poster(item, scope)
            return self.dto(item)

    def _poster(self, resource_id, scope):
        temporary = None
        try:
            item = self._owned(resource_id, scope)
            path = self._path(item, scope)
            poster = self._path(item, scope, "poster")
            temporary = poster.with_suffix(".tmp.jpg")
            subprocess.run(
                [
                    resolve_executable("ffmpeg"),
                    "-v",
                    "error",
                    "-nostdin",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-threads",
                    "2",
                    "-ss",
                    str(min(item["duration"] / 5, 3)),
                    "-i",
                    str(path),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=320:180:force_original_aspect_ratio=decrease,pad=320:180:(ow-iw)/2:(oh-ih)/2",
                    "-y",
                    str(temporary),
                ],
                capture_output=True,
                check=True,
                timeout=45,
            )
            os.replace(temporary, poster)
            with self.lock:
                item = self._owned(resource_id, scope)
                item["preview_state"] = "ready"
                self._save(item)
        except Exception:
            with self.lock:
                try:
                    item = self._owned(resource_id, scope)
                    item["preview_state"] = "failed"
                    self._save(item)
                except VideoError:
                    pass
        finally:
            try:
                if temporary is not None and temporary.exists():
                    temporary.unlink()
            finally:
                self.preview_slots.release()

    def _schedule_sprite(self, item, scope):
        if not self.sprite_slots.acquire(blocking=False):
            item["sprite_state"] = "failed"
            self._save(item)
            return
        item["sprite_state"] = "running"
        self._save(item)
        try:
            self.sprite_executor.submit(self._sprite, item["id"], scope)
        except Exception:
            self.sprite_slots.release()
            item["sprite_state"] = "failed"
            self._save(item)

    def retry_sprite(self, resource_id, scope, api, security):
        with self.lock:
            item = self._owned(resource_id, scope)
            api.check_write(scope, security)
            if item["upload_state"] != "uploaded":
                raise VideoError(409, "video upload has not completed")
            if self.storyboard_mode:
                return self.retry_storyboard(resource_id, scope, api, security)
            if item.get("sprite_state") == "ready" and item.get("sprite", {}).get(
                "generation"
            ) == generation(item):
                return self.dto(item)
            if item.get("sprite_state") != "running":
                self._schedule_sprite(item, scope)
            return self.dto(item)

    def _sprite(self, resource_id, scope):
        temporary = None
        try:
            with self.lock:
                item = self._owned(resource_id, scope)
                version = generation(item)
                item["sprite"] = {"generation": version}
                source = self._path(item, scope)
                destination = self._path(item, scope, "sprite")
            temporary = destination.with_suffix(".tmp.jpg")
            manifest = build_sprite(source, temporary, item["duration"])
            manifest["generation"] = version
            with self.lock:
                current = self._owned(resource_id, scope)
                if generation(current) != version:
                    raise VideoError(409, "video changed during preview generation")
                os.replace(temporary, destination)
                current.update(sprite=manifest, sprite_state="ready")
                self._save(current)
        except Exception:
            with self.lock:
                try:
                    current = self._owned(resource_id, scope)
                    current["sprite_state"] = "failed"
                    self._save(current)
                except VideoError:
                    pass
        finally:
            try:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            finally:
                self.sprite_slots.release()

    def _sync(self, item, scope, api, security):
        if item.get("job_id"):
            job = api.job_status(item["job_id"], scope=scope, security=security)
            item.update(
                parse_state=job.status.value,
                unit_ids=[value for value in job.detail.get("unit_ids", "").split(",") if value],
                error="video_processing_failed" if job.detail.get("error") else None,
                partial_write=job.detail.get("partial_write") == "true",
                retry_requires_reconciliation=job.detail.get("retry_requires_reconciliation")
                == "true",
            )
            self._save(item)
        return item

    def records(self, item, scope, api, security):
        records = []
        for unit_id in item["unit_ids"]:
            try:
                unit = read_personal_record(api, scope, unit_id, security=security)
            except NotFoundError:
                continue
            if unit is not None:
                records.append(unit)
        return records

    def detail(self, resource_id, scope, api, security):
        with self.lock:
            item = self._sync(self._owned(resource_id, scope), scope, api, security)
            result = self.dto(item)
            records = self.records(item, scope, api, security)
            if not item.get("category_manual"):
                result["category"] = "other"
                for unit in records:
                    if unit.lifecycle != LifecycleState.ACTIVE:
                        continue
                    if unit.system_metadata.get("memory_level") not in {"clm", "elm"}:
                        continue
                    category = unit.system_metadata.get("video_category")
                    if category in VIDEO_CATEGORIES:
                        result["category"] = video_category(category)
                        break
            result["memories"] = []
            for unit in records:
                if not (
                    unit.lifecycle == LifecycleState.ACTIVE
                    and unit.system_metadata.get("memory_level") in {"clm", "elm"}
                ):
                    continue
                result["memories"].append(
                    {
                        "id": unit.id,
                        "content": unit.content,
                        "tags": unit.tags,
                        "level": unit.system_metadata.get("memory_level"),
                        "start": unit.system_metadata.get("start_seconds"),
                        "end": unit.system_metadata.get("end_seconds"),
                    }
                )
            active_ids = {memory["id"] for memory in result["memories"]}
            result["slides"] = [
                slide for slide in result["slides"] if slide["memory_id"] in active_ids
            ]
            result["scope"] = asdict(scope)
            if item["parse_state"] != "not_submitted":
                # Once submitted, memory tags are authoritative, including an empty list.
                result["tags"] = list(
                    dict.fromkeys(tag for memory in result["memories"] for tag in memory["tags"])
                )
            result["tags_editable"] = (
                item["parse_state"] == "succeeded"
                and bool(result["memories"])
                and not item.get("retry_requires_reconciliation")
            )
            result["category_editable"] = result["tags_editable"]
            return result

    def save_category(self, resource_id, body, scope, api, security):
        if not isinstance(body, dict) or set(body) != {"category"}:
            raise ValidationError("invalid video category")
        if not isinstance(body["category"], str) or body["category"] not in VIDEO_CATEGORIES:
            raise ValidationError("invalid video category")
        with self.lock:
            self._owned(resource_id, scope)
            api.check_write(scope, security)
            if not self.detail(resource_id, scope, api, security)["category_editable"]:
                raise VideoError(409, "video category is editable after successful parsing")
            # Patch only these fields: another runtime may be publishing pictures.
            with self._db() as db:
                changed = db.execute(
                    "UPDATE resources SET data=json_set(data,'$.category',?, "
                    "'$.category_manual',json('true')) WHERE id=? AND owner=? AND hidden=0 "
                    "AND json_extract(data,'$.parse_state')='succeeded' "
                    "AND coalesce(json_extract(data,'$.retry_requires_reconciliation'),0)=0",
                    (body["category"], resource_id, scope_key(scope)),
                ).rowcount
            if not changed:
                raise VideoError(409, "video resource changed; refresh before saving")
            return self.detail(resource_id, scope, api, security)

    def list(
        self,
        scope,
        api,
        security,
        offset=0,
        limit=20,
        *,
        text="",
        project=None,
        source=None,
        agent=None,
        category=None,
    ):
        if offset < 0 or not 1 <= limit <= 50:
            raise ValidationError("invalid video pagination")
        if category is not None and (
            not isinstance(category, str) or category not in VIDEO_CATEGORIES
        ):
            raise ValidationError("invalid video category")
        for value, maximum in ((text, 512), (project, 128), (source, 128), (agent, 128)):
            if value is not None and (not isinstance(value, str) or len(value) > maximum):
                raise ValidationError("invalid video filter")
        if agent not in {None, scope.agent}:
            return {"count": 0, "items": []}
        predicates = ["owner=?", "hidden=0"]
        arguments = [scope_key(scope)]
        if source is not None:
            predicates.append("coalesce(json_extract(data,'$.source_app'),'portal_video')=?")
            arguments.append(source)
        if project is not None:
            predicates.append("coalesce(json_extract(data,'$.project'),'')=?")
            arguments.append(project)
        where = " AND ".join(predicates)
        with self._db() as db:
            if not text and category is None:
                count = db.execute(
                    f"SELECT count(*) FROM resources WHERE {where}",
                    arguments,
                ).fetchone()[0]
                rows = db.execute(
                    f"SELECT data FROM resources WHERE {where} "
                    "ORDER BY created DESC,id DESC LIMIT ? OFFSET ?",
                    [*arguments, limit, offset],
                ).fetchall()
                return {
                    "count": count,
                    "items": [
                        self.detail(json.loads(row[0])["id"], scope, api, security) for row in rows
                    ],
                }
            rows = db.execute(
                f"SELECT data FROM resources WHERE {where} ORDER BY created DESC,id DESC LIMIT ?",
                [*arguments, 1001],
            ).fetchall()
        if len(rows) > 1000:
            raise VideoError(413, "video filter exceeds 1000 resources; narrow project or source")
        # Resolve authorized memory tags before matching/counting/pagination. No second
        # persisted tag copy: manual updates and model tags become visible immediately.
        items = [self.detail(json.loads(row[0])["id"], scope, api, security) for row in rows]
        if category is not None:
            items = [item for item in items if item["category"] == category]
        if text:
            query = text.casefold()
            matches = []
            for item in items:
                searchable = "\n".join([item["name"], *item["tags"]]).casefold()
                if query in searchable:
                    matches.append(item)
            items = matches
        end_offset = offset + limit
        return {"count": len(items), "items": items[offset:end_offset]}

    def submit(self, resource_id, scope, api, security):
        api.check_write(scope, security)
        with self.lock:
            self._owned(resource_id, scope)
            lease = resource_lease(self.root, resource_id)
        if lease is None:
            raise VideoError(409, "video write is active in another runtime")
        try:
            return self._submit_owned(resource_id, scope, api, security)
        finally:
            lease.close()

    def _submit_owned(self, resource_id, scope, api, security):
        with self.lock:
            item = self._sync(self._owned(resource_id, scope), scope, api, security)
            if item["upload_state"] != "uploaded":
                raise VideoError(409, "video upload has not completed")
            if item.get("original_state") in {"releasing", "released"}:
                raise VideoError(410, "original video was released; select the video again")
            if not self.capabilities(api)["parse_enabled"]:
                raise VideoError(
                    409, "configure video understanding and ASR models, then restart service"
                )
            if item["parse_state"] == "running":
                raise VideoError(409, "video write is already running")
            if item["parse_state"] == "succeeded":
                return {**self.dto(item), "written": len(item["unit_ids"]),
                        "unit_ids": list(item["unit_ids"])}
            if item["retry_requires_reconciliation"]:
                raise VideoError(409, "partial write requires reconciliation before retry")
            uri = api.media_resources.video.prepare_ingest(
                self._path(item, scope).as_uri(),
                scope,
                security=security,
                project=item["project"],
            )
            payload_id = "portal-video-" + resource_id
            item.update(job_id=None, direct_write=True, parse_state="running", error=None)
            self._save(item)
        try:
            units = api.add(
                uri,
                scope,
                Modality.VIDEO,
                security=security,
                tags=item["tags"],
                system_metadata={
                    "infer": True,
                    "pipeline": "video",
                    "project": item["project"],
                    "payload_id": payload_id,
                    "source_app": "portal_video",
                },
                user_metadata={"video_resource_id": resource_id},
            )
        except BaseException as error:
            with self.lock:
                item = self._owned(resource_id, scope)
                item.update(
                    parse_state=("cancelled" if type(error).__name__ in {
                        "CancelledError", "IngestCancelled",
                    } else "failed"),
                    error=type(error).__name__,
                    unit_ids=list(getattr(error, "unit_ids", ())),
                    partial_write=getattr(error, "partial_write", False),
                    retry_requires_reconciliation=getattr(
                        error, "retry_requires_reconciliation", False,
                    ),
                )
                self._save(item)
            raise
        with self.lock:
            item = self._owned(resource_id, scope)
            item.update(job_id=None, parse_state="succeeded", unit_ids=[unit.id for unit in units])
            self._save(item)
            return {**self.dto(item), "written": len(units),
                    "unit_ids": [unit.id for unit in units]}

    def retry_storyboard(self, resource_id, scope, api, security):
        with self.lock:
            item = self._sync(self._owned(resource_id, scope), scope, api, security)
            api.check_write(scope, security)
            if not self.storyboard_mode or item["parse_state"] != "succeeded":
                raise VideoError(409, "wait for native video parsing to complete")
            if item.get("original_state") == "released" and not item.get("storyboard"):
                raise VideoError(410, "temporary video expired; select the video again")
            if item.get("storyboard_state") != "running":
                item["storyboard_state"] = "not_requested"
                self._save(item)
            return self.dto(item)

    def media(self, resource_id, kind, scope, api, security, *, version=None):
        with self.lock:
            if kind not in {"original", "poster", "sprite", "frame"}:
                raise VideoError(404, "video media not found")
            item = self._sync(self._owned(resource_id, scope), scope, api, security)
            if kind == "sprite":
                if (
                    item.get("sprite_state") != "ready"
                    or item.get("sprite", {}).get("generation") != version
                    or generation(item) != version
                ):
                    raise VideoError(404, "video preview not ready")
            if item["upload_state"] != "uploaded":
                raise VideoError(404, "video media not found")
            if item["retry_requires_reconciliation"]:
                raise PermissionDeniedError(message="video task requires reconciliation")
            records = self.records(item, scope, api, security)
            if len(records) != len(item["unit_ids"]) or any(
                unit.lifecycle != LifecycleState.ACTIVE for unit in records
            ):
                raise PermissionDeniedError(message="video memory is not active")
            if kind == "original" and item.get("storyboard_mode"):
                raise VideoError(
                    410, "video memories use picture archives; original playback is unavailable"
                )
            if kind == "frame":
                if not item.get("storyboard"):
                    raise VideoError(404, "storyboard is not ready")
                manifest = item["storyboard"]
                frames = manifest["frames"]
                valid = {f"{manifest['version']}-{frame['index']:04d}": frame for frame in frames}
                frame = valid.get(version)
                if frame is None or frame["memory_id"] not in {
                    unit.id for unit in records
                }:
                    raise VideoError(404, "storyboard frame not found")
                path = self.archive_directory(item, scope) / f"{frame['index']:04d}.jpg"
                from .storyboards import image_facts

                try:
                    if path.is_symlink() or image_facts(path) != {
                        key: frame[key] for key in ("bytes", "sha256")
                    }:
                        raise ValueError("damaged frame")
                except (OSError, ValueError):
                    raise VideoError(404, "storyboard frame not found") from None
            else:
                path = self._path(item, scope, kind)
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                file = os.fdopen(os.open(path, flags, 0o600), "rb")
            except OSError:
                raise VideoError(404, "video media not ready") from None
            return file, (
                "image/jpeg"
                if kind in {"poster", "sprite", "frame"}
                else "video/mp4"
                if item["suffix"] == ".mp4"
                else "video/webm"
            )

    def forget(self, resource_id, scope, api, security):
        with self.lock:
            item = self._sync(self._owned(resource_id, scope), scope, api, security)
            if resource_id in self.uploading or item["parse_state"] in {"pending", "running"}:
                raise VideoError(409, "wait for upload or parsing to finish before forgetting")
            api.check_write(scope, security)
            for unit in self.records(item, scope, api, security):
                if unit.lifecycle == LifecycleState.ACTIVE:
                    api.delete(
                        DeleteSelector(scope=scope, unit_ids=[unit.id], mode=DeleteMode.FORGET),
                        security=security,
                    )
            item["hidden"] = True
            self._save(item)
            return {"forgotten": True}

    @staticmethod
    def dto(item):
        result = {}
        for key in (
            "id",
            "name",
            "size",
            "duration",
            "created",
            "tags",
            "project",
            "upload_state",
            "parse_state",
            "preview_state",
            "sprite_state",
            "job_id",
            "error",
            "partial_write",
            "retry_requires_reconciliation",
            "storyboard_mode",
            "storyboard_state",
            "original_state",
            "temporary_until",
        ):
            result[key] = item.get(key)
        result["category"] = video_category(item.get("category"))
        result["media_url"] = (
            None
            if item.get("storyboard_mode")
            else f"{PREFIX}/resources/{item['id']}/media/original"
        )
        result["can_rebuild_storyboard"] = bool(item.get("storyboard")) or item.get(
            "original_state"
        ) not in {"released", "releasing"}
        result["slides"] = []
        if item.get("storyboard"):
            manifest = item["storyboard"]
            result["slides"] = []
            for frame in manifest["frames"]:
                result["slides"].append(
                    {key: frame[key] for key in ("memory_id", "start", "end", "time", "index")}
                    | {
                        "url": (
                            f"{PREFIX}/resources/{item['id']}/media/frame/"
                            f"{manifest['version']}-{frame['index']:04d}"
                        )
                    }
                )
        result["poster_url"] = (
            f"{PREFIX}/resources/{item['id']}/media/poster"
            if item["preview_state"] == "ready"
            else None
        )
        result["sprite"] = None
        if item.get("sprite_state") == "ready" and item.get("sprite"):
            result["sprite"] = dict(item["sprite"])
            version = item["sprite"]["generation"]
            result["sprite"]["url"] = f"{PREFIX}/resources/{item['id']}/media/sprite/{version}"
        return result
