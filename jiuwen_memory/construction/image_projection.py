"""Whole-image projection only; no regions, entities or relationship graph."""

import json

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def import ParsedQuery
from jiuwen_memory.common.type_def.memory_codec import loads
from jiuwen_memory.common.type_def.retrieval_filter import is_retrieval_candidate
from jiuwen_memory.common.vision_embedder import checked_vector
from jiuwen_memory.storage.media_revisions import encode


class ImageProjection:
    def __init__(self, media, embedder, encoder, *, max_candidates=1000):
        self.media, self.embedder, self.encoder = media, embedder, encoder
        self.max_candidates = max_candidates

    def recall(self, scope, query, *, original=None, visual=False, parsed=None):
        if parsed is None:
            parsed = ParsedQuery(
                raw=query.text,
                rewritten=query.text,
                as_of=query.as_of,
                include_archived=query.include_archived,
            )
        records = []
        for _key, raw in self.media.iter_active_records(scope):
            record = json.loads(raw)
            unit = loads(encode(record["unit"]))
            if unit.scope != scope or not is_retrieval_candidate(
                unit, parsed, filters=query.filters,
            ):
                continue
            records.append((unit, record))
            if len(records) > self.max_candidates:
                raise ValidationError("image exact-recall capacity exceeded; narrow the scope")
        if not records:
            return []
        if visual and original is not None:
            vector = checked_vector(self.encoder.image(original), self.encoder.dimension())
        elif visual:
            vector = checked_vector(self.encoder.text(query.text), self.encoder.dimension())
        else:
            vector = checked_vector(
                self.embedder.embed_query(query.text), self.embedder.dimension()
            )
        result = []
        for unit, record in records:
            revision = unit.system_metadata["media_revision"]
            if revision != record["active_revision"]:
                raise ValidationError("image body revision does not match active revision")
            prefix = f"/media/assets/{record['asset_id']}/revisions/{revision}"
            attachment = json.loads(self.media.read_blob(scope, f'{prefix}/analysis'))
            use_visual = visual
            if use_visual and attachment["vector_space"] != self.encoder.space():
                raise ValidationError("image visual embedding space changed; rebuild required")
            if not use_visual and attachment.get("text_vector_space") != self.embedder.space():
                raise ValidationError("image text embedding space changed; rebuild required")
            saved = checked_vector(
                attachment["image_vector" if use_visual else "text_vector"], len(vector)
            )
            score = sum(a * b for a, b in zip(vector, saved))
            if not use_visual and query.text.casefold() in unit.content.casefold():
                score += 1.0
            result.append((unit, score))
        return sorted(result, key=lambda item: (-item[1], item[0].id))[: query.top_k]

    def original(self, unit, expected_revision, *, preview=False):
        _, active = self.media.snapshot(unit.scope, unit.source_ref)
        invalid_request = (
            active is None
            or active.id != unit.id
            or active.system_metadata["media_revision"] != expected_revision
            or unit.system_metadata["media_revision"] != expected_revision
        )
        if (
            invalid_request
        ):
            from jiuwen_memory.common.errors import ConflictError

            raise ConflictError("image original", unit.id, "body revision changed")
        asset_id = unit.system_metadata["media_asset_id"]
        key = f"/media/assets/{asset_id}/revisions/{expected_revision}/original"
        if unit.assets != [key]:
            raise ValidationError("image asset reference does not match body revision")
        if preview:
            key = f"{key.removesuffix('/original')}/preview"
        return self.media.read_blob(unit.scope, key)
