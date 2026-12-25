# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Per-source date context shared by legacy and dynamic extraction."""

from datetime import UTC, datetime, timedelta

from jiuwen_memory.common.time_utils import (
    absolute_date_matches,
    local_calendar_date,
    relative_times,
)
from jiuwen_memory.common.type_def import MemoryUnit
from jiuwen_memory.construction.message_role import fence_role_content, message_role_of
from jiuwen_memory.construction.prompt_guard import CONTENT_MAX_UNIT_CHARS, truncate_unit_content


def observation_date(unit: MemoryUnit, *, allow_now: bool = True) -> str:
    explicit = str(unit.system_metadata.get("observation_date") or "").strip()
    if explicit:
        return explicit.split("T", 1)[0]
    message_time = unit.temporal.t_message
    if message_time is None or message_time.utcoffset() is None:
        if not allow_now:
            return ""
        message_time = datetime.now(UTC)
    if message_time.utcoffset() == timedelta(0):
        return local_calendar_date(message_time).isoformat()
    return message_time.date().isoformat()


def evidence_event_date(source: MemoryUnit, quote: str) -> str:
    """Only one supported date can anchor an event. Never infer the observation date."""
    anchor = observation_date(source, allow_now=False)
    try:
        observed = datetime.fromisoformat(anchor) if anchor else None
        relative = relative_times(quote)
        dates = list(absolute_date_matches(quote, observed))
        if len(relative) + len(dates) != 1:
            return ""
        if dates:
            day, month_only = dates[0]
            return "" if month_only else day.date().isoformat()
        period = relative[0]
        if not observed or (period.unit in {"month", "year"} and period.day is None):
            return ""
        return period.start(observed.date()).isoformat()
    except (ValueError, OverflowError):
        return ""


def observation_content(unit: MemoryUnit) -> str:
    """动态策略展示的正文。动作来源必须与展示内容完全一致。"""
    return truncate_unit_content(unit.content, limit=CONTENT_MAX_UNIT_CHARS)


def _format_unit_body(unit: MemoryUnit) -> str:
    truncated = observation_content(unit)
    role = message_role_of(unit)
    if not role:
        return truncated
    return f"[ROLE: {role}]\n{fence_role_content(truncated)}"


def observation_sources(
    units: list[MemoryUnit], source_prefix: str,
    *, date_prefix: str = "observation_date: {date}\n",
    labels: list[str] | None = None,
) -> str:
    unit_labels = labels if labels is not None else [unit.id for unit in units]
    return "\n".join(
        date_prefix.format(date=observation_date(unit))
        + source_prefix.format(
            unit_id=label,
            unit_content=_format_unit_body(unit),
        )
        for unit, label in zip(units, unit_labels, strict=True)
    )
