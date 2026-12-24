"""Strict whole-image content envelope; legacy item graphs need explicit migration."""

import json

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def.image_evidence import IMAGE_SCHEMA


def validate_attachment(value, *, max_content_bytes=1024 * 1024):
    if not isinstance(value, dict) or set(value) != {"schema", "content"}:
        raise ValidationError("image output requires only schema and a single content")
    if value["schema"] != IMAGE_SCHEMA:
        raise ValidationError("image schema requires explicit migration")
    content = value["content"]
    if not isinstance(content, str) or not content.strip():
        raise ValidationError("image content must be a nonempty string")
    if len(content.encode("utf-8")) > max_content_bytes:
        raise ValidationError("image content exceeds the configured budget")
    return value


def decode_image_content(raw: str, *, max_content_bytes=1024 * 1024):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError) as error:
        raise ValidationError("invalid image content envelope") from error
    return validate_attachment(value, max_content_bytes=max_content_bytes)
