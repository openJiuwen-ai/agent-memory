"""Image recall coordination inside the existing Engine query flow."""

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def import Modality, RawPayload


def recall_images(builder, ingestor, scope, query):
    mode = query.extensions.get("image_recall", "native")
    uri = query.extensions.get("image_query_uri", "")
    if mode not in {"native", "visual", "hybrid"} or not isinstance(uri, str):
        raise ValidationError("invalid image recall mode or query URI")
    if uri and mode == "native":
        raise ValidationError("image_query_uri requires visual or hybrid recall")
    if any(
        key in query.extensions for key in ("image_groups", "image_group_by_asset", "image_details")
    ):
        raise ValidationError("removed image grouping/detail option requires migration")
    original = None
    if uri:
        admitted = ingestor.prepare_image_query(
            RawPayload(scope=scope, modality=Modality.IMAGE, uri=uri)
        )
        original = admitted.image_input.original
    return builder.recall(scope, query, original=original)
