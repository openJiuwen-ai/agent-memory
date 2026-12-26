from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from ..common import Diagnostic, sort_diagnostics
from .schema_library import all_schemas, schema_for


def json_pointer(parts: list[Any] | tuple[Any, ...]) -> str:
    if not parts:
        return ""
    escaped = [str(part).replace("~", "~0").replace("/", "~1") for part in parts]
    return "/" + "/".join(escaped)


@dataclass
class ValidationResult:
    kind: str
    valid: bool
    errors: list[Diagnostic] = field(default_factory=list)
    item_errors: list[Diagnostic] = field(default_factory=list)
    capabilities: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "valid": self.valid,
            "capabilities": self.capabilities,
            "errors": [item.to_dict() for item in self.errors],
            "item_errors": [item.to_dict() for item in self.item_errors],
            "counts": {
                "errors": len(self.errors),
                "item_errors": len(self.item_errors),
            },
        }


class SchemaBundle:
    def __init__(self, schemas: dict[str, dict[str, Any]] | None = None) -> None:
        self.schemas = schemas or all_schemas()
        self.registry: Registry = Registry()
        for schema in self.schemas.values():
            resource = Resource.from_contents(schema)
            self.registry = self.registry.with_resource(schema["$id"], resource)
        self.format_checker = FormatChecker()
        self._validators: dict[str, Draft202012Validator] = {}

    def validator(self, kind: str) -> Draft202012Validator:
        if kind not in self._validators:
            schema = self.schemas.get(kind)
            if schema is None:
                raise ValueError(f"未知对象类型: {kind}")
            self._validators[kind] = Draft202012Validator(
                schema,
                registry=self.registry,
                format_checker=self.format_checker,
            )
        return self._validators[kind]

    def check_schemas(self) -> list[str]:
        errors = []
        for kind, schema in sorted(self.schemas.items()):
            try:
                Draft202012Validator.check_schema(schema)
            except Exception as error:  # jsonschema exposes SchemaError but keep details
                errors.append(f"{kind}: {type(error).__name__}: {error}")
        return errors


def _additional_properties(error) -> list[str]:
    if error.validator != "additionalProperties":
        return []
    if not isinstance(error.instance, dict) or not isinstance(error.schema, dict):
        return []
    allowed = set(error.schema.get("properties", {}))
    patterns = list(error.schema.get("patternProperties", {}))
    result = []
    for key in error.instance:
        if key in allowed or any(re.search(pattern, key) for pattern in patterns):
            continue
        result.append(key)
    return result


def _missing_properties(error) -> list[str]:
    if error.validator != "required":
        return []
    instance = error.instance
    if not isinstance(instance, dict):
        return []
    return [name for name in error.validator_value if name not in instance]


def _diagnostic_for_error(
    error,
    kind: str,
    *,
    pointer_prefix: list[Any] | None = None,
) -> list[Diagnostic]:
    prefix = list(pointer_prefix or [])
    path = prefix + list(error.absolute_path)
    messages: list[tuple[list[Any], str]] = []
    missing = _missing_properties(error)
    if missing:
        messages.extend((path + [name], f"缺少必填字段 {name}") for name in missing)
    else:
        unexpected = _additional_properties(error)
        if unexpected:
            messages.extend((path + [name], f"不允许未声明的字段 {name}") for name in unexpected)
        else:
            messages.append(
                (
                    path,
                    f"{kind}: {error.message}",
                )
            )
    result = []
    for parts, message in messages:
        result.append(
            Diagnostic(
                code="schema",
                severity="error",
                path="<document>",
                line=1,
                column=1,
                message=message,
                details={
                    "pointer": json_pointer(parts),
                    "validator": error.validator,
                    "schema_path": json_pointer(list(error.absolute_schema_path)),
                },
            )
        )
    return result


def _leaf_errors(validator: Draft202012Validator, document: Any):
    errors = list(validator.iter_errors(document))
    emitted: list[Any] = []
    while errors:
        error = errors.pop(0)
        if error.context and error.validator in {"oneOf", "anyOf"}:
            errors[0:0] = list(error.context)
            continue
        emitted.append(error)
    return emitted


def _semantic_errors(
    kind: str,
    document: Any,
    capabilities: list[str],
) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    if not isinstance(document, dict):
        return diagnostics

    def add(parts: list[Any], code: str, message: str) -> None:
        diagnostics.append(
            Diagnostic(
                code=code,
                severity="error",
                path="<document>",
                line=1,
                column=1,
                message=message,
                details={"pointer": json_pointer(parts)},
            )
        )

    if kind == "memory-object":
        start = document.get("valid_from")
        end = document.get("valid_until")
        if isinstance(start, str) and isinstance(end, str):
            try:
                start_time = datetime.fromisoformat(start.replace("Z", "+00:00"))
                end_time = datetime.fromisoformat(end.replace("Z", "+00:00"))
            except ValueError:
                pass
            else:
                if start_time >= end_time:
                    add(
                        ["valid_until"],
                        "invalid-validity-interval",
                        "有界有效区间必须满足 valid_from < valid_until",
                    )

    if kind == "initialize-response" and isinstance(document.get("result"), dict):
        result = document["result"]
        limits = result.get("limits")
        if isinstance(limits, dict):
            for default, maximum in [
                ("default_items", "max_items"),
                ("default_tokens", "max_tokens"),
            ]:
                if (
                    isinstance(limits.get(default), int)
                    and isinstance(limits.get(maximum), int)
                    and limits[default] > limits[maximum]
                ):
                    add(
                        ["result", "limits", default],
                        "default-over-max",
                        f"{default} 不得大于 {maximum}",
                    )
        if "sync" in capabilities:
            if "sync_max_seconds" not in result:
                add(
                    ["result", "sync_max_seconds"],
                    "sync-max-seconds-required",
                    "启用 sync 能力时必须返回正整数 sync_max_seconds",
                )
        elif "sync_max_seconds" in result:
            add(
                ["result", "sync_max_seconds"],
                "sync-max-seconds-forbidden",
                "未启用 sync 能力时必须省略 sync_max_seconds",
            )

    if kind == "report":
        results = document.get("results")
        if isinstance(results, list):
            statuses = [
                item.get("status")
                for item in results
                if isinstance(item, dict) and isinstance(item.get("status"), str)
            ]
            status = document.get("status")
            selection = document.get("selection")
            if selection == "partial" and status == "pass":
                add(["status"], "partial-report-cannot-pass", "部分运行报告不得给出整体通过")
            if "fail" in statuses and status != "fail":
                add(["status"], "failure-precedence", "存在反例时整体状态必须为 fail")
            if status == "pass" and (not results or any(item != "pass" for item in statuses)):
                add(["status"], "pass-requires-all", "整体通过要求结果非空且全部为 pass")
            if status == "pass" and len(statuses) != len(results):
                add(["results"], "incomplete-result-rows", "结果行缺少合法 status")

    if kind == "vocabulary":
        categories = document.get("categories")
        if isinstance(categories, list):
            seen = set()
            for index, item in enumerate(categories):
                category = item.get("category") if isinstance(item, dict) else None
                if category in seen:
                    add(["categories", index, "category"], "duplicate-category", "类别词表存在重复")
                seen.add(category)

    return diagnostics


def validate_document(
    kind: str,
    document: Any,
    *,
    capabilities: list[str] | None = None,
    bundle: SchemaBundle | None = None,
) -> ValidationResult:
    bundle = bundle or SchemaBundle()
    if kind == "write-request":
        return _validate_write_request(document, bundle)
    validator = bundle.validator(kind)
    diagnostics = [
        diagnostic
        for error in _leaf_errors(validator, document)
        for diagnostic in _diagnostic_for_error(error, kind)
    ]
    diagnostics += _semantic_errors(kind, document, capabilities or [])
    unique = {item.to_dict().__repr__(): item for item in diagnostics}
    return ValidationResult(
        kind=kind,
        valid=not diagnostics,
        errors=sort_diagnostics(list(unique.values())),
        capabilities=list(capabilities or []),
    )


def _validate_write_request(
    document: Any,
    bundle: SchemaBundle,
) -> ValidationResult:
    diagnostics = [
        diagnostic
        for error in _leaf_errors(bundle.validator("write-request"), document)
        for diagnostic in _diagnostic_for_error(error, "write-request")
    ]
    item_errors: list[Diagnostic] = []
    if not diagnostics and isinstance(document, dict):
        params = document.get("params")
        items = params.get("items") if isinstance(params, dict) else None
        if isinstance(items, list):
            item_validator = bundle.validator("write-item")
            for index, item in enumerate(items):
                for error in _leaf_errors(item_validator, item):
                    item_errors.extend(
                        _diagnostic_for_error(
                            error,
                            "write-item",
                            pointer_prefix=["params", "items", index],
                        )
                    )
    return ValidationResult(
        kind="write-request",
        valid=not diagnostics,
        errors=sort_diagnostics(diagnostics),
        item_errors=sort_diagnostics(item_errors),
    )


def validate_kind(kind: str, document: Any) -> ValidationResult:
    """Validate with a freshly constructed bundle; useful for callers and tests."""
    return validate_document(kind, document, bundle=SchemaBundle())


def get_schema(kind: str) -> dict[str, Any]:
    return schema_for(kind)
