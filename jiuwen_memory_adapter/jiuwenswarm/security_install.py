"""Install the shared Gateway and Worker extension into one personal Swarm instance."""

import argparse
import json
import os
import re
from importlib.resources import files
from pathlib import Path
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

ASSETS = ("extension.py", "extension.yaml", "frontend/index.html", "frontend/settings.css",
          "frontend/settings.js")


def _gateway_paths():
    from agent_gateway.common import paths

    return paths


def swarm_infra_dir():
    """Keep the control database at the same instance-relative path on both layouts."""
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


def install(data_dir, *, owner, origin, memory_config, mcp):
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
    paths = _gateway_paths()
    if paths.get_user_workspace_dir().resolve() != data_dir:
        raise ValueError("select this WorkSwarm instance before importing Gateway")
    if not (paths.get_infra_data_dir() / "config" / "config.yaml").is_file():
        raise ValueError("initialize this WorkSwarm instance before installing memoryVault")
    ext = paths.get_domain_data_dir() / "application_plugins" / "memoryvault"
    source = files("jiuwen_memory_adapter.jiuwenswarm")
    for relative in ASSETS:
        target = ext / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with source.joinpath(*relative.split("/")).open("rb") as src, target.open("wb") as dest:
            copyfileobj(src, dest)
    settings = data_dir / "infra" / "memoryvault" / "installation.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=settings.parent, mode="w", encoding="utf-8", delete=False) as tmp:
        json.dump(settings_data, tmp)
    os.replace(tmp.name, settings)
    return ext


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--memory-config", type=Path, required=True)
    parser.add_argument("--mcp", action="append", default=[])
    args = parser.parse_args()
    os.environ["JIUWENSWARM_DATA_DIR"] = str(args.data_dir.resolve())
    try:
        install(args.data_dir, owner=args.owner, origin=args.origin,
                memory_config=args.memory_config, mcp=args.mcp)
    except (ValueError, OSError, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
