# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Store the Swarm default LLM in service.yaml with an encrypted credential reference."""

from jiuwen_memory.api import get_logger, open_file_overlay
from jiuwen_memory_entry.core.config_loader import load_layer
from jiuwen_memory_entry.local.discovery import is_dedicated_swarm_home
from jiuwen_memory_entry.local.install import _settings, _settings_lock, _write_settings

logger = get_logger(__name__)
_KEY = "llm.default.params.llm_api_key"
_REFERENCE = "swarm_default_model_credential"
_PARAMS = {
    "llm.default.params.llm_model": "llm_model",
    "llm.default.params.llm_base_url": "llm_base_url",
}
MODEL_FIELDS = frozenset({_KEY, "llm.default.target", *_PARAMS})


def load_service_settings(home):
    """Resolve the protected key from the same settings snapshot as its endpoint."""
    with _settings_lock(home):
        settings = load_layer(str(home.service_config))
        home.bind_storage_paths(settings)
        if is_dedicated_swarm_home(home):
            defaults = settings["memory_api"].setdefault("globals", {})
            defaults.setdefault("llm_max_tokens_as_default", True)
        reference = settings.get("local", {}).get(_REFERENCE)
        if reference is None:
            return settings
        memory = settings["memory_api"]
        store = open_file_overlay(memory, [str(home.service_config.resolve())])
        if store is None:
            raise ValueError("Swarm default model credential store is unavailable")
        memory["llm"]["default"]["params"]["llm_api_key"] = store.credential_store().get(reference)
        return settings


def persist_swarm_default(home, changes):
    with _settings_lock(home):
        settings = _settings(home)
        memory = settings["memory_api"]
        store = open_file_overlay(memory, [str(home.service_config.resolve())])
        if store is None:
            raise ValueError("Swarm default model credential store is unavailable")
        credentials = store.credential_store()
        local = settings.setdefault("local", {})
        llms = memory.setdefault("llm", {})
        old = llms.get("default")
        spec = old if isinstance(old, dict) else {}
        params = spec.setdefault("params", {})
        reference = local.get(_REFERENCE)
        target = changes["llm.default.target"]
        same_endpoint = spec.get("target") == target and all(
            params.get(name) == changes[key] for key, name in _PARAMS.items()
        )
        same_key = bool(reference and credentials.get(reference) == changes[_KEY])
        if same_endpoint and same_key:
            return
        new_reference = reference if same_key else credentials.put(changes[_KEY])
        for key, name in _PARAMS.items():
            params[name] = changes[key]
        params.pop("llm_api_key", None)
        spec["target"] = target
        llms["default"] = spec
        local[_REFERENCE] = new_reference
        try:
            _write_settings(home, settings)
        except BaseException:
            if not same_key:
                credentials.discard(new_reference)
            raise
        if reference and not same_key:
            try:
                credentials.discard(reference)
            except Exception as exc:
                logger.warning("Old Swarm default model credential cleanup failed (%s)",
                               type(exc).__name__)
