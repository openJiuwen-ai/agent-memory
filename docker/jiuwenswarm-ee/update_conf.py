# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Initialize the container-local JiuwenSwarm EE memory configuration."""

import secrets
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml


def _config_bytes() -> bytes:
    """Use the mounted file verbatim or prepare the built-in offline configuration."""
    source = Path("/tmp/agent-memory-config.yml")
    content = source.read_bytes() if source.is_file() else b""
    # Kubernetes FileOrCreate supplies an empty file when the node has no override.
    if content:
        try:
            config = yaml.safe_load(content)
        except yaml.YAMLError:
            raise ValueError(f"Invalid YAML in {source}") from None
        if not isinstance(config, dict) or not isinstance(config.get("memory_api"), dict):
            raise ValueError(f"{source} must contain a memory_api mapping")
        return content

    template = Path(__file__).with_name("config.example.yml")
    config = yaml.safe_load(template.read_text(encoding="utf-8"))
    security = config["memory_api"]["security"]["default"]
    security["params"]["authenticator"]["params"]["root_api_key"] = secrets.token_hex(32)
    return yaml.safe_dump(config, sort_keys=False).encode("utf-8")


def main() -> None:
    """Publish a complete, owner-only config.yml before starting the HTTP service."""
    destination = Path("/app/agent-memory/config/config.yml")
    content = _config_bytes()
    with NamedTemporaryFile("wb", dir=destination.parent, delete=False) as stream:
        stream.write(content)
    Path(stream.name).replace(destination)


if __name__ == "__main__":
    main()
