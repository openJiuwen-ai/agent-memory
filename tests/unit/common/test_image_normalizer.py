"""Single complete content and trusted image admission boundaries."""

import io
import json
from dataclasses import replace
from unittest.mock import Mock

import pytest
from PIL import Image

from jiuwen_memory.common.errors import PermissionDeniedError, ValidationError
from jiuwen_memory.common.normalizer.normalizer_impl.image_normalizer import ImageNormalizer
from jiuwen_memory.common.type_def import Modality, RawPayload, Scope
from jiuwen_memory.common.type_def.image_evidence_codec import decode_image_content
from jiuwen_memory.ingest.image_input import ImageAdmission
from jiuwen_memory.ingest.ingestor_impl.simple_ingestor import SimpleIngestor

pytestmark = pytest.mark.unit
SCOPE = Scope(org="o", user="u")


def png():
    output = io.BytesIO()
    Image.new("RGB", (16, 16), "red").save(output, format="PNG")
    return output.getvalue()


def payload():
    return RawPayload(
        id="retry-token",
        scope=SCOPE,
        modality=Modality.IMAGE,
        data=png(),
        source_ref="source:one-image",
    )


def test_one_image_remains_one_complete_content_over_8000_chars():
    text = "table row and OCR content " * 700
    vlm = Mock()
    vlm.chat.return_value = json.dumps({"content": text})
    ingestor = SimpleIngestor(ImageNormalizer(vlm), image_admission=ImageAdmission())
    (unit,) = ingestor.ingest([payload()])
    assert decode_image_content(unit.content)["content"] == text
    assert "_part" not in unit.system_metadata
    assert unit.image_input.original == png()
    assert vlm.chat.call_count == 1


def test_normalizer_does_not_open_client_uri_or_metadata():
    normalizer = ImageNormalizer(Mock())
    raw = RawPayload(
        modality=Modality.IMAGE,
        uri="file:///secrets.png",
        system_metadata={"approved": True, "media_asset_id": "fake"},
    )
    with pytest.raises(ValidationError, match="ImageInput"):
        normalizer.normalize(raw)


@pytest.mark.parametrize(
    "answer",
    [
        {"items": []},
        {"error": "incomplete_image_content"},
        {"content": ""},
        {"content": "x", "regions": []},
    ],
)
def test_incomplete_or_legacy_model_output_fails_explicitly(answer):
    vlm = Mock()
    vlm.chat.return_value = json.dumps(answer)
    admitted = ImageAdmission().prepare(payload())
    with pytest.raises(ValidationError):
        ImageNormalizer(vlm).normalize(admitted)


def test_response_budget_never_silently_truncates():
    vlm = Mock()
    vlm.chat.return_value = json.dumps({"content": "x" * 30})
    with pytest.raises(ValidationError, match="budget"):
        ImageNormalizer(vlm, max_content_bytes=10).normalize(ImageAdmission().prepare(payload()))


def test_scope_and_metadata_cannot_grant_file_read(tmp_path):
    path = tmp_path / "image.png"
    path.write_bytes(png())
    admission = ImageAdmission(
        local_media_roots=[
            {"scope": {"org": "o", "user": "u"}, "root": str(tmp_path)},
        ]
    )
    untrusted = replace(
        payload(),
        uri=path.as_uri(),
        data=b"",
        scope=Scope(org="o", user="other"),
        system_metadata={"approved": True, "scope": "o/u"},
    )
    with pytest.raises(PermissionDeniedError):
        admission.prepare(untrusted)
    good = admission.prepare(replace(untrusted, scope=SCOPE))
    assert good.image_input.original == png()


def test_spreadsheet_original_routes_to_document(tmp_path):
    path = tmp_path / "book.xlsx"
    path.write_bytes(b"not an image")
    admission = ImageAdmission(
        local_media_roots=[
            {"scope": {"org": "o", "user": "u"}, "root": str(tmp_path)},
        ]
    )
    with pytest.raises(ValidationError, match="DOCUMENT"):
        admission.prepare(replace(payload(), uri=path.as_uri(), data=b""))


@pytest.mark.parametrize(
    "image_format,mime", [("JPEG", "image/jpeg"), ("PNG", "image/png"), ("WEBP", "image/webp")]
)
def test_uploaded_static_formats_are_validated_without_frame_attribute_assumptions(
    image_format, mime,
):
    output = io.BytesIO()
    Image.new("RGB", (32, 24), "red").save(output, format=image_format)
    raw = replace(payload(), data=output.getvalue())
    admitted = ImageAdmission().prepare(raw)
    assert admitted.image_input.mime_type == mime
    assert admitted.image_input.original == raw.data
