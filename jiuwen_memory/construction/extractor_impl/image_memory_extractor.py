"""Convert one whole-image envelope into exactly one episodic memory."""

from copy import deepcopy

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def import MemoryTier, Modality, Segment
from jiuwen_memory.common.type_def.image_evidence import MEDIA_KEYS, asset_identity
from jiuwen_memory.common.type_def.image_evidence_codec import decode_image_content
from jiuwen_memory.construction.base import OperatorType
from jiuwen_memory.construction.extractor import Extractor, ExtractorProducer


class ImageMemoryExtractor(Extractor):
    def operator_type(self):
        return OperatorType.EXTRACTOR

    def health(self):
        return None

    def structured_modalities(self):
        return frozenset({Modality.IMAGE})

    def extract(self, units, *, context=None):
        result = []
        for source in units:
            trusted = source.image_input
            if source.source != Modality.IMAGE or trusted is None:
                raise ValidationError("image extraction requires trusted whole-image input")
            attachment = decode_image_content(source.content)
            unit = deepcopy(source)
            unit.id = asset_identity(source.scope, trusted.source_ref)
            unit.tier = MemoryTier.EPISODIC
            unit.segments = [Segment(content=attachment["content"], source=Modality.IMAGE)]
            unit.source_ref = trusted.source_ref
            unit.provenance = [source.id]
            unit.entities = []
            for key in MEDIA_KEYS | {"expected_revision"}:
                unit.system_metadata.pop(key, None)
            unit.system_metadata.update(pipeline="image", origin="inferred")
            result.append(unit)
        return result


@ExtractorProducer.register("image_memory")
def _build(config):
    return ImageMemoryExtractor()
