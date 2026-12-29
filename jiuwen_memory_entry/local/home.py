# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Data home layout and first-time initialization for the local service (F17 D1).

The service identity is the canonical path of the data directory: one service per
user per data directory, independent of which host configuration started it.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from jiuwen_memory.api import ConflictError, ValidationError
from jiuwen_memory_entry.local.locks import initialize_private_directory

_TEMPLATE = Path(__file__).with_name("service_template.yaml")
_SERVICE_FILE_MODE = 0o600
# The data directory holds plaintext memory content and the local turn store; keep the
# tree owner-only so a default umask cannot make user prompts readable by others.
_PRIVATE_DIR_MODE = 0o700
_WORKER_BASE = "_JIUWEN_MEMORY_WORKER_CONFIG_BASE"


@dataclass(frozen=True)
class MemoryHome:
    """Layout of ``~/.jiuwen-memory`` (or ``JIUWEN_MEMORY_HOME``)."""

    root: Path
    _startup_dir: Path | None = field(default=None, repr=False, compare=False, kw_only=True)

    def enter_background_directory(self, *, worker: bool = False) -> MemoryHome:
        """Only standalone entry points may change the process-wide working directory."""
        root = self.root.resolve()
        if not root.is_dir():
            return self  # Let the normal uninitialized-home diagnostic run.
        # A frozen launcher may have changed cwd before dispatching -m. Workers
        # must resolve relative storage settings against the same base as the service.
        base = os.environ.pop(_WORKER_BASE, "") if worker else ""
        home = MemoryHome(root, _startup_dir=Path(base) if os.path.isabs(base) else Path.cwd())
        os.chdir(root)
        return home

    def worker_env(self) -> dict[str, str]:
        """Keep the service's module and config roots when launching internal workers."""
        env = os.environ.copy()
        if self._startup_dir is None:
            return env
        env[_WORKER_BASE] = str(self._startup_dir)
        if not getattr(sys, "frozen", False):
            # python -m would otherwise search the writable data directory first.
            env["PYTHONSAFEPATH"] = "1"
            paths = [str(Path(__file__).resolve().parents[2])]
            for path in env.get("PYTHONPATH", "").split(os.pathsep):
                if path:
                    paths.append(str(self._startup_dir / path))
            env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(paths))
        return env

    def storage_path(self, value: str) -> str:
        """Keep service.yaml storage paths anchored to their pre-chdir location."""
        if self._startup_dir is None or not value or value == ":memory:":
            return value
        path = Path(value)
        if path.is_absolute() or value.startswith(("file:", "~")):
            return value
        return str((self._startup_dir / path).resolve())

    def bind_storage_paths(self, settings: dict) -> None:
        """Rebase only the in-memory snapshot used to assemble the local service."""
        if self._startup_dir is None:
            return
        for kind, group in settings.get("memory_api", {}).items():
            if not isinstance(group, dict):
                continue
            key = "root" if kind == "markdown_store" else "db_path"
            for spec in group.values():
                params = spec.get("params") if isinstance(spec, dict) else None
                if isinstance(params, dict) and isinstance(params.get(key), str):
                    params[key] = self.storage_path(params[key])

    @property
    def service_config(self) -> Path:
        return self.root / "service.yaml"

    @property
    def run_dir(self) -> Path:
        return self.root / "run"

    @property
    def installs_dir(self) -> Path:
        return self.root / "installs"

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def discovery_file(self) -> Path:
        return self.run_dir / "service.json"

    @property
    def start_lock(self) -> Path:
        return self.run_dir / "start.lock"

    @property
    def interpreter_file(self) -> Path:
        return self.run_dir / "interpreter"

    @property
    def canonical(self) -> str:
        """Canonical data-directory path; the service identity used by discovery."""
        return os.path.normcase(str(self.root.resolve()))


@dataclass(frozen=True)
class ModelSettings:
    """Model endpoints written into ``service.yaml``.

    ``*_api_key_ref`` values are references: ``env:NAME`` (or a bare
    variable name) renders as ``${NAME}`` and is resolved from the service process
    environment. Empty means "no key configured".
    """

    llm_base_url: str = ""
    llm_model: str = ""
    llm_api_key_ref: str = ""
    embedder_base_url: str = ""
    embedder_model: str = ""
    embedder_api_key_ref: str = ""
    use_hashing_embedder: bool = False


DEFAULT_MODEL = ModelSettings(
    llm_base_url="https://api.deepseek.com",
    llm_model="deepseek-v4-pro",
    llm_api_key_ref="env:JIUWEN_MEMORY_LLM_API_KEY",
    embedder_base_url="https://api.siliconflow.cn/v1",
    embedder_model="BAAI/bge-m3",
    embedder_api_key_ref="env:JIUWEN_MEMORY_EMBED_API_KEY",
)


def default_document_root() -> Path:
    return Path.home() / "Documents" / "jiuwen-memory"


def default_home(env: Mapping[str, str] | None = None) -> MemoryHome:
    """Return the platform's default data directory, ignoring ``JIUWEN_MEMORY_HOME``."""
    env = os.environ if env is None else env
    if os.name == "nt":
        local = (env.get("LOCALAPPDATA") or "").strip()
        if not local:
            raise ValidationError(
                "LOCALAPPDATA is unavailable; set JIUWEN_MEMORY_HOME to a data directory"
            )
        return MemoryHome(Path(local) / "jiuwen-memory")
    return MemoryHome(Path.home() / ".jiuwen-memory")


def resolve_home(env: Mapping[str, str] | None = None) -> MemoryHome:
    """Resolve the data directory from the environment (``JIUWEN_MEMORY_HOME`` wins)."""
    env = os.environ if env is None else env
    override = (env.get("JIUWEN_MEMORY_HOME") or "").strip()
    if override:
        return MemoryHome(Path(override).expanduser())
    return default_home(env)


def _yaml_scalar(value: str) -> str:
    """Single-quoted YAML scalar: no escape processing, so Windows paths stay intact."""
    return "'" + value.replace("'", "''") + "'"


def _secret_ref(ref: str) -> str:
    """Render a key reference as an environment placeholder, or a literal reference."""
    text = (ref or "").strip()
    if not text:
        return "''"
    name = text[4:] if text.startswith("env:") else text
    if name.replace("_", "a").isalnum() and name[:1].isalpha():
        return _yaml_scalar("${" + name + "}")
    return _yaml_scalar(text)


def _write_private(path: Path, text: str) -> None:
    """Atomically write a service-owned file with owner-only permission."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=path.name + ".",
            suffix=".tmp", delete=False,
        ) as stream:
            temporary = stream.name
            stream.write(text)
        os.chmod(temporary, _SERVICE_FILE_MODE)
        deadline = time.monotonic() + 1.0
        while True:
            try:
                os.replace(temporary, path)
                return
            except PermissionError as exc:
                # Windows readers can briefly deny replacement while polling this file.
                if getattr(exc, "winerror", None) not in {5, 32} or time.monotonic() >= deadline:
                    raise
                time.sleep(0.025)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass  # The atomic replacement consumed the temporary path.


def init_home(
    home: MemoryHome,
    *,
    document_root: Path,
    model: ModelSettings,
    org: str = "local",
    space: str = "default",
    force: bool = False,
    swarm_managed: bool = False,
) -> None:
    """Create the data directories and render ``service.yaml`` from the template.

    Windows creates missing root and data directories with a private ACL.
    Existing configuration is never overwritten silently: re-running ``init`` after a
    user has edited the file raises :class:`ConflictError` unless ``force`` is set.
    Swarm-owned homes must be fresh dedicated directories with in-home storage.
    """
    from jiuwen_memory_entry.local.discovery import _SWARM_OWNER

    if swarm_managed:
        root = home.root.resolve()
        if force or (root.exists() and any(root.iterdir())):
            raise ConflictError(message="Swarm requires a fresh, dedicated memory home")
        if not home.root.is_absolute() or root == default_document_root().resolve():
            raise ValidationError("Swarm requires a dedicated absolute data directory")
        if Path(document_root).resolve() != root / "documents":
            raise ValidationError("Swarm Markdown storage must use <home>/documents")
    elif (home.run_dir / _SWARM_OWNER).exists():
        raise ConflictError(message="cannot reinitialize a Swarm memory home")
    if home.service_config.exists() and not force:
        raise ConflictError(
            message=f"service configuration already exists: {home.service_config}"
        )
    home.root.parent.mkdir(parents=True, exist_ok=True)
    for directory in (home.root, home.run_dir, home.installs_dir, home.data_dir):
        if sys.platform == "win32" and directory in (home.root, home.data_dir):
            initialize_private_directory(directory)
        else:
            directory.mkdir(parents=True, exist_ok=True)
            os.chmod(directory, _PRIVATE_DIR_MODE)
    document_root = Path(document_root).expanduser().resolve()
    document_root.mkdir(parents=True, exist_ok=True)

    values = {
        "org": _yaml_scalar(org),
        "space": _yaml_scalar(space),
        "document_root": _yaml_scalar(str(document_root)),
        "kv_db": _yaml_scalar(str(home.data_dir / "kv.db")),
        "registry_db": _yaml_scalar(str(home.data_dir / "registry.db")),
        "tokens_db": _yaml_scalar(str(home.data_dir / "tokens.db")),
        "permissions_db": _yaml_scalar(str(home.data_dir / "permissions.db")),
        "audit_db": _yaml_scalar(str(home.data_dir / "audit.db")),
        "shadow_db": _yaml_scalar(str(home.data_dir / "shadow.db")),
        "llm_base_url": _yaml_scalar(model.llm_base_url),
        "llm_model": _yaml_scalar(model.llm_model),
        "llm_api_key": _secret_ref(model.llm_api_key_ref),
        "embedder_base_url": _yaml_scalar(model.embedder_base_url),
        "embedder_model": _yaml_scalar(model.embedder_model),
        "embedder_api_key": _secret_ref(model.embedder_api_key_ref),
        "embedder_target": "hashing" if model.use_hashing_embedder else "openai",
    }
    rendered = _TEMPLATE.read_text(encoding="utf-8")
    for name, replacement in values.items():
        rendered = rendered.replace("{{" + name + "}}", replacement)
    if "{{" in rendered:
        raise ValidationError("service template still contains unresolved placeholders")
    # A frozen host's executable belongs to that release, not to the user's data.
    if not getattr(sys, "frozen", False):
        _write_private(home.interpreter_file, sys.executable + "\n")
    if swarm_managed:
        _write_private(home.run_dir / _SWARM_OWNER, json.dumps({"home": home.canonical}))
    _write_private(home.service_config, rendered)
