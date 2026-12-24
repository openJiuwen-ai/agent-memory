"""Image admission inside Ingest; file authority comes solely from host bindings."""

import hashlib
import io
from dataclasses import replace

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security.protection.local_media import LocalMediaImports
from jiuwen_memory.common.type_def.image_evidence import ImageInput, canonical_source_ref


class ImageAdmission:
    def __init__(self, *, local_media_roots=None, max_bytes=20000000, max_pixels=40000000):
        if any(type(value) is not int or value <= 0 for value in (max_bytes, max_pixels)):
            raise ValidationError("image admission budgets must be positive")
        self.imports = LocalMediaImports(local_media_roots)
        self.max_bytes, self.max_pixels = max_bytes, max_pixels

    def prepare(self, payload):
        from PIL import Image

        # Ignore any caller-supplied ImageInput. Rebuild trust on every write.
        from jiuwen_memory.common.image_input import image_upload

        upload = image_upload.get()
        if upload is not None and payload.uri == upload[0] and payload.scope == upload[1]:
            uri, _scope, original = upload
        elif payload.uri:
            with self.imports.open_image(payload.uri, payload.scope) as (uri, stream):
                original = stream.read(self.max_bytes + 1)
        else:
            original, uri = payload.data, ""
        if not original or len(original) > self.max_bytes:
            raise ValidationError("image original exceeds the configured byte budget")
        try:
            with Image.open(io.BytesIO(original)) as image:
                if image.format not in {"JPEG", "PNG", "WEBP"}:
                    raise ValidationError("unsupported image format")
                if (
                    image.width * image.height > self.max_pixels
                    or getattr(image, "n_frames", 1) != 1
                ):
                    raise ValidationError("image exceeds pixel budget or is animated")
                mime = Image.MIME[image.format]
                image.verify()
        except (
            OSError,
            ValueError,
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
        ) as error:
            raise ValidationError("invalid image original") from error
        source = canonical_source_ref(payload.source_ref or uri or payload.id)
        trusted = ImageInput(original, mime, hashlib.sha256(original).hexdigest(), source)
        return replace(payload, image_input=trusted, source_ref=source)
