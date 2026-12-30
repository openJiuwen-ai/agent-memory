"""First-use model inheritance for AutoSwarm's installed main conversation."""

import json
import logging
import subprocess
from functools import partial
from pathlib import Path

from jiuwen_memory.api import ValidationError, open_file_overlay
from jiuwen_memory_entry.local.install import (
    _settings,
    _settings_lock,
)
from jiuwen_memory_entry.local.swarm_model import MODEL_FIELDS


def model_defaults_configured(home):
    """AutoSwarm's first-use precheck; other hosts retain their existing defaults policy."""
    with _settings_lock(home):
        settings = _settings(home)
        memory = settings["memory_api"]
        spec = memory.get("llm", {}).get("default", "openai")
        target = spec.get("target", "openai") if isinstance(spec, dict) else spec
        params = spec.get("params", {}) if isinstance(spec, dict) else {}
        globals_config = memory.get("globals", {})
        if settings.get("local", {}).get("swarm_default_model_credential") or target != "openai":
            return True
        if any(params.get(name, globals_config.get(name))
               for name in ("llm_model", "llm_base_url", "llm_api_key")):
            return True
        store = open_file_overlay(memory, [str(home.service_config.resolve())])
        return store is not None and bool(MODEL_FIELDS.intersection(store.read().values))


def should_initialize_model(view):
    """AutoSwarm priority: Portal endpoint, existing defaults, then first main selection."""
    fields = {field["key"]: field for field in view["fields"] if field["key"] in MODEL_FIELDS}
    if fields.keys() != MODEL_FIELDS or any(field["has_override"] for field in fields.values()):
        return False
    target = fields["llm.default.target"]["base"]
    if target not in (None, "", "openai"):
        return False
    return all(
        not (field["configured"] if field["secret"] else field["base"])
        for key, field in fields.items() if key != "llm.default.target"
    )


def apply_model_defaults(configuration, changes, *, security, persist=None):
    """Only the AutoSwarm route supplies the first-use rule to the generic atomic update."""
    if set(changes) != MODEL_FIELDS:
        raise ValidationError("initial model defaults require a complete default endpoint")
    result = configuration.update_defaults_if(
        changes, condition=should_initialize_model, security=security, persist=persist,
    )
    updated = result.pop("updated")
    return {"initialized": updated, **result}


def resolve_model_defaults(source):
    """Resolve a supported native endpoint without publishing credentials in diagnostics."""
    if not isinstance(source, dict) or source.get("provider") != "jiuwen":
        raise ValueError("Unsupported AutoSwarm model source")
    python = source.get("python")
    selection = source.get("selection") or ""
    if not isinstance(python, list) or not python or not isinstance(selection, str):
        raise ValueError("Invalid AutoSwarm native model resolver")
    if any(not isinstance(value, str) or not value for value in python):
        raise ValueError("Invalid AutoSwarm native model resolver")
    result = subprocess.run(
        [*python, str(Path(__file__).with_name("_jiuwen_model.py"))],
        input=json.dumps({"selection": selection}), capture_output=True,
        encoding="utf-8", errors="replace", timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    # Native diagnostics and JSON can contain credentials. Do not echo either on failure.
    try:
        reply = json.loads(result.stdout)
        changes = reply.get("changes") if isinstance(reply, dict) else None
    except ValueError:
        changes = None
    if result.returncode or changes is None:
        raise RuntimeError("Could not resolve the main conversation model for Memory")
    if not changes:
        return {}
    if not isinstance(changes, dict) or changes.keys() != MODEL_FIELDS or any(
        not isinstance(value, str) or not value.strip() for value in changes.values()
    ):
        raise ValueError("The main conversation did not provide a complete memory model endpoint")
    return changes


def initialize_model_defaults(home, configuration, security, source) -> None:
    """Resolve only for empty memory, then atomically preserve Portal/existing defaults."""
    if not source or model_defaults_configured(home):
        return
    try:
        changes = resolve_model_defaults(source)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        # Discovery is optional. Never log native diagnostics or cache a failed attempt.
        logging.getLogger(__name__).warning("Model discovery failed, using current settings")
        return
    if not changes:
        return
    from jiuwen_memory_entry.local.swarm_model import persist_swarm_default

    response = apply_model_defaults(
        configuration, changes, security=security,
        persist=partial(persist_swarm_default, home),
    )
    if response.get("initialized") and not response.get("applied"):
        raise RuntimeError("Memory model saved but not applied; reopen AutoSwarm HTTP memory")
