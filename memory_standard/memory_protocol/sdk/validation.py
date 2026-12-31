from __future__ import annotations

from ..specification.schema_validation import (
    SchemaBundle,
    ValidationResult,
    validate_document,
)


def validate_object(
    kind: str,
    document: object,
    *,
    capabilities: list[str] | None = None,
) -> ValidationResult:
    """Public SDK validator entry; structural correctness is not authorization."""
    return validate_document(kind, document, capabilities=capabilities)


__all__ = ["SchemaBundle", "ValidationResult", "validate_object"]
