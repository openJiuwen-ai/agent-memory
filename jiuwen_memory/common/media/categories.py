"""Stable, single-choice categories for video resources."""

VIDEO_CATEGORIES = ("knowledge", "life", "entertainment", "other")


def video_category(value: object) -> str:
    """Older envelopes and unrecognized model categories belong to Other."""
    return value if isinstance(value, str) and value in VIDEO_CATEGORIES else "other"
