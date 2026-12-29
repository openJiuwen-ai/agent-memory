"""Host-injected persistent video model settings; credentials use the existing store."""

from threading import RLock
from urllib.parse import urlsplit

from jiuwen_memory.api import ValidationError

from .embedding_settings import validate_embedding


class VideoModels:
    def __init__(
        self, store, authorize, *, embedding_defaults=None, model_updates=None,
        embedding_guard=None, recovery=False,
    ):
        self.embedding_guard = embedding_guard
        self.embedding_rejected = bool(embedding_guard and embedding_guard.rejected)
        self.recovery = recovery
        self.lock = RLock()
        self.model_updates = model_updates
        self.store = store
        self.authorize = authorize
        self.credentials = store.credential_store()
        self.embedding_defaults = embedding_defaults
        initial = store.read().values
        self._applied_video = {name: initial.get(name, {}) for name in ("vision", "asr")}
        self._applied_embedding = initial.get("embedding", embedding_defaults)
        self._applied_image = initial.get("image", {})
        if self.model_updates is not None:
            self.model_updates.configure_enabled(initial)

    def _items(self, values):
        result = {name: values.get(name, {}) for name in ("vision", "asr", "image")}
        if self.embedding_defaults is not None:
            if self.embedding_rejected:
                result["embedding"] = self.embedding_defaults
            else:
                result["embedding"] = values.get("embedding", self.embedding_defaults)
        return result

    def _check(self, security, operation):
        from jiuwen_memory.api import PermissionDeniedError

        if self.authorize(security, operation) is not True:
            raise PermissionDeniedError(message="video model configuration access denied")

    def _materialize(self, values):
        """Trusted composition root only; never return this object to a browser."""
        result = {}
        for name, value in self._items(values).items():
            item = dict(value)
            reference = item.pop("key_ref", None)
            item["api_key"] = self.credentials.get(reference) if reference else ""
            result[name] = item
        return result

    def startup(self):
        return self._materialize(self.store.read().values)

    def read(self, security):
        self._check(security, "read")
        snapshot = self.store.read()
        return {
            "available": True,
            "version": snapshot.version,
            "requires_restart": self.recovery or self._restart_state(snapshot.values),
            **({"recovery": self.recovery, "embedding_rejected": self.embedding_rejected}
               if self.embedding_guard or self.recovery else {}),
            "image_requires_restart": snapshot.values.get("image", {}) != self._applied_image,
            "video_requires_restart": self.recovery or any(
                snapshot.values.get(name, {}) != self._applied_video[name]
                for name in ("vision", "asr")
            ),
            "embedding_requires_restart": (
                snapshot.values.get("embedding", self.embedding_defaults) != self._applied_embedding
            ),
            "video_hot_update": (
                self.model_updates is not None and bool(self.model_updates.available)
            ),
            "models": {
                name: {
                    "model": item.get("model", ""),
                    "base_url": item.get("base_url", ""),
                    "key_configured": bool(item.get("key_ref") or item.get("key_configured")),
                    "no_auth": item.get("no_auth", False),
                    **(
                        {"enabled": item.get("enabled", True)}
                        if name not in {"embedding", "image"}
                        else {}
                    ),
                    **(
                        {"provider": item.get("provider", "openai_transcription")}
                        if name == "asr"
                        else {}
                    ),
                    **(
                        {"provider": item.get("provider", "openai")}
                        if name in {"vision", "image"}
                        else {}
                    ),
                    **(
                        {key: item[key] for key in ("provider", "local_path", "dimension")}
                        if name == "embedding"
                        else {}
                    ),
                }
                for name, item in self._items(snapshot.values).items()
            },
        }

    def _restart_state(self, values):
        return (
            any(values.get(name, {}) != self._applied_video[name] for name in ("vision", "asr"))
            or values.get("embedding", self.embedding_defaults) != self._applied_embedding
            or values.get("image", {}) != self._applied_image
        )

    def save(self, body, security):
        with self.lock:
            return self._save(body, security)

    def _save(self, body, security):
        self._check(security, "write")
        if not isinstance(body, dict) or set(body) != {"version", "models"}:
            raise ValidationError("invalid video model settings")
        if not isinstance(body["version"], int) or isinstance(body["version"], bool):
            raise ValidationError("invalid video model settings")
        if not isinstance(body["models"], dict):
            raise ValidationError("invalid video model settings")
        names = set(body["models"])
        if not names or not names <= {
            "vision",
            "asr",
            "image",
            *(["embedding"] if self.embedding_defaults is not None else []),
        }:
            raise ValidationError("save image, vision, asr or embedding settings")
        snapshot = self.store.read()
        values = dict(snapshot.values)
        prepared = []
        publication = None
        applying_models = False
        try:
            for name, item in body["models"].items():
                enabled = snapshot.values.get(name, {}).get("enabled", True)
                if name in {"vision", "asr"} and isinstance(item, dict):
                    item = dict(item)
                    enabled_update = "enabled" in item
                    if enabled_update and self.model_updates is None:
                        raise ValidationError("runtime model toggles are not available")
                    enabled = item.pop("enabled", enabled)
                    if not isinstance(enabled, bool):
                        raise ValidationError("enabled must be a boolean")
                    if not item and enabled_update:
                        old = snapshot.values.get(name, {})
                        if self.model_updates is None:
                            raise ValidationError("runtime model toggles are not available")
                        if enabled and not (old.get("model") and old.get("base_url")):
                            raise ValidationError("configure the model before enabling it")
                        values[name] = {**old, "enabled": enabled}
                        continue
                vision_provider = None
                if name in {"vision", "image"} and isinstance(item, dict):
                    item = dict(item)
                    vision_provider = item.pop("provider", "openai")
                    if vision_provider not in ("openai", "token_plan"):
                        raise ValidationError("unsupported video model provider")
                asr_provider = None
                if name == "asr" and isinstance(item, dict):
                    item = dict(item)
                    asr_provider = item.pop("provider", "openai_transcription")
                    if asr_provider not in ("openai_transcription", "token_plan"):
                        raise ValidationError("unsupported ASR provider")
                if name == "embedding":
                    local = validate_embedding(item, self.embedding_defaults)
                    if local is not None:
                        values[name] = local
                        continue
                    extra = {key: item[key] for key in ("provider", "local_path", "dimension")}
                    item = {key: value for key, value in item.items() if key not in extra}
                else:
                    extra = {"provider": asr_provider if name == "asr" else vision_provider}
                    if name != "image":
                        extra["enabled"] = enabled
                if (
                    not isinstance(item, dict)
                    or set(item)
                    != {
                        "base_url",
                        "model",
                        "api_key",
                        "no_auth",
                    }
                    or any(
                        not isinstance(item[key], str) for key in ("base_url", "model", "api_key")
                    )
                ):
                    raise ValidationError("invalid video model fields")
                url = item["base_url"].strip()
                try:
                    parsed = urlsplit(url)
                    valid = parsed.scheme in {"http", "https"} and parsed.hostname
                    valid = (
                        valid
                        and not any(
                            (
                                parsed.username,
                                parsed.password,
                                parsed.query,
                                parsed.fragment,
                            )
                        )
                        and parsed.port != 0
                    )
                except ValueError:
                    valid = False
                if not valid or any(ord(char) < 32 for char in url):
                    raise ValidationError(
                        "URL must be http(s), without credentials, query or fragment"
                    )
                model = item["model"].strip()
                if asr_provider == "token_plan":
                    full = "/api/v1/services/aigc/multimodal-generation/generation"
                    if not url.rstrip("/").endswith(("/api/v1", full)) or item["no_auth"]:
                        raise ValidationError("Token Plan ASR requires /api/v1 URL and an API key")
                if not model or len(model) > 256 or any(ord(char) < 32 for char in model):
                    raise ValidationError("a valid video model name is required")
                if not isinstance(item["no_auth"], bool):
                    raise ValidationError("no_auth must be a boolean")
                old = snapshot.values.get(name, {})
                reference = None
                if not item["no_auth"]:
                    if item["api_key"].strip():
                        reference = self.credentials.put(item["api_key"].strip())
                        prepared.append(reference)
                    elif url == old.get("base_url") and old.get("key_ref"):
                        reference = old["key_ref"]
                    else:
                        raise ValidationError("enter an API key or select no authentication")
                values[name] = {
                    **extra,
                    "base_url": url,
                    "model": model,
                    "key_ref": reference,
                    "no_auth": item["no_auth"],
                }
            if "embedding" in names and self.embedding_guard is not None:
                self.embedding_guard.validate(values["embedding"])
            video_changed = bool(names & {"vision", "asr"})
            video_complete = all(
                values.get(name, {}).get("base_url") and values.get(name, {}).get("model")
                for name in ("vision", "asr")
            )
            if self.model_updates is not None and video_changed:
                toggles_only = all(set(item) == {"enabled"} for item in body["models"].values())
                switches_requested = any("enabled" in item for name, item in body["models"].items()
                                         if name in {"vision", "asr"})
                if toggles_only or (not video_complete and switches_requested):
                    publication = self.model_updates.prepare_enabled(values)
                elif video_complete:
                    publication = self.model_updates.prepare(
                        self._materialize(values), allow_deferred=True,
                    )
                    applying_models = publication is not None
            self.store.commit(body["version"], values)
            if "embedding" in names:
                self.embedding_rejected = False
            if publication is not None:
                publication.publish()
                if applying_models:
                    self._applied_video = {name: values.get(name, {}) for name in ("vision", "asr")}
                else:
                    for name in names & {"vision", "asr"}:
                        self._applied_video[name] = {
                            **self._applied_video[name],
                            "enabled": values[name].get("enabled", True),
                        }
                publication = None
        except Exception:
            if publication is not None:
                publication.close()
            live = {item.get("key_ref") for item in self.store.read().values.values()}
            for reference in prepared:
                if reference not in live:
                    self.credentials.discard(reference)
            raise
        return self.read(security)
