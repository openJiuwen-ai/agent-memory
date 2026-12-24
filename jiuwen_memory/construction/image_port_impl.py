"""Default image revision port, encapsulating the private exact projection."""
from jiuwen_memory.common.image_input import prepare_image_snapshot
from jiuwen_memory.common.type_def import ScoredMemoryUnit
from jiuwen_memory.construction.image_revision import ImageRevisionPort
from jiuwen_memory.retrieval.types import RetrievalResult


class DefaultImageRevisionPort(ImageRevisionPort):
    def __init__(self, media, projection, parser, discloser):
        self._media, self._projection = media, projection
        self._parser, self._discloser = parser, discloser

    def prepare_image_snapshot(self, payload):
        return prepare_image_snapshot(payload, self._media)

    def original(self, unit, expected_revision, *, preview=False):
        return self._projection.original(unit, expected_revision, preview=preview)

    def recall(self, scope, query, *, original=None):
        mode = query.extensions.get("image_recall", "native")
        if mode == "visual":
            from jiuwen_memory.common.type_def import ParsedQuery

            parsed = ParsedQuery(raw=query.text, rewritten=query.text,
                                 as_of=query.as_of, include_archived=query.include_archived)
        else:
            parsed = self._parser.parse(query)
        from jiuwen_memory.common.type_def.hierarchy_query import HierarchyQuery

        hierarchy = HierarchyQuery.from_query(query)
        parsed.hierarchy_kind = hierarchy.hierarchy_kind
        parsed.hierarchy_role = hierarchy.hierarchy_role
        parsed.span_start, parsed.span_end = hierarchy.span_start, hierarchy.span_end
        parsed.extensions = dict(query.extensions)
        matches = []
        if mode != "visual" and query.text.strip():
            matches.append(self._projection.recall(scope, query, visual=False, parsed=parsed))
        if mode in {"visual", "hybrid"}:
            matches.append(self._projection.recall(
                scope, query, original=original, visual=True, parsed=parsed,
            ))
        units, scores = {}, {}
        for channel in matches:
            for rank, (unit, _score) in enumerate(channel, 1):
                units[unit.id] = unit
                scores[unit.id] = scores.get(unit.id, 0.0) + 1 / (60 + rank)
        ranked = sorted(scores, key=lambda uid: (-scores[uid], uid))[:query.top_k]
        candidates = [ScoredMemoryUnit(unit=units[uid], score=scores[uid]) for uid in ranked]
        return RetrievalResult(items=self._discloser.disclose(
            parsed, candidates, {}, query.disclosure, query.max_tokens,
        ))
