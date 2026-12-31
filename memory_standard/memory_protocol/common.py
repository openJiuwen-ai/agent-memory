from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


class UnverifiedError(Exception):
    """The requested conclusion needs evidence that is not available."""


@dataclass
class Diagnostic:
    code: str
    severity: str
    path: str
    line: int
    column: int
    message: str
    clause: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        if value["clause"] is None:
            del value["clause"]
        if not value["details"]:
            del value["details"]
        return value

    def location(self) -> str:
        return f"{self.path}:{self.line}:{self.column}"


def sort_diagnostics(items: list[Diagnostic]) -> list[Diagnostic]:
    return sorted(
        items,
        key=lambda item: (item.path, item.line, item.column, item.code, item.message),
    )


def print_json(value: Any) -> None:
    json.dump(value, sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def relative_path(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def read_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)
