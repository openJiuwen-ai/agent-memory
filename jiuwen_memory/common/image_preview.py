"""Bounded display previews; original evidence and its digest remain unchanged."""

import io

from jiuwen_memory.common.errors import ValidationError


def image_preview(original: bytes, *, max_edge=1600, max_bytes=512 * 1024) -> bytes:
    """Return a JPEG preview within both pixel and encoded byte budgets."""
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(original)) as source:
        image = ImageOps.exif_transpose(source)
        if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
            rgba = image.convert("RGBA")
            image = Image.new("RGB", rgba.size, "white")
            image.paste(rgba, mask=rgba.getchannel("A"))
        else:
            image = image.convert("RGB")
        image.thumbnail((max_edge, max_edge))
        while True:
            for quality in (85, 70, 55):
                output = io.BytesIO()
                image.save(output, format="JPEG", quality=quality, optimize=True)
                if output.tell() <= max_bytes:
                    return output.getvalue()
            if min(image.size) <= 64:
                raise ValidationError("image preview exceeds the byte budget")
            image.thumbnail((max(1, image.width * 3 // 4), max(1, image.height * 3 // 4)))
