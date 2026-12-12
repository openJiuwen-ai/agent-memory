"""Lossless JSON helpers for LongMemEval evidence artifacts."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any, NamedTuple

_JSON_SCALAR_TYPES = (str, int, float, bool)


class ArtifactPaths(NamedTuple):
    pre_dedup: Path
    persisted: Path
    retrieval: Path
    manifest: Path

    @classmethod
    def in_directory(cls, directory: Path) -> ArtifactPaths:
        return cls(
            directory / "pre_dedup_candidates.json",
            directory / "persisted_memory_units.json",
            directory / "retrieval_audit.json",
            directory / "artifact_manifest.json",
        )


def to_jsonable(value: Any) -> Any:
    """Convert benchmark objects without truncating their textual fields."""
    if value is None:
        return None
    if isinstance(value, _JSON_SCALAR_TYPES):
        return value
    if isinstance(value, Enum):
        return to_jsonable(value.value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, bytes):
        return {"encoding": "base64", "data": base64.b64encode(value).decode("ascii")}
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value):
        return {
            field.name: to_jsonable(getattr(value, field.name)) for field in fields(value)
        }
    if isinstance(value, Mapping):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(item) for item in value]
    if isinstance(value, (set, frozenset)):
        converted = [to_jsonable(item) for item in value]
        return sorted(
            converted,
            key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True),
        )
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return to_jsonable(model_dump(mode="python"))
    as_dict = getattr(value, "to_dict", None)
    if callable(as_dict):
        return to_jsonable(as_dict())
    if hasattr(value, "__dict__"):
        return {
            str(key): to_jsonable(item)
            for key, item in vars(value).items()
            if not str(key).startswith("_")
        }
    raise TypeError(f"unsupported audit artifact type: {type(value).__name__}")


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(to_jsonable(payload), ensure_ascii=False, indent=2) + "\n"
    with path.open("x", encoding="utf-8") as stream:
        stream.write(content)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
