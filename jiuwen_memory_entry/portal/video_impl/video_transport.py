"""Query parsing shared by HTTP and SDK video transports."""

from urllib.parse import parse_qs

from jiuwen_memory.api import ValidationError
from jiuwen_memory.api import VideoResourceError as VideoError


def resource_query(query, *, default_limit=20):
    values = parse_qs(query, keep_blank_values=True)
    filters = {"text", "project", "source", "agent", "category"}
    if values.keys() - (filters | {"offset", "limit"}) or any(
        len(items) != 1 for items in values.values()
    ):
        raise ValidationError("invalid video filters")
    try:
        offset = int(values.get("offset", [0])[0])
        limit = int(values.get("limit", [default_limit])[0])
    except ValueError:
        raise ValidationError("invalid video pagination") from None
    return offset, limit, {key: values[key][0] for key in filters if key in values}


def parse_range(header, size):
    if not header:
        return 0, size - 1, False
    try:
        if not header.startswith("bytes=") or "," in header:
            raise ValueError
        left, right = header[6:].split("-", 1)
        if not left:
            length = int(right)
            if length <= 0:
                raise ValueError
            start, end = max(0, size - length), size - 1
        else:
            start = int(left)
            end = min(int(right), size - 1) if right else size - 1
        if start < 0 or start >= size or end < start:
            raise ValueError
        return start, end, True
    except ValueError:
        raise VideoError(416, "invalid or unsupported video range") from None
