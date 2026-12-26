from __future__ import annotations

from typing import Any

SENSITIVE_KEYS = {
    "authorization",
    "token",
    "access_token",
    "refresh_token",
    "password",
    "passwd",
    "secret",
    "client_secret",
    "content",
    "query",
    "email",
    "phone",
}
IDENTITY_KEYS = {"account", "account_id", "user_id", "user_identifier"}


def redact(
    value: Any,
    *,
    include_content: bool = False,
    include_identity: bool = False,
) -> Any:
    """Return a JSON-safe copy with credentials and restricted text removed."""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if lowered in SENSITIVE_KEYS and not (
                include_content and lowered in {"content", "query"}
            ):
                result[key] = "[REDACTED]" if lowered != "content" else "[REDACTED_CONTENT]"
            elif lowered in IDENTITY_KEYS and not include_identity:
                result[key] = "[REDACTED_IDENTITY]"
            else:
                result[key] = redact(
                    item,
                    include_content=include_content,
                    include_identity=include_identity,
                )
        return result
    if isinstance(value, list):
        return [
            redact(
                item,
                include_content=include_content,
                include_identity=include_identity,
            )
            for item in value
        ]
    return value


def safe_headers(headers: dict[str, str]) -> dict[str, str]:
    result = {}
    for key, value in headers.items():
        if key.lower() in {"authorization", "cookie", "set-cookie"}:
            result[key] = "[REDACTED]"
        else:
            result[key] = value
    return result
