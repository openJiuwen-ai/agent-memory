"""Native picture archive publication and retention orchestration."""

import json
import os
import shutil
import threading
import time
import uuid

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.media.media_impl.previews import build_sprite, generation
from jiuwen_memory.common.media.media_impl.storyboards import (
    MAX_SLIDES,
    build_archive,
    build_archive_previews,
    clip_recipe,
    flush_publication,
    image_facts,
    interval_recipe,
)


class StoryboardLibraryMixin:
    """Host opts in and supplies authenticated contexts, never browser identities."""

    def init_storyboards(self, settings):
        self.storyboard_mode = bool(settings.get("storyboard_mode", False))
        self.retention_seconds = max(60, int(settings.get("temporary_retention_seconds", 86400)))
        self.archive_stop = threading.Event()
        self.expiry_contexts = {}
        self.expiry_wakeup = threading.Event()
        self.expiry_thread = None

    def schedule_expiry(self, scope, api, security):
        """Arm source retention using only a context supplied by an authenticated host."""
        if not self.storyboard_mode:
            return
        api.check_write(scope, security)
        with self.lock:
            if self.archive_closed:
                return
            self.expiry_contexts[self.owner_key(scope)] = (scope, api, security)
            self.expiry_wakeup.set()
            if self.expiry_thread is None:
                self.expiry_thread = threading.Thread(
                    target=self._expire_sources, name="video-source-retention", daemon=True,
                )
                self.expiry_thread.start()

    def _expire_sources(self):
        while not self.archive_stop.is_set():
            self.expiry_wakeup.clear()
            with self.lock:
                contexts = list(self.expiry_contexts.items())
            delay = 60.0
            for owner, context in contexts:
                scope, api, security = context
                try:
                    with self._db() as db:
                        rows = db.execute(
                            "SELECT data FROM resources WHERE owner=? "
                            "AND coalesce(json_extract(data,'$.original_state'),'present') "
                            "NOT IN ('released','releasing')", (owner,),
                        ).fetchall()
                    if not rows:
                        with self.lock:
                            if self.expiry_contexts.get(owner) is context:
                                self.expiry_contexts.pop(owner, None)
                        continue
                    for (raw,) in rows:
                        item = json.loads(raw)
                        if (item.get("retry_requires_reconciliation")
                                or item["parse_state"] in {"pending", "running"}):
                            continue
                        if item["parse_state"] == "succeeded" and not item.get("hidden"):
                            continue
                        remaining = 0 if item.get("hidden") else item.get(
                            "temporary_until", item["created"] + self.retention_seconds,
                        ) - time.time()
                        if remaining > 0:
                            delay = min(delay, remaining)
                            continue
                        with self.native_guard(item["id"]) as admitted:
                            if admitted:
                                self.release_original(item, scope, api, security, expired=True)
                except Exception:
                    # Revoked permissions, missing records or failed storage retain the source.
                    continue
            self.expiry_wakeup.wait(max(0.05, delay))

    def stop_archiving(self):
        self.archive_stop.set()
        self.expiry_wakeup.set()
        if self.expiry_thread is not None:
            self.expiry_thread.join()

    def process_archive(self, resource_id, scope, api, security):
        """Advance one authorized resource; return (progress, waiting for async work)."""
        api.check_write(scope, security)
        with self.native_guard(resource_id) as admitted:
            if not admitted:
                return False, False
            with self.lock:
                item = self._owned(resource_id, scope)
                if item.get("native_ingest"):
                    if self.apply_completion(item, scope):
                        self._save(item)
                else:
                    item = self._sync(item, scope, api, security)
            if item.get("retry_requires_reconciliation"):
                return False, False
            if item["parse_state"] in {"pending", "running"}:
                return False, not item.get("native_ingest")
            if (resource_id in self.uploading or item["preview_state"] == "running"
                    or item.get("sprite_state") == "running"):
                return False, True
            try:
                if item["parse_state"] == "succeeded":
                    if item.get("storyboard_state") in {"not_requested", "running"}:
                        self.materialize_storyboard(item, scope, api, security)
                    elif (item.get("storyboard_state") == "ready"
                          and item.get("original_state") != "released"):
                        self.release_original(item, scope, api, security)
                    else:
                        return False, False
                    return True, False
                if (item.get("original_state") != "released"
                        and time.time() >= item.get("temporary_until", float("inf"))):
                    self.release_original(item, scope, api, security, expired=True)
            except Exception:
                with self.lock:
                    current = self._owned(resource_id, scope)
                    current["storyboard_state"] = "failed"
                    self._save(current)
            return False, False

    def archive_directory(self, item, scope):
        version = item.get("storyboard", {}).get("version", "")
        if len(version) != 20 or any(char not in "0123456789abcdef" for char in version):
            raise ValidationError("storyboard version is invalid")
        root = self.bindings[self.owner_key(scope)]
        path = root / f"{item['id']}-frames-{version}"
        if path.is_symlink() or path.resolve().parent != root:
            raise ValidationError("unsafe storyboard directory")
        return path

    def verified_archive(self, item, scope):
        directory = self.archive_directory(item, scope)
        frames = item["storyboard"]["frames"]
        if not 0 < len(frames) <= MAX_SLIDES:
            raise ValueError("invalid storyboard frame count")
        for index, frame in enumerate(frames):
            path = directory / f"{index:04d}.jpg"
            if (
                frame["index"] != index
                or path.is_symlink()
                or image_facts(path) != {key: frame[key] for key in ("bytes", "sha256")}
            ):
                raise ValueError("storyboard integrity check failed")
        return directory

    def materialize_storyboard(self, item, scope, api, security):
        with self.lock:
            item = self._sync(self._owned(item["id"], scope), scope, api, security)
            records = self.records(item, scope, api, security)
            recipe = clip_recipe(records, item["duration"])
            item["storyboard_state"] = "running"
            self._save(item)
        existing = item.get("storyboard")
        source = self._path(item, scope)
        revision = ""
        item.setdefault("sprite_from_archive", False)
        if existing:
            try:
                self.verified_archive(item, scope)
                old_recipe = [
                    {key: frame[key] for key in ("memory_id", "start", "end", "time")}
                    for frame in existing["frames"]
                ]
            except (OSError, ValueError, KeyError, ValidationError):
                if not source.is_file():
                    raise
                old_recipe = None
                revision = uuid.uuid4().hex
        else:
            old_recipe = None
        if old_recipe != recipe and source.is_file():
            item["storyboard"] = build_archive(
                source,
                self.bindings[self.owner_key(scope)],
                item["id"],
                item["sha256"],
                recipe,
                self.archive_stop.is_set,
                revision=revision,
            )
        elif existing:
            if interval_recipe(recipe) != interval_recipe(old_recipe):
                raise ValueError("video memories changed; reselect original video")
            recipe = old_recipe
        else:
            raise ValueError("original video is required for picture extraction")
        directory = self.verified_archive(item, scope)
        poster = self._path(item, scope, "poster")
        temporary_poster = poster.with_suffix(".archive.tmp.jpg")
        temporary_sprite = poster.with_suffix(".sprite.archive.tmp.jpg")
        try:
            manifest = build_archive_previews(
                directory, item["storyboard"], temporary_poster, temporary_sprite
            )
            if source.is_file():
                manifest = build_sprite(source, temporary_sprite, item["duration"])
                item["sprite_from_archive"] = False
            elif (
                not item.get("sprite_from_archive")
                and item.get("sprite", {}).get("generation") == generation(item)
                and self._path(item, scope, "sprite").is_file()
            ):
                retained = self._path(item, scope, "sprite")
                expected = item["storyboard"].get("previews", {}).get("sprite")
                if image_facts(retained, 2 * 1024**2) != expected:
                    raise ValueError("retained dense preview is damaged; reselect original")
                shutil.copyfile(retained, temporary_sprite)
                manifest = {
                    key: value for key, value in item["sprite"].items() if key != "generation"
                }
            else:
                item["sprite_from_archive"] = True
            sprite_version = generation(item)
            sprite = (
                self.bindings[self.owner_key(scope)] / f"{item['id']}-sprite-{sprite_version}.jpg"
            )
            with self.lock:
                current = self._sync(self._owned(item["id"], scope), scope, api, security)
                if current["parse_state"] != "succeeded" or current.get(
                    "retry_requires_reconciliation"
                ):
                    raise ValueError("video task changed during archiving")
                if interval_recipe(
                    clip_recipe(self.records(current, scope, api, security), current["duration"])
                ) != interval_recipe(recipe):
                    raise ValueError("video memories changed during archiving")
                os.replace(temporary_poster, poster)
                os.replace(temporary_sprite, sprite)
                flush_publication(
                    [
                        *(
                            directory / f"{frame['index']:04d}.jpg"
                            for frame in item["storyboard"]["frames"]
                        ),
                        poster,
                        sprite,
                    ]
                )
                manifest["generation"] = sprite_version
                item["storyboard"]["previews"] = {
                    "poster": image_facts(poster),
                    "sprite": image_facts(sprite, 2 * 1024**2),
                }
                current.update(
                    storyboard=item["storyboard"],
                    storyboard_state="ready",
                    preview_state="ready",
                    sprite_state="ready",
                    sprite=manifest,
                    sprite_from_archive=item["sprite_from_archive"],
                )
                self._save(current)
                self.release_original(current, scope, api, security)
        finally:
            temporary_poster.unlink(missing_ok=True)
            temporary_sprite.unlink(missing_ok=True)

    def release_original(self, item, scope, api, security, expired=False):
        with self.lock:
            # Refresh before removal: a concurrent request may have submitted native ingest.
            with self._db() as db:
                row = db.execute("SELECT data FROM resources WHERE id=?", (item["id"],)).fetchone()
            current = json.loads(row[0])
            api.check_write(scope, security)
            current = self._sync(current, scope, api, security)
            if current.get("retry_requires_reconciliation"):
                return
            if expired and not current.get("hidden"):
                if current["parse_state"] == "succeeded":
                    return
                if time.time() < current.get(
                    "temporary_until", current["created"] + self.retention_seconds
                ):
                    return
            if current["id"] in self.uploading or current["parse_state"] in {"pending", "running"}:
                return
            if current["preview_state"] == "running" or current.get("sprite_state") == "running":
                return
            if current.get("original_state") == "released":
                return
            api.check_write(scope, security)
            if not expired:
                self.verified_archive(current, scope)
                recipe = clip_recipe(
                    self.records(current, scope, api, security), current["duration"]
                )
                recorded = [
                    {key: frame[key] for key in ("memory_id", "start", "end", "time")}
                    for frame in current["storyboard"]["frames"]
                ]
                if recipe != recorded:
                    raise ValueError("storyboard no longer matches native clips")
                if current["preview_state"] != "ready" or current.get("sprite_state") != "ready":
                    raise ValueError("preview publication incomplete")
                if current.get("sprite", {}).get("generation") != generation(current):
                    raise ValueError("preview generation mismatch")
                for kind in ("poster", "sprite"):
                    if (
                        image_facts(self._path(current, scope, kind), 2 * 1024**2)
                        != current["storyboard"]["previews"][kind]
                    ):
                        raise ValueError("preview integrity check failed")
            current["original_state"] = "releasing"
            self._save(current)
            self._path(current, scope).unlink(missing_ok=True)
            current.update(original_state="released", original_released_at=time.time())
            if expired and current.get("storyboard_state") != "ready":
                current["storyboard_state"] = "source_expired"
            self._save(current)
