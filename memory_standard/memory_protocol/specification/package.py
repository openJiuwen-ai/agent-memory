from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .. import __version__
from ..common import UnverifiedError
from .examples_library import example_specs, standard_vocabulary
from .parser import parse_standard
from .schema_library import all_schemas
from .schema_validation import SchemaBundle, validate_document
from .validate import lint_spec

MANIFEST_NAME = "manifest.json"
MANIFEST_DIGEST_NAME = "manifest.sha256"


def canonical_json(value: Any) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _kind_for(path: str) -> str:
    if path.startswith("text/"):
        return "normative-text"
    if path.startswith("schemas/"):
        return "schema"
    if path.startswith("vocabulary/"):
        return "vocabulary"
    if path.startswith("examples/"):
        return "example"
    if path.startswith("obligations/"):
        return "obligation"
    if path.startswith("vectors/"):
        return "vector"
    if path == "README.md":
        return "package-documentation"
    if path.startswith("evidence/"):
        return "evidence"
    return "derived"


def _write_asset(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_json(value))


def _package_readme(version: str, status: str) -> str:
    return "\n".join(
        [
            f"# Memory Interoperability Standard {version} ({status})",
            "",
            "本目录是 `mp spec build` 从工作区标准正文生成的版本化规范包。",
            "",
            "- `text/`：规范正文副本，只读使用，不反向定义标准。",
            "- `schemas/`：JSON Schema 2020-12，按持久对象、请求、响应、错误、",
            "  平台规范、实现声明、报告、导出清单、同步记录与交换配置分开。",
            "- `vocabulary/`：类别、默认敏感度与扩展规则。",
            "- `examples/`：带预期结果与 JSON Pointer 的合法/非法样例。",
            "- `obligations/`：强制义务覆盖表（`CF-03`/`CF-05`）。",
            "- `vectors/`：可执行一致性场景与证据要求。",
            "- `manifest.json`：协议版本、状态及每个文件的路径、SHA-256、大小。",
            "- `manifest.sha256`：`manifest.json` 自身摘要，单独保存。",
            "",
            "校验：`mp spec verify-package --package .`。",
            "Schema 仅表达结构；授权、身份、时间与状态判定由执行器、Inspector 和",
            "独立证据完成。格式正确不代表来源真实、口令正确或操作获准。",
            "",
            f"工具版本：`{__version__}`。工具版本与协议版本分别记录。",
            "",
        ]
    )


def build_package(
    source: Path,
    output: Path,
    *,
    status: str = "draft",
) -> dict[str, Any]:
    source = source.resolve()
    output = output.resolve()
    if status not in {"draft", "stable"}:
        raise ValueError(f"未知发布状态: {status}")
    if output == source or source in output.parents or output in source.parents:
        raise ValueError("输出目录不能与标准源目录重叠")
    index = parse_standard(source)
    diagnostics = lint_spec(index)
    if any(item.severity == "error" for item in diagnostics):
        raise ValueError("标准 lint 未通过，不能构建规范包")
    version = index.protocol_version
    if not version:
        raise ValueError("标准 README 缺少协议版本")
    if status == "stable":
        # Stable publication additionally requires CF-05..CF-07 evidence. Until the
        # release gate is supplied, do not let a plain build claim stable status.
        raise UnverifiedError(
            "stable 构建须经过 CF-05..CF-07 的发布验收证据；"
            "当前没有可放行的稳定发布门禁，只能构建 draft 包"
        )
    readme_document = next(
        (document for document in index.documents if document.path == "README.md"), None
    )

    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".memory-spec-", dir=output.parent))
    try:
        for source_file in sorted(source.glob("*.md")):
            destination = temporary / "text" / source_file.name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(source_file.read_bytes())

        schemas = all_schemas()
        for kind, schema in sorted(schemas.items()):
            _write_asset(temporary / "schemas" / f"{kind}.schema.json", schema)
        _write_asset(
            temporary / "schemas" / "schema-index.json",
            {
                "protocol_version": version,
                "draft": "2020-12",
                "schemas": {
                    kind: f"schemas/{kind}.schema.json"
                    for kind in sorted(schemas)
                },
                "note": (
                    "Schema validates structure only. write-request is deliberately loose "
                    "at item boundaries; write-item is applied per item so mixed batches "
                    "remain valid requests. initialize-response sync_max_seconds is "
                    "validated with the selected capabilities context."
                ),
            },
        )
        _write_asset(
            temporary / "vocabulary" / f"categories-{version}.json",
            standard_vocabulary(),
        )

        example_entries = []
        for example in example_specs():
            relative = (
                f"examples/{'valid' if example['valid'] else 'invalid'}/"
                f"{example['id']}.json"
            )
            _write_asset(temporary / relative, example["document"])
            example_entries.append(
                {
                    "id": example["id"],
                    "kind": example["kind"],
                    "path": relative,
                    "valid": example["valid"],
                    "clauses": example["clauses"],
                    "capabilities": example["capabilities"],
                    "expected_pointers": example["expected_pointers"],
                    "expected_item_error_pointers": example[
                        "expected_item_error_pointers"
                    ],
                }
            )
        example_entries.sort(key=lambda item: str(item["id"]))
        _write_asset(
            temporary / "examples" / "manifest.json",
            {
                "protocol_version": version,
                "note": (
                    "每个样例关联条款与预期 JSON Pointer。合法 write-request 混合批次"
                    "允许存在的逐项错误单独列在 expected_item_error_pointers。"
                ),
                "examples": example_entries,
            },
        )

        try:
            from ..conformance.vectors import write_vector_assets

            write_vector_assets(temporary, version, index)
        except ImportError:
            pass
        try:
            from .obligations import write_obligation_assets

            write_obligation_assets(temporary, version, index)
        except ImportError:
            pass

        (temporary / "README.md").write_text(
            _package_readme(version, status), encoding="utf-8"
        )
        listed = []
        for path in sorted(temporary.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(temporary).as_posix()
            if relative in {MANIFEST_NAME, MANIFEST_DIGEST_NAME}:
                continue
            listed.append(
                {
                    "path": relative,
                    "sha256": sha256_file(path),
                    "bytes": path.stat().st_size,
                    "kind": _kind_for(relative),
                }
            )
        manifest = {
            "package_format": "memory-spec-package/1",
            "protocol_version": version,
            "status": status,
            "tool_version": __version__,
            "source_revision_date": (
                readme_document.meta.get("最近一次修订日期")
                if readme_document is not None
                else version
            ),
            "files": listed,
        }
        manifest_bytes = canonical_json(manifest)
        (temporary / MANIFEST_NAME).write_bytes(manifest_bytes)
        (temporary / MANIFEST_DIGEST_NAME).write_text(
            f"{sha256_bytes(manifest_bytes)}  {MANIFEST_NAME}\n", encoding="utf-8"
        )

        if output.exists():
            if output.is_dir():
                shutil.rmtree(output)
            else:
                output.unlink()
        os.replace(temporary, output)
        temporary = None
        return {
            "ok": True,
            "protocol_version": version,
            "status": status,
            "output": str(output),
            "files": len(listed),
            "manifest_sha256": sha256_bytes(manifest_bytes),
        }
    finally:
        if temporary is not None and temporary.exists():
            shutil.rmtree(temporary)


def _load_package_schemas(root: Path) -> tuple[dict[str, dict[str, Any]], list[str]]:
    schemas = {}
    errors: list[str] = []
    schema_dir = root / "schemas"
    for path in sorted(schema_dir.glob("*.schema.json")):
        kind = path.name[: -len(".schema.json")]
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError("schema 不是 JSON 对象")
            schemas[kind] = value
        except (ValueError, json.JSONDecodeError) as error:
            errors.append(f"{path.relative_to(root).as_posix()}: {error}")
    if not schemas:
        errors.append("schemas/: 没有可加载的 Schema")
    return schemas, errors


def validate_example_manifest(
    package: Path,
    *,
    bundle: SchemaBundle | None = None,
) -> dict[str, Any]:
    package = package.resolve()
    failures: list[dict[str, Any]] = []
    checked = 0
    try:
        manifest = json.loads(
            (package / "examples" / "manifest.json").read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError) as error:
        return {
            "ok": False,
            "checked": 0,
            "failures": [{"path": "examples/manifest.json", "reason": str(error)}],
        }
    if bundle is None:
        schemas, schema_errors = _load_package_schemas(package)
        if schema_errors:
            return {
                "ok": False,
                "checked": 0,
                "failures": [{"path": "schemas", "reason": "; ".join(schema_errors)}],
            }
        bundle = SchemaBundle(schemas)
    for entry in manifest.get("examples", []):
        checked += 1
        identifier = entry.get("id", "<missing id>")
        try:
            document = json.loads(
                (package / entry["path"]).read_text(encoding="utf-8")
            )
            result = validate_document(
                entry["kind"],
                document,
                capabilities=entry.get("capabilities", []),
                bundle=bundle,
            )
            expected_valid = bool(entry["valid"])
            problems: list[str] = []
            if result.valid != expected_valid:
                problems.append(
                    f"valid 预期 {expected_valid}，实际 {result.valid}"
                )
            if expected_valid:
                if result.errors:
                    problems.append(
                        "合法样例产生错误: "
                        + ", ".join(
                            str(item.details.get("pointer", ""))
                            for item in result.errors
                        )
                    )
            else:
                actual_pointers = {
                    item.details.get("pointer") for item in result.errors
                }
                expected_pointers = set(entry.get("expected_pointers", []))
                if not expected_pointers.issubset(actual_pointers):
                    problems.append(
                        "预期 JSON Pointer 未全部命中: "
                        f"expected={sorted(expected_pointers)}, "
                        f"actual={sorted(str(item) for item in actual_pointers)}"
                    )
            item_pointers = {
                item.details.get("pointer") for item in result.item_errors
            }
            expected_item = set(entry.get("expected_item_error_pointers", []))
            if not expected_item.issubset(item_pointers):
                problems.append(
                    "预期逐项错误 JSON Pointer 未命中: "
                    f"expected={sorted(expected_item)}, "
                    f"actual={sorted(str(item) for item in item_pointers)}"
                )
            if problems:
                failures.append(
                    {
                        "id": identifier,
                        "path": entry["path"],
                        "kind": entry["kind"],
                        "reason": "; ".join(problems),
                    }
                )
        except (OSError, KeyError, ValueError, json.JSONDecodeError) as error:
            failures.append(
                {
                    "id": identifier,
                    "path": entry.get("path"),
                    "reason": f"{type(error).__name__}: {error}",
                }
            )
    return {"ok": not failures, "checked": checked, "failures": failures}


def verify_package(
    package: Path,
    *,
    check_examples: bool = True,
) -> dict[str, Any]:
    package = package.resolve()
    errors: list[dict[str, str]] = []
    manifest_path = package / MANIFEST_NAME
    digest_path = package / MANIFEST_DIGEST_NAME
    if not manifest_path.is_file():
        return {
            "ok": False,
            "package": str(package),
            "errors": [{"path": MANIFEST_NAME, "reason": "清单不存在"}],
        }
    manifest_bytes = manifest_path.read_bytes()
    try:
        manifest = json.loads(manifest_bytes)
    except json.JSONDecodeError as error:
        return {
            "ok": False,
            "package": str(package),
            "errors": [{"path": MANIFEST_NAME, "reason": f"JSON 错误: {error}"}],
        }
    expected_digest = sha256_bytes(manifest_bytes)
    if not digest_path.is_file():
        errors.append(
            {"path": MANIFEST_DIGEST_NAME, "reason": "清单自身摘要文件不存在"}
        )
    else:
        parts = digest_path.read_text(encoding="utf-8").strip().split()
        if not parts or parts[0] != expected_digest:
            errors.append(
                {
                    "path": MANIFEST_DIGEST_NAME,
                    "reason": "manifest.json 自身 SHA-256 不匹配",
                }
            )

    listed: dict[str, dict[str, Any]] = {}
    for entry in manifest.get("files", []):
        path = entry.get("path") if isinstance(entry, dict) else None
        if (
            not isinstance(path, str)
            or not path
            or Path(path).is_absolute()
            or ".." in Path(path).parts
        ):
            errors.append({"path": str(path), "reason": "清单中存在非法相对路径"})
            continue
        listed[path] = entry

    actual_paths = {
        path.relative_to(package).as_posix()
        for path in package.rglob("*")
        if path.is_file()
    }
    for relative in sorted(set(listed) - actual_paths):
        errors.append({"path": relative, "reason": "清单列出的文件缺失"})
    for relative in sorted(actual_paths - set(listed) - {MANIFEST_NAME, MANIFEST_DIGEST_NAME}):
        errors.append({"path": relative, "reason": "包内存在未列入清单的文件"})
    for relative in sorted(set(listed) & actual_paths):
        path = package / relative
        entry = listed[relative]
        expected_hash = entry.get("sha256")
        if expected_hash != sha256_file(path):
            errors.append({"path": relative, "reason": "文件 SHA-256 与清单不匹配"})
        if entry.get("bytes") not in {None, path.stat().st_size}:
            errors.append({"path": relative, "reason": "文件字节数与清单不匹配"})

    schemas, schema_load_errors = _load_package_schemas(package)
    for message in schema_load_errors:
        errors.append({"path": "schemas", "reason": message})
    if schemas:
        schema_check_errors = SchemaBundle(schemas).check_schemas()
        errors.extend(
            {"path": "schemas", "reason": message}
            for message in schema_check_errors
        )
    examples = None
    if check_examples:
        examples = validate_example_manifest(
            package, bundle=SchemaBundle(schemas) if schemas else None
        )
        if not examples["ok"]:
            errors.extend(
                {
                    "path": str(item.get("path")),
                    "reason": str(item.get("reason")),
                }
                for item in examples["failures"]
            )
    return {
        "ok": not errors,
        "package": str(package),
        "protocol_version": manifest.get("protocol_version"),
        "status": manifest.get("status"),
        "files": len(listed),
        "manifest_sha256": expected_digest,
        "examples": examples,
        "errors": errors,
    }
