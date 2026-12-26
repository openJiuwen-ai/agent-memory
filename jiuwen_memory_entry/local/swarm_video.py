# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Swarm Local video bindings and independent shared embedding admission."""

from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, dataclass, replace

from jiuwen_memory.api import (
    AgentMemoryError,
    LocalTokenStore,
    ValidationError,
    VideoAssemblyError,
    _document_index_probe,
    get_logger,
    open_instance_overlay,
)
from jiuwen_memory_adapter.jiuwenswarm.pipeline_profiles import (
    configure_video_pipeline,
    video_profile_conflict,
)
from jiuwen_memory_entry.local.discovery import _swarm_managed
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    Installation,
    _load_install,
    select_install,
)
from jiuwen_memory_entry.local.portal_agents import operator_binding
from jiuwen_memory_entry.portal.video_impl.document_embedding import (
    _REBUILD,
    SharedEmbedding,
    _embedding_defaults,
    _identity,
    _space,
    bind_embedding,
)
from jiuwen_memory_entry.portal.video_impl.video_models import VideoModels

logger = get_logger(__name__)


@dataclass(repr=False)
class SwarmVideo:
    memory: dict
    store: object
    embedding_defaults: dict | None
    install: Installation
    guard: SharedEmbedding | None
    degraded: bool = False

    def _matches_install(self, target):
        return bool(
            target and target.state == STATE_CONNECTED and target.host == "jiuwenswarm"
            and target.install_id == self.install.install_id
            and target.connector_id == self.install.connector_id
            and target.actor == self.install.actor and target.project == self.install.project
        )

    def authorize(self, service, security, operation):
        auth = security.auth
        if operation not in {"read", "write"} or auth.auth_method != "local_token":
            return False
        if auth.delegation_id:
            return False
        try:
            with closing(LocalTokenStore(service.token_db())) as tokens:
                owner = tokens.install_for_digest(auth.credential_id)
                principal = tokens.principal_for_install(owner) if owner else None
            if not principal or principal.revoked or principal.actor != auth.actor:
                return False
            binding = operator_binding(service.home, security, service.token_db())
            if binding is not None:
                return binding.install is None or self._matches_install(binding.install)
            if owner != self.install.install_id or auth.actor != self.install.actor:
                return False
            return self._matches_install(_load_install(service.home, owner))
        except (AgentMemoryError, OSError, ValueError):
            return False

    def validate_candidate(self, base):
        default = self.memory.get("normalizer", {}).get("default", "passthrough")
        if default == base.get("normalizer", {}).get("default", "passthrough"):
            return
        if not isinstance(default, dict) or default.get("target") != "routing":
            raise VideoAssemblyError("invalid video normalizer")

    def configure(self, home, scope, identity):
        root = home.data_dir / "videos"
        self.memory["globals"]["video_archive"] = {
            "root": str(root),
            "bindings": [{"scope": scope, "root": str(root / identity)}],
        }
        saved = VideoModels(self.store, lambda *_: False).startup()
        vision, asr = saved["vision"], saved["asr"]
        ready = bool(vision.get("model") and asr.get("model"))
        imports = home.data_dir / "video-imports" / identity
        imports.mkdir(mode=0o700, parents=True, exist_ok=True)
        values = {
            f"{prefix}_{field}": model[field]
            for prefix, model in (("video", vision), ("asr", asr))
            for field in ("base_url", "model", "api_key")
        } if ready else None
        configure_video_pipeline(
            self.memory, [{"scope": scope, "root": str(imports)}], values,
            asr_provider=asr.get("provider", "openai_transcription"),
        )


def _select(home):
    try:
        return select_install(home, "jiuwenswarm")
    except ValidationError:
        logger.warning(
            "Local video skipped: multiple Swarm installations require explicit video bindings"
        )
        return None


def prepare_video(home, memory: dict) -> SwarmVideo | None:
    """Resolve shared dependencies first. Only video plugins live in the candidate."""
    if not _swarm_managed(home):
        return None
    conflict = video_profile_conflict(memory)
    if conflict or "video_archive" in memory.get("globals", {}):
        if (home.data_dir / "embedding-space.db").exists():
            bind_embedding(home.data_dir, memory, _embedding_defaults(memory), None)
        logger.warning("Local video skipped: explicit %s", conflict or "video_archive")
        return None
    install = _select(home)
    if install is None or not install.actor.user:
        if (home.data_dir / "embedding-space.db").exists():
            bind_embedding(home.data_dir, memory, _embedding_defaults(memory), None)
        return None
    scope = asdict(replace(
        install.actor, space=install.actor.space or install.project,
        agent=install.actor.agent or "main_agent",
    ))
    identity = _identity([install.install_id, install.connector_id, install.project, scope])
    defaults = _embedding_defaults(memory)
    database = home.data_dir / "video-models.db"
    legacy = None
    try:
        if database.exists() and not (home.data_dir / "embedding-space.db").exists():
            prior = open_instance_overlay(database, instance_id=_identity(scope)[:24])
            legacy = prior.read().values.get("embedding")
        store = open_instance_overlay(database, instance_id=identity)
        store.read()
    except Exception as exc:
        # A broken video credential backend must not prevent text startup.
        # Keep embedding identity checks outside this optional boundary.
        bind_embedding(home.data_dir, memory, defaults, None)
        raise VideoAssemblyError(
            "video-models.db unavailable; restore the database and its key from backup"
        ) from exc
    # Old preview builds keyed credentials by scope alone. Never transfer those keys
    # to an unverified installation or assume its index used the service defaults.
    if legacy and _space(legacy) != _space(defaults):
        probe = _document_index_probe(memory)
        if probe and probe[1]():
            raise ValidationError(_REBUILD)
    guard = bind_embedding(home.data_dir, memory, defaults, store)
    video = SwarmVideo(deepcopy(memory), store, defaults if guard else None, install, guard)
    try:
        # Existing media bindings are scoped separately from private model credentials.
        video.configure(home, scope, _identity(scope)[:24])
    except Exception as exc:
        logger.warning("Local video unavailable at configuration (%s)", type(exc).__name__)
        video.degraded = True
    return video
