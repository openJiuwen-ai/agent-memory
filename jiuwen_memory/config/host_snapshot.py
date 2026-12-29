# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed host snapshots with a single configuration writer and no user overlay."""
from __future__ import annotations

import json
import logging
import math
import os
import re
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import KW_ONLY, InitVar, dataclass
from dataclasses import field as dataclass_field
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock

from jiuwen_memory.common._support import as_bool, fits_finite_float
from jiuwen_memory.common.errors import AgentMemoryError, ValidationError
from jiuwen_memory.common.log.base import set_host_log_level
from jiuwen_memory.common.security.protection.rate_limit import RateLimiter, RateLimitProducer
from jiuwen_memory.common.security.protection.workload_guard import WorkloadGuard
from jiuwen_memory.config.binding import valid_model_url
from jiuwen_memory.config.context import AssemblyContext
from jiuwen_memory.config.host_schema import HOST_CONFIG_SCHEMA, snapshot_fields
from jiuwen_memory.config.model_credentials import ModelCredentials
from jiuwen_memory.config.overlay_store import OverlaySnapshot


class StaleRevision(ValueError):
    pass


class EmbedderChange(ValueError):
    def __init__(self):
        super().__init__("EMBEDDER_MODEL_CHANGE_REQUIRES_REINDEX")


_RETRIEVAL = {
    "recall_max", "rerank_max", "over_fetch_factor", "over_fetch_floor",
    "memory_types", "min_score",
}


def _positive_integer(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _identity(config, deployment):
    model = config.get("embedder")
    if not model:
        return deployment
    return dict(provider=model.get("provider", model["target"]), model=model["model"],
                dimension=model["dimension"])


def _saved_identity(saved, good):
    # A legacy LKG cannot tell us which deployment defaults built the index.
    if "last_known_good_embedder" not in saved:
        return _identity(good["desired_config"], None) if good else None
    identity = saved["last_known_good_embedder"]
    if identity is None:
        return None
    if not isinstance(identity, dict) or set(identity) != {"provider", "model", "dimension"}:
        raise ValueError("invalid vector identity")
    if not _positive_integer(identity["dimension"]):
        raise ValueError("invalid vector dimension")
    for key in ("provider", "model"):
        if not isinstance(identity[key], str) or not identity[key].strip():
            raise ValueError("invalid vector identity")
    return identity


def _validate_model(name, model):
    if not isinstance(model, dict) or not isinstance(model.get("enabled"), bool):
        raise ValueError("invalid model configuration")
    if not model["enabled"]:
        if name == "embedder":
            raise EmbedderChange
        return
    required = ("target", "model", "base_url", "api_key")
    if not all(isinstance(model.get(k), str) and model[k].strip() for k in required):
        raise ValueError("incomplete model connection")
    if not valid_model_url(model["base_url"]):
        raise ValueError(f"invalid {name} address")
    if name == "llm":
        return
    if model["target"] != "openai" or not _positive_integer(model.get("dimension")):
        raise ValueError("invalid embedder")
    provider = model.get("provider", model["target"])
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("invalid embedder provider")


def _valid_field(key, field, value):
    kind = field["type"]
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "string":
        return isinstance(value, str) and value in field["enum"]
    if kind == "array":
        item = field["items"]
        return isinstance(value, list) and all(
            isinstance(entry, str) and len(entry) >= item["minLength"]
            and re.search(item["pattern"], entry)
            for entry in value
        )
    if kind == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            return False
    elif kind != "number":
        return False
    if (kind == "number" or key == "capacity") and not fits_finite_float(value):
        return False
    return (field.get("minimum", -math.inf) <= value <= field.get("maximum", math.inf)
            and value > field.get("exclusiveMinimum", -math.inf))


def deployment_defaults(globals_, retriever, native_globals, schema=None):
    """Validate effective retrieval settings before the native builders coerce them."""
    defaults = {"rerank_enabled": native_globals["rerank_enabled"]}
    fields = (HOST_CONFIG_SCHEMA if schema is None else schema)["properties"]
    for key in ("auto_extract", "rerank_enabled"):
        if key in globals_:
            globals_[key] = as_bool(globals_[key], default=fields[key]["default"])
            defaults[key] = globals_[key]
    for key in _RETRIEVAL:
        if key not in retriever and key not in native_globals:
            continue
        value = retriever.get(key, native_globals.get(key))
        if not _valid_field(key, fields[key], value):
            raise ValidationError(f"invalid deployment retrieval field: {key}")
        # The native retriever already owns its numeric defaults.
        if key == "memory_types":
            defaults[key] = value
    return defaults


def _validate_config(config, fields):
    if not isinstance(config, dict) or config.keys() - fields.keys():
        raise ValueError("invalid memory configuration")
    for key, value in config.items():
        field = fields[key]
        if "binding" in field:
            _validate_model(key, value)
        elif not _valid_field(key, field, value):
            raise ValueError(f"invalid memory field: {key}")


def _validate_revision(revision, digest):
    if not _positive_integer(revision):
        raise ValueError("invalid release revision")
    if not isinstance(digest, str) or not digest.strip():
        raise ValueError("missing snapshot hash")


def _validate_saved_release(release, fields):
    if not isinstance(release, dict):
        raise ValueError("invalid release")
    _validate_revision(release.get("release_revision"), release.get("snapshot_hash"))
    _validate_config(release.get("desired_config"), fields)


def _no_index():
    return False


@dataclass(eq=False, repr=False)
class HostSnapshots:
    """Serialize host publications and admission, never hold the lock during a request."""

    host_managed = True
    directory: InitVar[str | Path]
    name: str
    uid: str
    build: Callable
    _: KW_ONLY
    index_probe: Callable[[], bool | None] = _no_index
    base_embedder: dict | None = None
    pvc: bool = True
    schema: dict = dataclass_field(default_factory=lambda: HOST_CONFIG_SCHEMA)

    def __post_init__(self, directory):
        self.lock = RLock()
        self.server = self.source = self.service = self.boot = None
        self.deployment_defaults = {}
        self.stopping = False
        self.applied = 0
        self.startup_failed = False
        self.guard: WorkloadGuard | None = None
        self._deployment_limiter = self.active_limiter = self.limiter = None
        handled = _RETRIEVAL | {
            "llm", "auto_extract", "log_level", "max_concurrent", "capacity", "refill_per_sec",
        }
        self._fields = dict(snapshot_fields(schema=self.schema))
        missing = {k for k, spec in self._fields.items() if spec["apply"] == "hot"} - handled
        if missing:
            raise ValueError(f"missing hot configuration handlers: {sorted(missing)}")
        self.desired = self.good = None
        self.embedder = self.base_embedder
        if not self.pvc:
            return
        directory = Path(directory)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Kubelet reapplies fsGroup on PVC remount, including private credential files.
        directory.chmod(0o700)
        self.path = directory / "snapshot"
        # ModelCredentials uses this DB for key initialization locking and path-bound scope.
        database = directory / "host.db"
        for file in (database, database.with_suffix(".model-key"), self.path):
            if file.is_file() and not file.is_symlink():
                file.chmod(0o600)
        self.credentials = ModelCredentials(database, self.name)
        if self.path.is_file():
            self._load()

    @staticmethod
    def read():
        """A managed host supplies complete snapshots without local overrides."""
        return OverlaySnapshot(0, {})

    def bind(self, service, source):
        self.service, self.source = service, source
        self.source.stopping = self.stopping

    def retrieval_params(self):
        """Read typed overrides from the request or job's pinned configuration."""
        params = {}
        for key in _RETRIEVAL:
            raw = self.source.fetch("host." + key)
            if raw is not None:
                params[key] = json.loads(raw)
        return params

    def bind_deployment_guard(self, guard: WorkloadGuard) -> None:
        self.guard = guard
        self.deployment_defaults["max_concurrent"] = guard.max_concurrent

    def bind_deployment_limiter(self, limiter: RateLimiter) -> None:
        self._deployment_limiter = self.active_limiter = limiter
        defaults = limiter.bucket_defaults()
        self.limiter = limiter if defaults is not None else None
        if defaults is not None:
            self.deployment_defaults.update(defaults)

    def _limiter_for(self, config):
        deployed = self._deployment_limiter
        if deployed is self.limiter or not {"capacity", "refill_per_sec"}.intersection(config):
            return deployed
        if not deployed.allows_bucket_override():
            raise ValidationError("deployed rate limiter does not support bucket overrides")
        if self.limiter is None:
            self.limiter = RateLimitProducer.build("token_bucket", {}, ctx=AssemblyContext())
        return self.limiter

    def _load(self):
        try:
            raw = self.credentials.crypto.decrypt(
                self.path.read_bytes(), context=self.credentials.context("snapshot")
            )
            saved = json.loads(raw)
            if not isinstance(saved, dict):
                raise ValueError("invalid snapshot")
            # A legacy single snapshot was not necessarily assembled successfully.
            desired = saved.get("desired", saved)
            _validate_saved_release(desired, self._fields)
            good = saved.get("last_known_good")
            if good is not None:
                _validate_saved_release(good, self._fields)
                if good["release_revision"] > desired["release_revision"]:
                    raise ValueError("invalid snapshot order")
            # First startup can fail after adopting an existing index, before any LKG.
            identity = _saved_identity(saved, good)
        except (OSError, AgentMemoryError, ValueError, TypeError, RecursionError) as exc:
            # A damaged snapshot cannot attest to the deployment that built the index.
            self.embedder = None
            # Leave the control plane available. Never log input, credentials or error details.
            logging.getLogger(__name__).warning(
                "Ignoring unreadable snapshot (%s)", type(exc).__name__,
            )
            return
        self.desired, self.good, self.embedder = desired, good, identity

    def _persist(self, desired, good):
        embedder = self.embedder
        if good is desired:
            embedder = _identity(good["desired_config"], self.base_embedder)
        if self.pvc:
            # Keep the resolved identity outside the wire snapshots and their hashes.
            raw = json.dumps({
                "desired": desired, "last_known_good": good, "last_known_good_embedder": embedder,
            }).encode()
            data = self.credentials.crypto.encrypt(
                raw, context=self.credentials.context("snapshot")
            )
            # NamedTemporaryFile creates a private file on the same volume as the snapshot.
            temp = NamedTemporaryFile(dir=self.path.parent, suffix=".tmp", delete=False)
            try:
                with temp:
                    temp.write(data)
                    temp.flush()
                    os.fsync(temp.fileno())
                os.replace(temp.name, self.path)
            except BaseException:
                Path(temp.name).unlink(missing_ok=True)
                raise
            self.good = good
        self.desired, self.embedder = desired, embedder

    @contextmanager
    def _publication(self):
        """Share one cleanup list across publication and any startup fallback."""
        retired = []
        try:
            with self.lock:
                yield retired
        finally:
            for model in retired:
                self.source.dispose(model)

    def restore_last_good(self) -> bool:
        """Report activation only to the caller that actually started the server."""
        with self._publication() as retired:
            return self._restore_last_good(retired)

    def _restore_last_good(self, retired) -> bool:
        if self.stopping or self.server is not None or not self.good:
            return False
        fallback = dict(self.good["desired_config"])
        self._check_vector_space(fallback)
        desired = self.desired["desired_config"]
        # Deployment defaults are only known after assembly. Compare the wire settings here.
        startup = self._settings(fallback, "restart_required")
        if not self.startup_failed and startup != self._settings(desired, "restart_required"):
            # Desired is a complete snapshot. Omitted hot fields must reset to defaults.
            config = startup | self._settings(desired, "hot")
            try:
                self._activate(config, lambda: None, retired)
            except Exception:
                self.startup_failed = True
        if not self.server:
            if not desired.get("llm", {}).get("enabled", True):
                fallback["llm"] = {"enabled": False}
            self._activate(fallback, lambda: None, retired)
        self.applied = self.good["release_revision"]
        return True

    @property
    def accepted(self):
        return self.desired["release_revision"] if self.desired else 0

    def _default(self, key):
        return self._fields[key]["default"]

    def _settings(self, config, apply):
        return {k: v for k, v in config.items() if self._fields[k]["apply"] == apply}

    def _restart_fields(self, config):
        fields = []
        for key, spec in self._fields.items():
            if spec["apply"] != "restart_required":
                continue
            default = self.deployment_defaults.get(key, spec.get("default"))
            old, new = self.boot.get(key, default), config.get(key, default)
            if spec.get("binding") == "embedding_template" and old and new:
                # Vector identity is pinned. Report connection changes without values.
                fields.extend(f"{key}.{k}" for k in ("base_url", "api_key") if old[k] != new[k])
            elif old != new:
                fields.append(key)
        return fields

    def status(self):
        with self.lock:
            report = self._status_locked()
        report["has_existing_vector_index"] = self.index_probe()
        return report

    def _status_locked(self):
        restart = []
        state = "waiting"
        if self.server:
            restart = self._restart_fields(self.desired["desired_config"])
            state = "synced" if self.accepted == self.applied else "apply_failed"
            if restart:
                state = "restart_required"
        if self.startup_failed:
            state = "apply_failed"
        embedder = self.embedder
        return dict(
            pod_name=self.name, pod_uid=self.uid, schema_hash=self.schema["schema_hash"],
            accepted_release_revision=self.accepted, applied_release_revision=self.applied,
            apply_state="stopping" if self.stopping else state,
            restart_required_fields=restart,
            embedder=dict(embedder) if embedder else None,
            uses_deployment_embedder=embedder is not None and embedder == self.base_embedder,
            in_flight_requests=self.guard.active if self.server else 0,
            active_background_tasks=self.source.tasks if self.server else 0,
        )

    def _activate(self, config, persist, retired=None):
        initial = self.server is None
        server = self.build(self, config) if initial else self.server
        # Assembly resolves the deployment defaults. Keep the wire snapshot unchanged.
        effective = self.deployment_defaults | config
        try:
            limiter = self._limiter_for(config)
            limit = effective["max_concurrent"]
            if initial:
                # The deployed guard must support managed budgets before publication.
                self.guard.reconfigure(limit)
            model = effective.get("llm")
            values = {
                "host." + key: json.dumps(effective[key]) for key in _RETRIEVAL if key in effective
            }
            auto_extract = effective.get("auto_extract", self._default("auto_extract"))
            values["host.auto_extract"] = json.dumps(auto_extract)
            values["host.llm_enabled"] = json.dumps(not model or model["enabled"])
            values["host.extractor.active"] = "llm" if model and model["enabled"] else "deployment"
            # The running embedder keeps its entire endpoint until the next assembly.
            embedder = (config if initial else self.boot).get("embedder")
            if embedder:
                for key in ("model", "base_url", "api_key"):
                    values["embedder." + key] = embedder[key]
            if initial:
                # Finish startup before replacing the previous LKG.
                self.service.publish_host(model, values, lambda: None, retired=retired)
                server.start()
                persist()
            else:
                self.service.publish_host(model, values, persist, retired=retired)
        except Exception:
            if initial:
                server.close(wait=True)
            raise
        if not initial:
            self.guard.reconfigure(limit)
        if limiter is self.limiter:
            limiter.reconfigure(
                effective.get("capacity", self._default("capacity")),
                effective.get("refill_per_sec", self._default("refill_per_sec")),
            )
        self.active_limiter = limiter
        set_host_log_level(effective.get("log_level"))
        if initial:
            self.boot = self._settings(config, "restart_required")
            self.server = server

    def _check_vector_space(self, config):
        candidate = _identity(config, self.base_embedder)
        if candidate is None:
            raise EmbedderChange
        if candidate == self.embedder:
            return
        # First adoption may choose a new space only before an index exists.
        if self.server or self.good or self.index_probe() is not False:
            raise EmbedderChange

    def apply_host_snapshot(
        self, release_revision, snapshot_hash, desired_config, pod_uid=None,
        *, on_activation: Callable[[dict], None] | None = None,
    ):
        _validate_revision(release_revision, snapshot_hash)
        with self._publication() as retired:
            waiting = self.server is None
            self._apply(release_revision, snapshot_hash, desired_config, pod_uid, retired)
            activated = waiting and self.server is not None
            report = self._status_locked()
        if activated and on_activation:
            on_activation(report)
        report["has_existing_vector_index"] = self.index_probe()
        return report

    def _apply(self, release_revision, snapshot_hash, desired_config, pod_uid, retired):
        if self.stopping or pod_uid not in (None, self.uid) or release_revision < self.accepted:
            raise StaleRevision
        same = self.desired and snapshot_hash == self.desired["snapshot_hash"]
        # JSON distinguishes booleans from numbers even though Python compares them equal.
        if same and json.dumps(self.desired["desired_config"], sort_keys=True) != json.dumps(
            desired_config, sort_keys=True,
        ):
            raise StaleRevision
        if self.desired and release_revision == self.accepted:
            if not same:
                raise StaleRevision
            if self.server:
                return

        desired_config = deepcopy(desired_config)
        _validate_config(desired_config, self._fields)
        self._check_vector_space(desired_config)
        desired = dict(release_revision=release_revision, snapshot_hash=snapshot_hash,
                       desired_config=desired_config)
        if same and self.server:
            # Only a complete, successful assembly can advance the known-good version.
            complete = self.applied == self.accepted
            self._persist(desired, desired if complete else self.good)
            if complete:
                self.applied = release_revision
            return

        restart = self._restart_fields(desired_config) if self.server else []
        good = self.good if restart else desired

        def persist():
            self._persist(desired, good)

        try:
            self._activate(desired_config, persist, retired)
        except ValidationError:
            raise
        except Exception:
            if self.server:
                # The rejected update never replaced the accepted snapshot.
                raise
            self.startup_failed = True
            self._persist(desired, self.good)
            if not self.good:
                raise
            self._restore_last_good(retired)
            return

        self.startup_failed = False
        if not restart:
            self.applied = release_revision

    @contextmanager
    def request(self):
        with ExitStack() as stack:
            with self.lock:
                admitted = self.server is not None and not self.stopping and self.guard.acquire()
                if admitted:
                    stack.callback(self.guard.release)
                    stack.enter_context(self.source.pin())
            yield admitted

    def stop_admission(self):
        """Signal handler path. Never wait on a worker that could be inside apply."""
        self.stopping = True
        if self.source:
            self.source.stopping = True

    def drain(self):
        with self.lock:
            self.stop_admission()
        if self.server:
            self.guard.drain()
            with self.source.drained:
                self.source.drained.wait_for(lambda: not self.source.tasks)
