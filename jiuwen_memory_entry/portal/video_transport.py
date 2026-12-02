"""Query parsing shared by HTTP and SDK video transports."""

from urllib.parse import parse_qs

from jiuwen_memory.api import ValidationError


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
