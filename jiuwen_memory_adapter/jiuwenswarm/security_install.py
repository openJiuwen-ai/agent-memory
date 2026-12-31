"""Install the shared Gateway and Worker extension into one personal Swarm instance."""

import argparse
import json
import logging
import os
import re
import sys
from contextlib import ExitStack
from importlib.metadata import distributions
from importlib.resources import files
from pathlib import Path
from shutil import copyfileobj
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import urlsplit

WORKSWARM_VERSION = "0.2.12"
ASSETS = ("extension.yaml", "frontend/index.html", "frontend/settings.css", "frontend/settings.js")


def _gateway_paths():
    from agent_gateway.common import paths

    return paths


def swarm_infra_dir():
    """Resolve the control database root for the selected WorkSwarm instance."""
    return _gateway_paths().get_user_workspace_dir() / "infra"


def read_installation(infra):
    path = Path(infra) / "memoryvault" / "installation.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    _validate_installation(settings)
    return settings


def load_memory_config(path):
    import yaml

    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def _validate_installation(settings):
    if not isinstance(settings, dict):
        raise ValueError("invalid memoryVault installation settings")
    owner, origin = settings.get("owner"), settings.get("origin")
    if not isinstance(owner, str) or not owner.strip() or not isinstance(origin, str):
        raise ValueError("invalid instance owner or Web origin")
    if any(char.isspace() for char in origin) or "\\" in origin:
        raise ValueError("invalid Web origin characters")
    parsed = urlsplit(origin)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.port == 0:
        raise ValueError("invalid Web origin address")
    if parsed.username is not None or any((parsed.path, parsed.query, parsed.fragment)):
        raise ValueError("invalid Web origin components")
    path = settings.get("memory_config")
    if not isinstance(path, str) or not path.strip():
        raise ValueError("invalid memory configuration path")
    mcp = settings.get("mcp")
    if not isinstance(mcp, (list, tuple)) or any(
        not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
        for name in mcp
    ):
        raise ValueError("invalid MCP name")


def _check_desktop(install_dir):
    resources = Path(install_dir).resolve(strict=True) / "resources"
    app = json.loads((resources / "app" / "package.json").read_text(encoding="utf-8-sig"))
    if not isinstance(app, dict) or app.get("name") != "jiuwenswarm-electron":
        raise ValueError("invalid WorkSwarm desktop manifest")
    if app.get("version") != WORKSWARM_VERSION:
        raise ValueError(f"unsupported desktop version, expected WorkSwarm {WORKSWARM_VERSION}")
    backend = resources / "backend"
    versions = [
        dist.version for dist in distributions(path=[str(backend / "_internal")])
        if dist.metadata["Name"] == "workswarm"
    ]
    if not (backend / "workswarm.exe").is_file() or versions != [WORKSWARM_VERSION]:
        raise ValueError("missing backend or inconsistent WorkSwarm desktop version")


def _locations(data_dir, workswarm_dir):
    if workswarm_dir is not None:
        _check_desktop(workswarm_dir)
        profile = data_dir / "profile"
        if not profile.is_dir():
            raise ValueError("initialize the WorkSwarm 0.2.12 profile before installing")
        return data_dir / "config", profile / "application_plugins"
    paths = _gateway_paths()
    if paths.get_user_workspace_dir().resolve() != data_dir:
        raise ValueError("select this WorkSwarm instance before importing Gateway")
    if not hasattr(paths, "get_config_dir") or not hasattr(paths, "get_application_plugins_dir"):
        raise ValueError("the WorkSwarm 0.2.12 Gateway is required")
    return paths.get_config_dir(), paths.get_application_plugins_dir()


def _check_config(path):
    import yaml

    if not path.is_file():
        raise ValueError("initialize this WorkSwarm instance before installing memoryVault")
    try:
        host = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except yaml.YAMLError:
        raise ValueError("cannot parse the WorkSwarm configuration") from None
    if not isinstance(host, dict):
        raise ValueError("invalid WorkSwarm configuration")
    declared = str(host.get("config_version", "")).split()
    if declared and declared[0] != WORKSWARM_VERSION:
        raise ValueError(f"configuration version must match WorkSwarm {WORKSWARM_VERSION}")


def _copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as src, target.open("wb") as dest:
        copyfileobj(src, dest)


def _assets(source, target, entry):
    for relative in ASSETS:
        _copy(source.joinpath(*relative.split("/")), target / relative)
    _copy(source.joinpath(entry), target / "extension.py")


def _desktop_bundle(source, target):
    """Only ship the plugin runtime. The host supplies the memory SDK and native modules."""
    try:
        core = files("jiuwen_memory_adapter.agent_security")
    except ModuleNotFoundError as exc:
        raise ValueError("install the matching memoryVault package first") from exc
    for folder in ("", "adapters", "detectors"):
        for item in core.joinpath(folder).iterdir():
            if item.name.endswith(".py"):
                _copy(item, target / "agent_security" / folder / item.name)
    for resource in ("backend_catalog.json", "policy_schema.json"):
        _copy(core.joinpath(resource), target / "agent_security" / resource)
    for module in ("__init__.py", "extension.py", "document_range.py"):
        _copy(source.joinpath(module), target / "jiuwenswarm" / module)
    for item in source.iterdir():
        if item.name.startswith("security_") and item.name.endswith(".py"):
            _copy(item, target / "jiuwenswarm" / item.name)


def _publish_installation(ext, settings, settings_data, *, stage=None):
    """Commit the manifest last, rolling back only a desktop bundle we published."""
    settings.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as rollback:
        with NamedTemporaryFile(
            dir=settings.parent, mode="w", encoding="utf-8", delete=False,
        ) as tmp:
            rollback.callback(Path(tmp.name).unlink, missing_ok=True)
            json.dump(settings_data, tmp)
        if stage is not None:
            stage.rename(ext)
            # Return the bundle to its temporary directory for automatic cleanup.
            rollback.callback(ext.rename, stage)
        os.replace(tmp.name, settings)
        rollback.pop_all()


def install(data_dir, *, owner, origin, memory_config, mcp, workswarm_dir=None):
    data_dir = Path(data_dir).resolve()
    memory_config = Path(memory_config).resolve(strict=True)
    if not memory_config.is_file():
        raise ValueError("memory configuration must be a file")
    settings_data = {
        "owner": owner, "origin": origin, "memory_config": str(memory_config),
        "mcp": mcp,
    }
    _validate_installation(settings_data)
    settings_data["mcp"] = sorted(set(mcp))
    config, plugins = _locations(data_dir, workswarm_dir)
    _check_config(config / "config.yaml")
    ext = plugins / "memoryvault"
    settings = data_dir / "infra" / "memoryvault" / "installation.json"
    source = files("jiuwen_memory_adapter.jiuwenswarm")
    if workswarm_dir is not None:
        if ext.exists():
            raise ValueError("move the existing memoryVault extension out of the plugin directory")
        plugins.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=plugins.parent) as temp:
            stage = Path(temp) / "memoryvault"
            _desktop_bundle(source, stage)
            _assets(source, stage, "desktop_entry.py")
            _publish_installation(ext, settings, settings_data, stage=stage)
    else:
        _assets(source, ext, "sdk_entry.py")
        _publish_installation(ext, settings, settings_data)
    return ext


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--memory-config", type=Path, required=True)
    parser.add_argument("--mcp", action="append", default=[])
    parser.add_argument(
        "--workswarm-dir", type=Path, help="WorkSwarm 0.2.12 desktop installation directory",
    )
    args = parser.parse_args()
    data_dir = str(args.data_dir.resolve())
    os.environ["JIUWENSWARM_DATA_DIR"] = data_dir
    os.environ["AGENT_GATEWAY_DATA_DIR"] = data_dir
    try:
        ext = install(
            args.data_dir, owner=args.owner, origin=args.origin,
            memory_config=args.memory_config, mcp=args.mcp, workswarm_dir=args.workswarm_dir,
        )
        logging.getLogger(__name__).info("Installed memoryVault: %s", ext)
    except (ValueError, OSError, RuntimeError, ImportError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    main()
