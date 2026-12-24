"""Whole-image hits use the native retrieval result without grouping or graph details."""

from dataclasses import replace


def fuse_images(native, images, top_k):
    items, scores = {}, {}
    for channel in (native, images):
        for rank, item in enumerate(channel.items, 1):
            items.setdefault(item.unit_id, item)
            scores[item.unit_id] = scores.get(item.unit_id, 0.0) + 1 / (60 + rank)
    return replace(
        native,
        items=[
            replace(items.get(key), score=scores.get(key))
            for key in sorted(scores, key=lambda key: (-scores[key], key))[:top_k]
        ],
        trajectory=[*native.trajectory, *images.trajectory],
        errors=[*native.errors, *images.errors],
    )


def bound_image_budget(result, max_tokens, *, adaptive=False):
    """Allocate one final payload budget after fusion, using actual final rank.

    Four characters per token matches the structured discloser's estimate.
    A minimum summary that cannot fit is clipped; no higher disclosure level is
    claimed for that item. Unselected variants are not returned outside budget.
    """
    from jiuwen_memory.retrieval.types import DisclosureLevel

    if max_tokens is None:
        if not adaptive:
            return result
        return replace(result, items=[replace(
            item, level=(DisclosureLevel.L1 if index == 0 and item.overview
                         else DisclosureLevel.L0),
        ) for index, item in enumerate(result.items)])
    remaining = max(0, max_tokens) * 4
    values = []
    for item in result.items:
        abstract = (item.abstract or "")[:remaining]
        remaining -= len(abstract)
        values.append(dict(abstract=abstract, overview="", content="", level=DisclosureLevel.L0))
    for index, item in enumerate(result.items):
        target = item.level
        if adaptive:
            target = DisclosureLevel.L2 if index == 0 else DisclosureLevel.L1
        if target in {DisclosureLevel.L1, DisclosureLevel.L2}:
            overview = item.overview or ""
            if overview and len(overview) <= remaining:
                values[index].update(overview=overview, level=DisclosureLevel.L1)
                remaining -= len(overview)
                content = item.content or ""
                if target == DisclosureLevel.L2 and content and len(content) <= remaining:
                    values[index].update(content=content, level=DisclosureLevel.L2)
                    remaining -= len(content)
    return replace(result, items=[replace(item, **value)
                                 for item, value in zip(result.items, values)])
