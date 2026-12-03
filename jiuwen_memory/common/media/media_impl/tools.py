"""Shared local media operations."""

import shutil
from pathlib import Path


def resolve_executable(name: str) -> str:
    """Resolve a media tool to an absolute path before launching it."""
    path = shutil.which(name)
    if path is None:
        raise FileNotFoundError(f"{name} is required")
    return str(Path(path).resolve())
