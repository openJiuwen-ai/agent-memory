# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deterministic and optional LLM extraction of event-time query windows."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum

from jiuwen_memory.common.llm.base import LLM
from jiuwen_memory.common.time_utils import (
    ENGLISH_MONTH_PATTERN,
    ENGLISH_MONTHS,
    YEAR_MONTH_RANGE,
    local_calendar_boundary,
    match_date_range,
    next_month,
    relative_time_window,
)

from .model import EventTimePrecision

logger = logging.getLogger(__name__)

_TIME_EXTRACTION_PROMPT = """You are a time extraction expert. Analyze the user's query and
extract an event-time constraint that can narrow the schema-memory search window.

User query: {query}
Current UTC time (for resolving relative expressions): {current_time}

Return exactly one JSON object with exactly these fields:
{{"has_time": boolean, "start": "ISO-8601-or-empty", "end": "ISO-8601-or-empty",
  "precision": "unknown|year|month|day|datetime"}}

Rules:
1. Resolve explicit years, months, dates, datetimes, and unambiguous relative expressions against
   current UTC time.
2. start/end define a UTC half-open interval [start, end). A year covers Jan 1 through the next
   Jan 1; a month covers its first day through the next month; a day ends at the next day.
3. Preserve the precision expressed by the query. Do not invent a day for a year/month query.
4. If the query contains no usable event-time constraint, set has_time=false and both bounds empty.
5. Never invent a time. When uncertain, return no constraint so retrieval can proceed safely.
6. Output JSON only, without markdown or commentary.
"""


class TemporalIntentSource(str, Enum):
    """Origin of a detected temporal constraint."""

    NONE = "none"
    EXPLICIT = "explicit"
    RULE = "rule"
    LLM = "llm"


@dataclass(frozen=True, slots=True)
class ExtractedTimeWindow:
    """UTC half-open event-time interval with the user's original precision."""

    start: datetime | None = None
    end: datetime | None = None
    precision: EventTimePrecision = EventTimePrecision.UNKNOWN
    source: TemporalIntentSource = TemporalIntentSource.NONE

    @property
    def found(self) -> bool:
        return self.start is not None or self.end is not None


class SchemaTimeExtractor:
    """Extract a UTC half-open event-time window from natural language."""

    def __init__(
        self,
        llm: LLM | None = None,
        *,
        llm_enabled: bool = False,
        min_window_days: float = 0.0,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._llm = llm
        self._llm_enabled = bool(llm_enabled)
        self._min_window = max(0.0, float(min_window_days))
        self._local_calendar = now is None
        self._now = now or (lambda: datetime.now(UTC))

    def extract(self, text: str) -> ExtractedTimeWindow:
        now = _aware(self._now())
        result = _rule_based(str(text or ""), now, local_calendar=self._local_calendar)
        if not result.found and self._llm_enabled and self._llm is not None:
            result = self._extract_with_llm(text, now)
        return self._enforce_min_window(result)

    def _extract_with_llm(self, text: str, now: datetime) -> ExtractedTimeWindow:
        prompt = _TIME_EXTRACTION_PROMPT.format(query=text, current_time=now.isoformat())
        try:
            raw = self._llm.generate(prompt, temperature=0)
            data = json.loads(raw)
            expected = {"has_time", "start", "end", "precision"}
            if not isinstance(data, dict) or set(data) != expected:
                return ExtractedTimeWindow()
            if data["has_time"] is not True:
                return ExtractedTimeWindow()
            start = _parse_datetime(data["start"])
            end = _parse_datetime(data["end"])
            if start is None and end is None:
                return ExtractedTimeWindow()
            if start is not None and end is not None and start >= end:
                return ExtractedTimeWindow()
            precision = EventTimePrecision(str(data["precision"]))
            return ExtractedTimeWindow(start, end, precision, TemporalIntentSource.LLM)
        except (TypeError, ValueError) as exc:
            logger.warning("schema temporal LLM time extraction rejected: %s", exc)
            return ExtractedTimeWindow()
        except Exception as exc:
            logger.warning(
                "schema temporal LLM time extraction failed: %s",
                exc,
                exc_info=True,
            )
            return ExtractedTimeWindow()

    def _enforce_min_window(self, result: ExtractedTimeWindow) -> ExtractedTimeWindow:
        if not result.found or self._min_window <= 0:
            return result
        if result.start is None or result.end is None:
            return result
        minimum = timedelta(days=self._min_window)
        if result.end - result.start >= minimum:
            return result
        midpoint = result.start + (result.end - result.start) / 2
        return ExtractedTimeWindow(
            midpoint - minimum / 2,
            midpoint + minimum / 2,
            result.precision,
            result.source,
        )


def _rule_based(text: str, now: datetime, *, local_calendar: bool) -> ExtractedTimeWindow:
    absolute = _absolute_range(text)
    if absolute.found:
        # Absolute rules produce calendar dates, including mixed-precision ISO ranges.
        # Resolve the exclusive end separately because the UTC offsets may differ.
        if absolute.start is not None and absolute.end is not None:
            return ExtractedTimeWindow(
                local_calendar_boundary(absolute.start),
                local_calendar_boundary(absolute.end),
                absolute.precision,
                absolute.source,
            )
        return absolute
    relative = relative_time_window(text, now, local_calendar=local_calendar, extended=True)
    if relative is None:
        return ExtractedTimeWindow()
    start, end, precision = relative
    return ExtractedTimeWindow(start, end, EventTimePrecision(precision), TemporalIntentSource.RULE)


def _absolute_range(text: str) -> ExtractedTimeWindow:
    range_match = YEAR_MONTH_RANGE.search(text)
    if range_match:
        try:
            start = _month_or_year_start(range_match.group("sy"), range_match.group("sm"))
            end_start = _month_or_year_start(range_match.group("ey"), range_match.group("em"))
            # end 计算须同在 try 内：区间右端 9999 年经 next_month/_next_year
            # 越界（year 10000）抛 ValueError，与非法年月走同一空窗回落。
            end = next_month(end_start) if range_match.group("em") else _next_year(end_start)
        except (ValueError, OverflowError):
            # 非法年月（如「2026年13月」）或年份越界（如「2020年到9999年」）：
            # 与单日期 chinese 分支同构，返回空窗不下推时间约束，而非让异常
            # 穿透使本次检索整体降级。
            return ExtractedTimeWindow()
        precision = EventTimePrecision.YEAR
        if range_match.group("sm") or range_match.group("em"):
            precision = EventTimePrecision.MONTH
        return ExtractedTimeWindow(start, end, precision, TemporalIntentSource.RULE)

    date_range = match_date_range(text)
    if date_range:
        start, start_precision = _parse_partial_date(date_range.group("start"))
        end_start, end_precision = _parse_partial_date(date_range.group("end"))
        if start is None or end_start is None:
            return ExtractedTimeWindow()
        try:
            end = _exclusive_end(end_start, end_precision)
        except (ValueError, OverflowError):
            return ExtractedTimeWindow()
        if start >= end:
            return ExtractedTimeWindow()
        precision = (
            start_precision if start_precision == end_precision else EventTimePrecision.UNKNOWN
        )
        return ExtractedTimeWindow(start, end, precision, TemporalIntentSource.RULE)

    chinese = re.search(
        r"(?<!\d)(?P<year>\d{4})\s*年"
        r"(?:\s*(?P<month>\d{1,2})\s*月)?"
        r"(?:\s*(?P<day>\d{1,2})\s*(?:日|号))?",
        text,
    )
    if chinese:
        try:
            start, precision = _date_parts(
                int(chinese.group("year")),
                int(chinese.group("month")) if chinese.group("month") else None,
                int(chinese.group("day")) if chinese.group("day") else None,
            )
            # 排他端计算同在 try 内：9999 年 12 月经 next_month 越界
            # （year 10000）抛 ValueError，同样空窗回落。
            end = _exclusive_end(start, precision)
        except (ValueError, OverflowError):
            return ExtractedTimeWindow()
        return ExtractedTimeWindow(
            start,
            end,
            precision,
            TemporalIntentSource.RULE,
        )

    iso = re.search(r"(?<!\d)(\d{4}-\d{2}(?:-\d{2})?)(?!\d)", text)
    if iso:
        start, precision = _parse_partial_date(iso.group(1))
        if start is not None:
            try:
                # 排他端计算：9999-12-31 经 _exclusive_end 越过 datetime.max
                # 抛 OverflowError（DAY 精度走加法），同样空窗回落。
                end = _exclusive_end(start, precision)
            except (ValueError, OverflowError):
                return ExtractedTimeWindow()
            return ExtractedTimeWindow(
                start,
                end,
                precision,
                TemporalIntentSource.RULE,
            )

    english = _english_absolute_date(text)
    if english.found:
        return english

    year = re.search(r"(?<![\d-])((?:19|20|21)\d{2})(?![\d-])", text)
    if year:
        start = datetime(int(year.group(1)), 1, 1, tzinfo=UTC)
        return ExtractedTimeWindow(
            start,
            _next_year(start),
            EventTimePrecision.YEAR,
            TemporalIntentSource.RULE,
        )
    return ExtractedTimeWindow()


def _english_absolute_date(text: str) -> ExtractedTimeWindow:
    patterns = (
        (
            rf"\b(?P<month>{ENGLISH_MONTH_PATTERN})\.?\s+"
            r"(?P<day>\d{1,2})(?:st|nd|rd|th)?(?:\s*,)?\s+"
            r"(?P<year>\d{4})\b"
        ),
        (
            r"\b(?P<day>\d{1,2})(?:st|nd|rd|th)?\s+"
            rf"(?P<month>{ENGLISH_MONTH_PATTERN})\.?(?:\s*,)?\s+"
            r"(?P<year>\d{4})\b"
        ),
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match is None:
            continue
        try:
            start, precision = _date_parts(
                int(match.group("year")),
                ENGLISH_MONTHS[match.group("month").casefold()],
                int(match.group("day")),
            )
            # 排他端计算同在 try 内：英文日期允许 9999 年（Dec 31, 9999 经 DAY
            # 精度加法越界 OverflowError、December 9999 经 next_month 越界
            # ValueError），与 chinese/iso 分支同构空窗回落。
            end = _exclusive_end(start, precision)
        except (KeyError, ValueError, OverflowError):
            return ExtractedTimeWindow()
        return ExtractedTimeWindow(
            start,
            end,
            precision,
            TemporalIntentSource.RULE,
        )

    month = re.search(
        rf"\b(?P<month>{ENGLISH_MONTH_PATTERN})\.?\s+(?P<year>\d{{4}})\b",
        text,
        flags=re.IGNORECASE,
    )
    if month is None:
        return ExtractedTimeWindow()
    try:
        start, precision = _date_parts(
            int(month.group("year")),
            ENGLISH_MONTHS[month.group("month").casefold()],
            None,
        )
        # 排他端计算同在 try 内：December 9999 经 next_month 越界抛
        # ValueError，与 chinese/iso 分支同构空窗回落。
        end = _exclusive_end(start, precision)
    except (KeyError, ValueError, OverflowError):
        return ExtractedTimeWindow()
    return ExtractedTimeWindow(
        start,
        end,
        precision,
        TemporalIntentSource.RULE,
    )


def _date_parts(
    year: int,
    month: int | None,
    day: int | None,
) -> tuple[datetime, EventTimePrecision]:
    if day is not None:
        return datetime(year, month or 1, day, tzinfo=UTC), EventTimePrecision.DAY
    if month is not None:
        return datetime(year, month, 1, tzinfo=UTC), EventTimePrecision.MONTH
    return datetime(year, 1, 1, tzinfo=UTC), EventTimePrecision.YEAR


def _month_or_year_start(year: str, month: str | None) -> datetime:
    return datetime(int(year), int(month or 1), 1, tzinfo=UTC)


def _parse_partial_date(value: str) -> tuple[datetime | None, EventTimePrecision]:
    try:
        if value.endswith(("日", "号")):
            year, month, day = re.split("[年月]", value[:-1])
            return datetime(int(year), int(month), int(day), tzinfo=UTC), EventTimePrecision.DAY
        # strptime 也接受不补零的月、日，先限定 ISO 端点的字段宽度。
        if not re.fullmatch(r"\d{4}-\d{2}(?:-\d{2})?", value):
            return None, EventTimePrecision.UNKNOWN
        if len(value) == 7:
            parsed = datetime.strptime(value, "%Y-%m").replace(tzinfo=UTC)
            return parsed, EventTimePrecision.MONTH
        parsed = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
        return parsed, EventTimePrecision.DAY
    except ValueError:
        return None, EventTimePrecision.UNKNOWN


def _exclusive_end(start: datetime, precision: EventTimePrecision) -> datetime:
    if precision is EventTimePrecision.YEAR:
        return _next_year(start)
    if precision is EventTimePrecision.MONTH:
        return next_month(start)
    if precision is EventTimePrecision.DAY:
        return start + timedelta(days=1)
    return start + timedelta(microseconds=1)


def _next_year(value: datetime) -> datetime:
    return value.replace(year=value.year + 1)


def _parse_datetime(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    normalized = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    try:
        return _aware(datetime.fromisoformat(normalized))
    except ValueError:
        return None


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
