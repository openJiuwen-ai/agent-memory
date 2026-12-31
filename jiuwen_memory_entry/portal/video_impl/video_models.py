"""Host-injected persistent video model settings; credentials use the existing store."""

from threading import RLock
from urllib.parse import urlsplit

from jiuwen_memory.api import ValidationError

from .embedding_settings import validate_embedding


class VideoModels:
    def __init__(
        self, store, authorize, *, embedding_defaults=None, model_updates=None,
        embedding_guard=None, recovery=False, require_pair=False,
    ):
        self.embedding_guard = embedding_guard
        self.embedding_rejected = bool(embedding_guard and embedding_guard.rejected)
        self.recovery = recovery
        self.require_pair = require_pair
        self.lock = RLock()
        self.model_updates = model_updates
        self.store = store
        self.authorize = authorize
        self.credentials = store.credential_store()
        self.embedding_defaults = embedding_defaults
        initial = store.read().values
        self._applied_video = {name: initial.get(name, {}) for name in ("vision", "asr")}
        self._applied_embedding = initial.get("embedding", embedding_defaults)
        if self.model_updates is not None:
            self.model_updates.configure_enabled(self._runtime_values(initial))

    def _runtime_values(self, values):
        # Swarm Local starts with a dormant route. Never enable an absent client.
        if not self.require_pair:
            return values
        result = dict(values)
        for name in ("vision", "asr"):
            item = values.get(name, {})
            if not item.get("model") or not item.get("base_url"):
                result[name] = {"enabled": False}
        return result

    def _items(self, values):
        result = {name: values.get(name, {}) for name in ("vision", "asr")}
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
            item.pop("host_default", None)
            reference = item.pop("key_ref", None)
            item["api_key"] = self.credentials.get(reference) if reference else ""
            result[name] = item
        return result

    def startup(self):
        return self._materialize(self.store.read().values)

    def read(self, security):
        self._check(security, "read")
        snapshot = self.store.read()
        video_restart = self.recovery or self._video_requires_restart(snapshot.values)
        embedding_restart = (
            snapshot.values.get("embedding", self.embedding_defaults) != self._applied_embedding
        )
        return {
            "available": True,
            "version": snapshot.version,
            "requires_restart": video_restart or embedding_restart,
            **({"recovery": self.recovery, "embedding_rejected": self.embedding_rejected}
               if self.embedding_guard or self.recovery else {}),
            "video_requires_restart": video_restart,
            "embedding_requires_restart": embedding_restart,
            "hashing_available": self.embedding_guard is not None,
            "video_hot_update": (
                self.model_updates is not None and bool(self.model_updates.available)
            ),
            "models": {
                name: {
                    "model": item.get("model", ""),
                    "base_url": item.get("base_url", ""),
                    "key_configured": bool(item.get("key_ref") or item.get("key_configured")),
                    "no_auth": item.get("no_auth", False),
                    **({"enabled": item.get("enabled", True)} if name != "embedding" else {}),
                    **({"provider": item.get("provider", "openai_transcription")}
                       if name == "asr" else {}),
                    **({"provider": item.get("provider", "openai")}
                       if name == "vision" else {}),
                    **({key: item[key] for key in ("provider", "local_path", "dimension")}
                       if name == "embedding" else {}),
                }
                for name, item in self._items(snapshot.values).items()
            },
        }

    def _video_requires_restart(self, values):
        def runtime_fields(slot):
            return {key: value for key, value in slot.items() if key != "host_default"}

        return any(
            runtime_fields(values.get(name, {})) != runtime_fields(self._applied_video[name])
            for name in ("vision", "asr")
        )

    def save(self, body, security):
        with self.lock:
            return self._save(body, security)

    def update_host_defaults(self, models, security):
        """Apply changed host slots while preserving individual Portal overrides."""
        self._check(security, "write")
        if not isinstance(models, dict) or not models.keys() <= {"vision", "asr"}:
            raise ValidationError("invalid host media slots")
        with self.lock:
            snapshot = self.store.read()
            changes = {}
            for name, item in models.items():
                current = snapshot.values.get(name, {})
                if current and not current.get("host_default"):
                    continue
                if not isinstance(item, dict):
                    raise ValidationError("invalid host media settings")
                if set(item) == {"enabled"}:
                    if not isinstance(item["enabled"], bool):
                        raise ValidationError("enabled must be a boolean")
                    if current.get("enabled", True) != item["enabled"]:
                        changes[name] = item
                    continue
                item = dict(item)
                item.setdefault("api_key", "")
                for field in ("model", "base_url", "api_key"):
                    if isinstance(item.get(field), str):
                        item[field] = item[field].strip()
                if not isinstance(item["api_key"], str):
                    raise ValidationError("invalid host media API key")
                reference = current.get("key_ref")
                fields_changed = any(
                    current.get(key) != value for key, value in item.items() if key != "api_key"
                )
                # Blank keys reuse credentials on the same endpoint, just like _save.
                key_changed = (
                    not item.get("no_auth") and bool(item["api_key"])
                    and (not reference or self.credentials.get(reference) != item["api_key"])
                )
                if not current or fields_changed or key_changed:
                    changes[name] = item
            if changes:
                self._save({"version": snapshot.version, "models": changes}, security, host=True)

    def _save(self, body, security, *, host=False):
        self._check(security, "write")
        if not isinstance(body, dict) or set(body) != {"version", "models"}:
            raise ValidationError("invalid video model settings")
        if not isinstance(body["version"], int) or isinstance(body["version"], bool):
            raise ValidationError("invalid video model settings")
        if not isinstance(body["models"], dict):
            raise ValidationError("invalid video model settings")
        names = set(body["models"])
        allowed = [{"vision"}, {"asr"}, {"vision", "asr"}]
        if self.embedding_defaults is not None:
            allowed += [{"embedding"}, {"vision", "asr", "embedding"}]
        if names not in allowed:
            raise ValidationError("save vision, asr or embedding settings")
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
                if name == "vision" and isinstance(item, dict):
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
                    local = validate_embedding(
                        item, self.embedding_defaults,
                        allow_hashing=self.embedding_guard is not None,
                    )
                    if local is not None:
                        values[name] = local
                        continue
                    extra = {key: item[key] for key in ("provider", "local_path", "dimension")}
                    item = {key: value for key, value in item.items() if key not in extra}
                else:
                    extra = {"provider": asr_provider if name == "asr" else vision_provider,
                             "enabled": enabled}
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
                        raise ValidationError("DashScope ASR requires /api/v1 URL and an API key")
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
            for name in names & {"vision", "asr"}:
                if host:
                    values[name]["host_default"] = True
                else:
                    values[name].pop("host_default", None)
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
                partial_flags = not video_complete and (self.require_pair or switches_requested)
                if toggles_only or partial_flags:
                    publication = self.model_updates.prepare_enabled(self._runtime_values(values))
                    applying_models = self.require_pair and not video_complete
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
