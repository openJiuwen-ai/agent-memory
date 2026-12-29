"""Stage whole-image text/visual vectors, then atomically publish one revision."""

from dataclasses import fields

from jiuwen_memory.common.embedder.base import EmbedderProducer
from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.image_preview import image_preview
from jiuwen_memory.common.ingest_cancellation import check_ingest_cancelled
from jiuwen_memory.common.type_def import MemoryUnit, Modality
from jiuwen_memory.common.type_def.image_evidence import ImageInput
from jiuwen_memory.common.vision_embedder import VisionEmbedderProducer, checked_vector
from jiuwen_memory.construction.extractor import ExtractorProducer
from jiuwen_memory.construction.index_builder import (
    IndexBuilder,
    IndexBuilderProducer,
    require_full_write_chain,
)
from jiuwen_memory.control.ingest_job import begin_ingest_write, record_ingest_ids
from jiuwen_memory.storage.media_revisions import MediaRevisionStore
from jiuwen_memory.storage.store_manager import StoreManagerProducer
from jiuwen_memory.storage.types import IndexRemoveMode, IndexWriteMode


class ImageIndexBuilder(IndexBuilder):
    def image_revision_port(self):
        return self._image_port

    def __init__(self, delegate, media, embedder, vision, discloser, query_parser, extractor):
        self.delegate, self.media = delegate, media
        self.embedder, self.vision = embedder, vision
        if Modality.IMAGE not in extractor.structured_modalities():
            raise ValidationError("image extractor must declare structured IMAGE support")
        self.extractor = extractor
        embedder.space()
        from jiuwen_memory.construction.image_projection import ImageProjection

        self.projection = ImageProjection(media, embedder, vision)
        self.discloser = discloser
        self.query_parser = query_parser
        from jiuwen_memory.construction.image_port_impl import DefaultImageRevisionPort

        self._image_port = DefaultImageRevisionPort(media, self.projection, query_parser, discloser)

    def owns_commit_boundary(self, units):
        return bool(units) and all(unit.source == Modality.IMAGE for unit in units)

    def operator_type(self):
        return self.delegate.operator_type()

    def health(self):
        self.delegate.health()

    def read_domain_store(self):
        return self.delegate.read_domain_store()

    def supported_write_modes(self):
        return self.delegate.supported_write_modes()

    def supported_write_modes_for(self, operation, modality):
        if modality == Modality.IMAGE:
            return self.supported_image_write_modes(operation)
        return self.delegate.supported_write_modes_for(operation, modality)

    def supported_image_write_modes(self, operation):
        """Image revision-specific modes; other modalities retain delegate semantics."""
        if operation == "build":
            return frozenset({IndexWriteMode.ALL})
        if operation == "update":
            return frozenset({IndexWriteMode.ALL, IndexWriteMode.FORWARD_ONLY,
                              IndexWriteMode.RETRIEVAL_ONLY})
        raise ValidationError("unknown image write operation")

    def build(self, units, *, mode=IndexWriteMode.ALL):
        for source in units:
            if source.source != Modality.IMAGE:
                self.delegate.build([source], mode=mode)
                continue
            if mode not in self.supported_image_write_modes("build"):
                raise ValidationError("new images require a complete revision write")
            extracted = self.extractor.extract([source])
            if len(extracted) != 1 or extracted[0].image_input is None:
                raise ValidationError("image extractor must return one trusted image unit")
            unit = extracted[0]
            trusted = unit.image_input
            if trusted.reuse_active:
                expected, committed = self.media.snapshot(unit.scope, unit.source_ref)
                if expected != trusted.expected:
                    from jiuwen_memory.common.errors import ConflictError

                    raise ConflictError("image source", unit.source_ref, "concurrent update")
            else:
                self.media.cache_analysis(unit.scope, trusted, unit.content)
                from jieba.analyse import extract_tags

                keywords = extract_tags(unit.content, topK=8)
                unit.tags = list(dict.fromkeys([*unit.tags, *keywords]))
                text_vector = checked_vector(
                    self.embedder.embed_query(unit.content), self.embedder.dimension()
                )
                image_vector = checked_vector(
                    self.vision.image(trusted.original), self.vision.dimension()
                )
                check_ingest_cancelled()
                committed = self.media.publish(
                    unit,
                    trusted,
                    trusted.expected,
                    text_vector=text_vector,
                    image_vector=image_vector,
                    vector_space=self.vision.space(),
                    text_vector_space=self.embedder.space(),
                    provenance_source=source,
                    before_publish=begin_ingest_write,
                    preview=image_preview(trusted.original),
                )
            for field in fields(MemoryUnit):
                setattr(source, field.name, getattr(committed, field.name))
            source.image_input = None
            record_ingest_ids(source.scope, [source.id])

    def update(self, units, *, mode=IndexWriteMode.ALL):
        import json

        from jiuwen_memory.common.errors import ConflictError

        for unit in units:
            if unit.source != Modality.IMAGE:
                self.delegate.update([unit], mode=mode)
                continue
            if mode not in self.supported_image_write_modes("update"):
                raise ValidationError("unsupported image update mode")
            if mode == IndexWriteMode.RETRIEVAL_ONLY:
                self._reencode(unit)
                continue
            expected, previous = self.media.snapshot(unit.scope, unit.source_ref)
            if previous is None or previous.system_metadata.get("media_revision") != (
                unit.system_metadata.get("media_revision")
            ):
                raise ConflictError("image edit", unit.id, "expected_revision mismatch")
            prefix = previous.assets[0].removesuffix("/original")
            attachment = json.loads(self.media.read_blob(unit.scope, f'{prefix}/analysis'))
            manifest = self.media.manifest(unit.scope, f'{prefix}/original')
            raw = self.media.read_blob(unit.scope, f'{prefix}/original')
            trusted = ImageInput(raw, manifest["mime_type"], manifest["sha256"], unit.source_ref)
            vector = attachment["text_vector"]
            text_space = attachment.get("text_vector_space")
            if unit.content != previous.content:
                text_space = self.embedder.space()
                vector = checked_vector(
                    self.embedder.embed_query(unit.content), self.embedder.dimension()
                )
            published = self.media.publish(
                unit,
                trusted,
                expected,
                text_vector=vector,
                image_vector=attachment["image_vector"],
                vector_space=attachment["vector_space"],
                text_vector_space=text_space,
                force_revision=True,
                preserve_previous=False,
                preview=image_preview(raw),
            )
            for field in fields(MemoryUnit):
                setattr(unit, field.name, getattr(published, field.name))

    def remove(self, units, *, mode=IndexRemoveMode.HARD):
        for unit in units:
            if unit.source == Modality.IMAGE:
                if mode == IndexRemoveMode.HARD:
                    self.media.delete(unit)
            else:
                self.delegate.remove([unit], mode=mode)

    def _reencode(self, unit):
        from jiuwen_memory.common.errors import ConflictError

        expected, current = self.media.snapshot(unit.scope, unit.source_ref)
        if current is None or current.system_metadata["media_revision"] != (
            unit.system_metadata["media_revision"]
        ):
            raise ConflictError("image rebuild", unit.id, "revision changed")
        manifest = self.media.manifest(unit.scope, current.assets[0])
        raw = self.media.read_blob(unit.scope, current.assets[0])
        trusted = ImageInput(raw, manifest["mime_type"], manifest["sha256"], current.source_ref)
        published = self.media.publish(
            current, trusted, expected,
            text_vector=checked_vector(self.embedder.embed_query(current.content),
                                       self.embedder.dimension()),
            image_vector=checked_vector(self.vision.image(raw), self.vision.dimension()),
            text_vector_space=self.embedder.space(), vector_space=self.vision.space(),
            force_revision=True, preserve_previous=False, preview=image_preview(raw),
        )
        for field in fields(MemoryUnit):
            setattr(unit, field.name, getattr(published, field.name))

    def rebuild(self):
        import json

        from jiuwen_memory.common.type_def.memory_codec import loads
        from jiuwen_memory.storage.media_revisions import encode

        self.delegate.rebuild()
        for scope in self.media.kv.scopes():
            for _key, raw in self.media.active_records(scope, 100000):
                unit = loads(encode(json.loads(raw)["unit"]))
                self._reencode(unit)


@IndexBuilderProducer.register("image_revision")
def _build(config):
    from jiuwen_memory.common.security.privacy.base import optional_privacy
    from jiuwen_memory.retrieval.discloser import DiscloserProducer
    from jiuwen_memory.retrieval.query_parser import QueryParserProducer

    if optional_privacy(config) is not None:
        raise ValidationError(
            "the configured privacy plugin does not support image revision storage"
        )

    manager = StoreManagerProducer.resolve(config)
    truth = manager.kv(config.get("kv_store", "default"))
    if not truth.media_revision_view:
        raise ValidationError("image revisions require the media_revision truth KV view")
    physical = manager.kv(config.get("media_kv_store", "media"))
    if truth.coordination_key() != physical.coordination_key():
        raise ValidationError("image truth view and media KV must use the same backend")
    delegate = require_full_write_chain(IndexBuilderProducer.dep(config, "delegate"))
    domain = delegate.read_domain_store()
    if domain is None:
        raise ValidationError("image revision truth requires a readable domain store")
    media = MediaRevisionStore(physical, **config.get("media_limits", {}))
    return ImageIndexBuilder(
        delegate,
        media,
        EmbedderProducer.dep(config, default="hashing"),
        VisionEmbedderProducer.dep(config, "vision_embedder"),
        DiscloserProducer.dep(config, default="structured"),
        QueryParserProducer.dep(config, default="simple"),
        ExtractorProducer.dep(config, "extractor", default="image_memory"),
    )
