from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .package import MANIFEST_NAME, sha256_file

_METADATA_KEYS = {"$schema", "$id", "title", "$comment", "description"}
_SEMANTIC_CONSTRAINTS = {
    "type",
    "const",
    "pattern",
    "minimum",
    "maximum",
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "uniqueItems",
    "format",
    "additionalProperties",
}


def _manifest(package: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    manifest = json.loads((package / MANIFEST_NAME).read_text(encoding="utf-8"))
    files = {entry["path"]: entry for entry in manifest.get("files", [])}
    return manifest, files


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _change(
    changes: list[dict[str, Any]],
    file: str,
    pointer: str,
    kind: str,
    old: Any,
    new: Any,
) -> None:
    changes.append(
        {
            "file": file,
            "pointer": pointer,
            "kind": kind,
            "old": old,
            "new": new,
        }
    )


def _schema_diff(
    old: Any,
    new: Any,
    *,
    file: str,
    pointer: str,
    changes: list[dict[str, Any]],
) -> None:
    if type(old) is not type(new):
        _change(changes, file, pointer, "type_changed", old, new)
        return
    if isinstance(old, dict):
        for key in sorted(set(old) | set(new)):
            if key in _METADATA_KEYS:
                continue
            child = f"{pointer}/{key.replace('~', '~0').replace('/', '~1')}"
            if key not in old:
                _change(changes, file, child, "added", None, new[key])
            elif key not in new:
                _change(changes, file, child, "removed", old[key], None)
            else:
                _schema_diff(
                    old[key],
                    new[key],
                    file=file,
                    pointer=child,
                    changes=changes,
                )
        return
    if isinstance(old, list):
        if old != new:
            if pointer.endswith("/required"):
                old_set, new_set = set(old), set(new)
                for item in sorted(new_set - old_set):
                    _change(changes, file, f"{pointer}/{item}", "required_added", None, item)
                for item in sorted(old_set - new_set):
                    _change(changes, file, f"{pointer}/{item}", "required_removed", item, None)
            elif pointer.endswith("/enum"):
                _change(changes, file, pointer, "enum_changed", old, new)
            else:
                _change(changes, file, pointer, "array_changed", old, new)
        return
    if old != new:
        leaf = pointer.rsplit("/", 1)[-1]
        kind = (
            "constraint_changed"
            if leaf in _SEMANTIC_CONSTRAINTS
            else "value_changed"
        )
        _change(changes, file, pointer, kind, old, new)


def _generic_json_diff(
    old: Any,
    new: Any,
    *,
    file: str,
    pointer: str,
    changes: list[dict[str, Any]],
) -> None:
    if type(old) is not type(new):
        _change(changes, file, pointer, "value_changed", old, new)
        return
    if isinstance(old, dict):
        for key in sorted(set(old) | set(new)):
            child = f"{pointer}/{key.replace('~', '~0').replace('/', '~1')}"
            if key not in old:
                _change(changes, file, child, "added", None, new[key])
            elif key not in new:
                _change(changes, file, child, "removed", old[key], None)
            elif old[key] != new[key]:
                _generic_json_diff(
                    old[key], new[key], file=file, pointer=child, changes=changes
                )
        return
    if isinstance(old, list):
        if old != new:
            _change(changes, file, pointer, "array_changed", old, new)
        return
    if old != new:
        _change(changes, file, pointer, "value_changed", old, new)


def diff_packages(old_package: Path, new_package: Path) -> dict[str, Any]:
    old_package = old_package.resolve()
    new_package = new_package.resolve()
    old_manifest, old_files = _manifest(old_package)
    new_manifest, new_files = _manifest(new_package)
    old_version = old_manifest.get("protocol_version")
    new_version = new_manifest.get("protocol_version")
    changes: list[dict[str, Any]] = []
    compared_semantic: set[str] = set()

    for path in sorted(set(old_files) | set(new_files)):
        if path not in old_files:
            _change(changes, path, "", "file_added", None, new_files[path]["sha256"])
            continue
        if path not in new_files:
            _change(changes, path, "", "file_removed", old_files[path]["sha256"], None)
            continue
        old_hash = old_files[path]["sha256"]
        new_hash = new_files[path]["sha256"]
        if old_hash == new_hash:
            continue
        if path.startswith("schemas/") and path.endswith(".schema.json"):
            old_value = _read_json(old_package / path)
            new_value = _read_json(new_package / path)
            _schema_diff(
                old_value,
                new_value,
                file=path,
                pointer="",
                changes=changes,
            )
            compared_semantic.add(path)
        elif path.endswith(".json") and path.startswith(
            ("obligations/", "examples/", "vectors/")
        ):
            old_value = _read_json(old_package / path)
            new_value = _read_json(new_package / path)
            _generic_json_diff(
                old_value,
                new_value,
                file=path,
                pointer="",
                changes=changes,
            )
            compared_semantic.add(path)
        elif path not in compared_semantic:
            _change(changes, path, "", "file_changed", old_hash, new_hash)

    same_version_mutation = old_version == new_version and bool(changes)
    directions = {
        "old_client_new_host": {
            "status": "requires_retest" if changes else "no_difference",
            "blocking": bool(changes),
            "evidence": ["CF-07 H1/H2 与 C1/C2 的旧/新组合测试；不得按日期推断"],
        },
        "new_client_old_host": {
            "status": "requires_retest" if changes else "no_difference",
            "blocking": bool(changes),
            "evidence": ["CF-07 H1/H2 与 C1/C2 的新/旧组合测试；只按共同协商版本"],
        },
    }
    return {
        "old_protocol_version": old_version,
        "new_protocol_version": new_version,
        "old_package": str(old_package),
        "new_package": str(new_package),
        "old_manifest_sha256": sha256_file(old_package / MANIFEST_NAME),
        "new_manifest_sha256": sha256_file(new_package / MANIFEST_NAME),
        "identical": not changes,
        "same_protocol_version": old_version == new_version,
        "same_version_mutation": same_version_mutation,
        "requires_new_protocol_version": same_version_mutation,
        "change_count": len(changes),
        "changes": changes,
        "directions": directions,
        "migration_method_required": bool(changes),
        "note": (
            "任何字段、枚举、缺省行为、错误层级、义务标识或允许结果变化均须发布新协议版本"
            "并列出差异与迁移方法；兼容性必须按两个方向分别互测。"
        ),
    }
