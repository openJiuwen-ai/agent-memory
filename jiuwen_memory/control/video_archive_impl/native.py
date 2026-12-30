"""Archive native SDK/API video writes without relying on a Portal upload."""

import hashlib
import json
import os
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from urllib.parse import unquote, urlsplit

from jiuwen_memory.common.errors import ConflictError, PermissionDeniedError, ValidationError
from jiuwen_memory.common.media.media_impl.tools import resolve_executable
from jiuwen_memory.common.media.video_errors import public_video_error
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.storage.video_impl.video_resources import resource_lease


def prepare_archive_settings(globals_config, normalizers):
    """Include explicit normalizer roots, which override globals in SDK profiles."""
    nodes = [globals_config]

    def visit(value):
        if not isinstance(value, dict):
            return
        if "local_media_roots" in value:
            nodes.append(value)
        for child in list(value.values()):
            if isinstance(child, dict):
                visit(child)

    for spec in normalizers.values():
        visit(spec.params)
    roots = []
    for node in nodes:
        values = node.get("local_media_roots", [])
        if isinstance(values, str):
            try:
                values = json.loads(values)
            except (ValueError, TypeError) as error:
                if globals_config.get("video_archive"):
                    raise ValidationError("invalid local_media_roots JSON") from error
                return None, []
        if values is not None and not isinstance(values, list):
            if globals_config.get("video_archive"):
                raise ValidationError("local_media_roots must be a list")
            return None, []
        for value in values or []:
            if value not in roots:
                roots.append(value)
    if globals_config.get("video_archive") is not False:
        from jiuwen_memory.common.log import get_logger
        from jiuwen_memory.common.security.protection.local_media import LocalMediaImports

        try:
            LocalMediaImports(roots)
        except ValidationError:
            if globals_config.get("video_archive"):
                raise
            get_logger(__name__).warning("Automatic video archive skipped: invalid import bindings")
            return None, []
    settings = archive_settings({**globals_config, "local_media_roots": roots})
    if settings:
        for managed in settings["bindings"]:
            for original in roots:
                if Scope(**managed["scope"]) != Scope(**original["scope"]) and Path(
                    managed["root"]
                ).resolve().is_relative_to(Path(original["root"]).resolve()):
                    raise ValidationError(
                        "managed video directory overlaps another scope's imports"
                    )
            try:
                Path(managed["root"]).mkdir(parents=True, exist_ok=True, mode=0o700)
            except OSError:
                if globals_config.get("video_archive"):
                    raise
                get_logger(__name__).warning(
                    "Automatic video archive skipped: unwritable directory"
                )
                return None, roots
        for node in nodes:
            values = node.get("local_media_roots", [])
            if isinstance(values, str):
                values = json.loads(values)
            node["local_media_roots"] = [*(values or []), *settings["bindings"]]
    return settings, roots


def archive_settings(globals_config):
    """Resolve host-owned storage; never derive a directory from a request identity."""
    configured = globals_config.get("video_archive")
    if configured is False:
        return None
    roots = globals_config.get("local_media_roots")
    if isinstance(roots, str):
        roots = json.loads(roots)
    if configured:
        if not isinstance(configured, dict):
            raise ValidationError("video_archive must be a settings object or False")
        if configured.get("storyboard_mode") is False:
            return None
        return {"storyboard_mode": True, **configured}
    if not roots:
        return None
    fingerprint = hashlib.sha256(json.dumps(roots, sort_keys=True).encode()).hexdigest()[:24]
    root = Path(roots[0]["root"]).parent / (".memory-video-" + fingerprint)
    if any(root.resolve().is_relative_to(Path(item["root"]).resolve()) for item in roots):
        raise ValidationError("configure video_archive.root outside the video import directories")
    bindings = {}
    for binding in roots:
        key = json.dumps(binding["scope"], sort_keys=True)
        bindings[key] = {
            "scope": binding["scope"],
            "root": str(root / hashlib.sha256(key.encode()).hexdigest()[:24]),
        }
    return {"root": str(root), "bindings": list(bindings.values()), "storyboard_mode": True}


class NativeVideoMixin:
    def record_completion(self, resource_id, scope, units, failed=False, *, error_code=None):
        """Persist committed IDs independently of the resource database update."""
        receipt = {
            "scope": asdict(scope),
            "unit_ids": [unit.id for unit in units or []],
            "failed": failed or units is None,
            "error": public_video_error(error_code) if failed else None,
        }
        with self.lock:
            if self.native_lease_scopes.get(resource_id) != scope:
                raise PermissionDeniedError("video completion has no matching owned lease")
            path = self.root / (resource_id + ".commit.json")
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", prefix=".commit-", dir=self.root, delete=False
                ) as stream:
                    temporary = stream.name
                    json.dump(receipt, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
                if os.name != "nt":
                    directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY, 0o600)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
            finally:
                if temporary is not None:
                    Path(temporary).unlink(missing_ok=True)

    def apply_completion(self, item, scope):
        path = self.root / (item["id"] + ".commit.json")
        if not path.exists():
            return False
        if path.is_symlink() or path.stat().st_size > 1024**2:
            raise ValidationError("invalid video completion receipt")
        value = json.loads(path.read_text(encoding="utf-8"))
        if value.get("scope") != asdict(scope) or not isinstance(value.get("unit_ids"), list):
            raise ValidationError("invalid video completion receipt")
        if any(not isinstance(uid, str) or not uid for uid in value["unit_ids"]) or not isinstance(
            value.get("failed"), bool
        ):
            raise ValidationError("invalid video completion receipt")
        item.update(
            unit_ids=value["unit_ids"],
            parse_state="failed" if value["failed"] else "succeeded",
            retry_requires_reconciliation=value["failed"],
            error=public_video_error(value.get("error")) if value["failed"] else None,
        )
        return True

    @contextmanager
    def native_guard(self, resource_id):
        with self.lock:
            owned = resource_id in self.native_leases
            lease = None if owned else resource_lease(self.root, resource_id)
        if owned:
            yield True
        elif lease is None:
            yield False
        else:
            try:
                yield True
            finally:
                lease.close()

    def release_finished_leases(self):
        with self.lock:
            for rid in list(self.native_leases):
                if rid in self.native_preparing:
                    continue
                with self._db() as db:
                    row = db.execute("SELECT data FROM resources WHERE id=?", (rid,)).fetchone()
                item = json.loads(row[0]) if row else {"parse_state": "failed"}
                if (
                    item.get("hidden")
                    or item["parse_state"] == "failed"
                    or item.get("storyboard_state")
                    in {
                        "ready",
                        "failed",
                    }
                ):
                    self.native_leases.pop(rid).close()
                    self.native_lease_scopes.pop(rid, None)

    def prepare_native(self, uri, scope, api, security, metadata):
        """Take a scope-admitted snapshot before parsing; never delete a caller's file."""
        api.check_write(scope, security)
        updates = getattr(self, "model_updates", None)
        if updates is not None:
            updates.check_enabled()
        if not getattr(api, "video_embedding_configured", True):
            raise ValidationError("configure an Embedding model before adding video memories")
        # A Portal upload already has a resource row and a managed source.
        filename = Path(unquote(urlsplit(uri).path)).name
        with self._db() as db:
            rows = db.execute(
                "SELECT data FROM resources WHERE owner=? AND hidden=0", (self.owner_key(scope),)
            ).fetchall()
        for row in rows:
            item = json.loads(row[0])
            if not item.get("native_ingest") and self._path(item, scope).as_uri() == uri:
                return uri, None
        parent = self._binding(scope)
        if parent is None:
            raise ValidationError("video archive has no binding for the target scope")
        identity = [asdict(scope), metadata.get("payload_id") or uri]
        resource_id = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:32]
        with self.lock:
            if self.archive_closed:
                raise ValidationError("video resource service is closed")
            if resource_id in self.native_preparing:
                raise ConflictError("video source preparation is already active")
            acquired = resource_id not in self.native_leases
            if acquired:
                lease = resource_lease(self.root, resource_id)
                if lease is None:
                    raise ConflictError("video resource is active in another runtime")
                self.native_leases[resource_id] = lease
                self.native_lease_scopes[resource_id] = scope
            try:
                with self._db() as db:
                    existing = db.execute(
                        "SELECT data FROM resources WHERE id=?", (resource_id,)
                    ).fetchone()
                if existing:
                    item = json.loads(existing[0])
                    if item.get("retry_requires_reconciliation"):
                        raise ConflictError("video write requires reconciliation before retry")
                    if item.get("hidden") or item["parse_state"] in {"pending", "running"}:
                        raise ValidationError(
                            "video archive submission is already active or hidden"
                        )
                    # A completed resource cannot be overwritten by another native write.
                    if item["parse_state"] == "succeeded":
                        raise ConflictError(
                            "video resource is already committed; reuse the ingest job"
                        )
            except BaseException:
                if acquired:
                    self.native_leases.pop(resource_id).close()
                    self.native_lease_scopes.pop(resource_id, None)
                raise
            self.native_preparing.add(resource_id)
        try:
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.TemporaryDirectory(prefix=".native-", dir=parent) as work:
                staged = self.native_imports.stage(
                    uri,
                    scope,
                    Path(work),
                    max_bytes=self.max_bytes,
                    reserve_bytes=self.reserve_bytes,
                )
                size = staged.stat().st_size
                if size > self.max_bytes:
                    raise ValidationError("video exceeds the archive size limit")
                probe = subprocess.run(
                    [
                        resolve_executable("ffprobe"),
                        "-v",
                        "error",
                        "-protocol_whitelist",
                        "file,pipe",
                        "-show_entries",
                        "format=duration:stream=codec_type",
                        "-of",
                        "json",
                        str(staged),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=20,
                )
                facts = json.loads(probe.stdout)
                duration = float(facts["format"]["duration"])
                if not 0 < duration <= self.max_duration or not any(
                    stream.get("codec_type") == "video" for stream in facts["streams"]
                ):
                    raise ValidationError("invalid video duration or stream")
                with staged.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                item = self._new_resource(
                    filename,
                    size,
                    id=resource_id,
                    suffix=staged.suffix.lower(),
                    project=metadata.get("project", ""),
                    upload_state="uploaded",
                    parse_state="running",
                    preview_state="not_requested",
                    sprite_state="not_requested",
                    storyboard_mode=True,
                    duration=duration,
                    sha256=digest,
                    native_ingest=True,
                    source_app=metadata.get("source_app", ""),
                )
                with self.lock:
                    if self.archive_closed:
                        raise ValidationError("video resource service is closed")
                    destination = self._path(item, scope)
                    os.replace(staged, destination)
                    with self._db() as db:
                        db.execute(
                            "INSERT OR REPLACE INTO resources VALUES (?,?,?,?,?)",
                            (
                                resource_id,
                                self.owner_key(scope),
                                item["created"],
                                0,
                                json.dumps(item),
                            ),
                        )
        except BaseException:
            with self.lock:
                if acquired:
                    self.native_leases.pop(resource_id).close()
                    self.native_lease_scopes.pop(resource_id, None)
            raise
        finally:
            with self.native_condition:
                self.native_preparing.discard(resource_id)
                self.native_condition.notify_all()
        return destination.as_uri(), resource_id

    def complete_native(
        self, resource_id, scope, api, security, units=None, failed=False, *, error_code=None
    ):
        if resource_id is None:
            return
        with self.lock:
            item = self._owned(resource_id, scope)
            item["parse_state"] = "succeeded" if units and not failed else "failed"
            item["unit_ids"] = [unit.id for unit in units or []]
            item["error"] = public_video_error(error_code) if failed else None
            if failed or units is None:
                item["retry_requires_reconciliation"] = True
            self._save(item)
        if units and not failed:
            self.kick_native(scope, api, security)
        else:
            self.release_finished_leases()

    def kick_native(self, scope, api, security):
        """Drain this scope's durable archive work, independent of other users and Portal."""
        if not self.storyboard_mode:
            return
        api.check_write(scope, security)
        key = self.owner_key(scope)

        def run():
            released = False
            try:
                while not self.archive_closed:
                    with self.lock, self._db() as db:
                        version = self.native_scope_versions.get(key, 0)
                        rows = db.execute(
                            "SELECT data FROM resources WHERE owner=? AND hidden=0", (key,)
                        ).fetchall()
                    progress = False
                    waiting = False
                    for (raw,) in rows:
                        advanced, pending = self.process_archive(
                            json.loads(raw)["id"], scope, api, security,
                        )
                        progress = progress or advanced
                        waiting = waiting or pending
                    with self.lock:
                        if not progress:
                            if version != self.native_scope_versions.get(key, 0):
                                continue
                            if not waiting:
                                self.native_running_scopes.discard(key)
                                released = True
                                return
                    if waiting and not progress:
                        self.archive_stop.wait(1)
                        with self.lock:
                            if not self.archive_closed:
                                # Yield the sole archive worker to other scopes while parsing.
                                self.archive_executor.submit(run)
                                released = True
                        return
            finally:
                try:
                    self.release_finished_leases()
                finally:
                    if not released:
                        with self.lock:
                            self.native_running_scopes.discard(key)

        with self.lock:
            if self.archive_closed:
                return
            self.native_scope_versions[key] = self.native_scope_versions.get(key, 0) + 1
            if key in self.native_running_scopes:
                return
            self.native_running_scopes.add(key)
            try:
                self.archive_executor.submit(run)
            except BaseException:
                self.native_running_scopes.discard(key)
                raise
