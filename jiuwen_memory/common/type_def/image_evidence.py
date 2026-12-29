"""Single-image identities and trusted, request-local machine input."""

import hashlib
import json
import unicodedata
from dataclasses import asdict, dataclass, field
from urllib.parse import urlsplit, urlunsplit

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def.scope import Scope

IMAGE_SCHEMA = "image-content/v2"
MEDIA_KEYS = frozenset({"media_asset_id", "media_revision", "media_sha256"})
LEGACY_IMAGE_KEYS = frozenset(
    {
        "image_asset_id",
        "image_analysis_id",
        "image_item_id",
        "image_evidence_ref",
        "image_groups",
        "image_details",
    }
)


def canonical_source_ref(value: str) -> str:
    """Normalize source identity without resolving or opening a client path."""
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
        raise ValidationError("image source_ref must be a nonempty stable identifier")
    value = unicodedata.normalize("NFC", value.strip())
    parts = urlsplit(value)
    if parts.scheme:
        value = urlunsplit(
            (parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, parts.fragment)
        )
    return value


def asset_identity(scope: Scope, source_ref: str) -> str:
    raw = json.dumps(
        [asdict(scope), "image", canonical_source_ref(source_ref)],
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ImageInput:
    """Ingest-owned bytes; never constructed from caller metadata."""

    original: bytes = field(repr=False)
    mime_type: str
    sha256: str
    source_ref: str
    expected: bytes | None = field(default=None, repr=False)
    cached_content: str | None = field(default=None, repr=False)
    reuse_active: bool = False
