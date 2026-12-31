# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""记忆时间的公共解释规则：公共转换与部署日历边界，不改写输入值。"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, timezone

# 绝对日期共享规则：查询侧解析时间窗与写入侧抽取事件时间用同一份正则，
# 保证同一自然年内、同一日期字符串在两侧解析到同一天——这是时间窗能命中的前提。
# 两种形态：带年（2026年6月8日 / 2026-06-08 / 2026/6/8 / 2025年的6月8日）；无年
# （6月8日/6月8号）。带年形态容忍「年」与月日之间的「的」/逗号/空白——否则显式
# 年份掉进无年形态会被 now.year 静默顶替为错年。无年形态前置断言排除数字与「年」：
# 不吃相邻数字、不把「2026年13月1日」这类非法带年日期截成「13月1日」重新解释；
# 尾部不断言数字——「6月8日14点」的日期提取不受后接时间数字影响（带年形态经
# 回溯本就能命中，两形态行为一致）。
YEAR_MONTH_SEPARATORS = "的，,：:（(【[「『"
YEAR_MONTH_RANGE = re.compile(
    r"(?P<sy>\d{4})\s*年(?:\s*(?P<sm>\d{1,2})\s*月)?"
    r"\s*(?:至|到|—|-|~|～)\s*"
    r"(?P<ey>\d{4})\s*年(?:\s*(?P<em>\d{1,2})\s*月)?"
)
# 先保留两端完整的数字和连字符，再由时序提取器校验格式和日历日期。
# 即使端点有误，主解析器也不能退回到另一端的单日过滤。
_ISO_RANGE_ENDPOINT = r"\d{4,}-[\d-]+"
ISO_DATE_RANGE = re.compile(
    rf"(?<!\d)(?P<start>{_ISO_RANGE_ENDPOINT})\s*(?:至|到|—|~|～)\s*"
    rf"(?P<end>{_ISO_RANGE_ENDPOINT})"
)
_CHINESE_RANGE_DAY = r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*[日号]"
_CHINESE_DATE_RANGE = re.compile(
    rf"(?<!\d)(?P<start>{_CHINESE_RANGE_DAY})\s*(?:至|到|—|-|~|～)\s*"
    rf"(?P<end>{_CHINESE_RANGE_DAY})"
)
_DATE_SEPARATOR = r"[的，,\s]*"
_ABSOLUTE_DATE_PATTERNS = (
    re.compile(rf"(?<!\d)(\d{{4}})[-/年]{_DATE_SEPARATOR}(\d{{1,2}})[-/月]"
        rf"{_DATE_SEPARATOR}(\d{{1,2}})(?:[日号])?(?!\d)"),
    re.compile(r"(?<![\d年])(\d{1,2})月(\d{1,2})[日号]"),
)
_ABSOLUTE_MONTH_PATTERN = re.compile(
    rf"(?<![\d年])(?:(\d{{4}})年{_DATE_SEPARATOR})?(\d{{1,2}})月"
    rf"(?!龄|\d|{_DATE_SEPARATOR}\d+\s*[日号])"
)


def match_date_range(text: str) -> re.Match[str] | None:
    """两端都写明日期时交给时序检索，避免主解析器只选中某一天。"""
    return ISO_DATE_RANGE.search(text) or _CHINESE_DATE_RANGE.search(text)


def _has_year_prefix(text: str, position: int) -> bool:
    """仅回看紧邻月份的分隔符，避免为每个月份重扫全文。"""
    while position:
        char = text[position - 1]
        if char not in YEAR_MONTH_SEPARATORS and not char.isspace():
            return char == "年"
        position -= 1
    return False


def as_utc(value: datetime) -> datetime:
    """无时区时间按 UTC 解释；有时区时间保留实际时刻，比较保留微秒。"""
    if value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def local_calendar_boundary(value: datetime) -> datetime:
    """Interpret a wall-clock boundary in the deployment timezone and return its UTC instant."""
    wall = value.replace(tzinfo=None)
    try:
        return wall.astimezone(UTC)
    except (OSError, OverflowError, ValueError):
        # Windows 本地时间函数无法处理部分 1970 年以前的时刻。
        try:
            return wall.replace(tzinfo=_standard_zone()).astimezone(UTC)
        except OverflowError:
            return wall.replace(tzinfo=UTC)


def calendar_label_date(value: datetime, original: object = None) -> date:
    """Prefer the original calendar label over a potentially lossy midnight conversion."""
    if isinstance(original, str):
        try:
            return date.fromisoformat(original)
        except ValueError:
            pass
    instant = as_utc(value)
    if instant.time() == datetime.min.time():
        return instant.date()
    day = local_calendar_date(instant)
    # Older local-midnight records lack the label. A DST gap can map the next
    # midnight back into this evening. Only advance on an exact boundary match.
    if day < date.max:
        following = day + timedelta(days=1)
        if local_calendar_boundary(datetime.combine(following, datetime.min.time())) == instant:
            return following
    return day


def _standard_zone() -> timezone:
    """平台无法提供历史偏移时，使用部署进程的标准时差。"""
    return timezone(-timedelta(seconds=time.timezone))


def local_calendar_date(value: datetime) -> date:
    """Return the deployment date of an aware instant, including pre-epoch messages."""
    try:
        return value.astimezone().date()
    except (OSError, OverflowError, ValueError):
        try:
            return value.astimezone(_standard_zone()).date()
        except OverflowError:
            return value.date()


def epoch_ms(value: datetime) -> int:
    """按公共时间规则投影为 epoch 毫秒；缺值与哨兵由调用方处理。"""
    return int(as_utc(value).timestamp() * 1000)


_MONTH_NAMES = (
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december",
)
ENGLISH_MONTHS = {
    alias: number for number, name in enumerate(_MONTH_NAMES, 1) for alias in (name, name[:3])
}
ENGLISH_MONTHS["sept"] = 9
ENGLISH_MONTH_PATTERN = "|".join(sorted(ENGLISH_MONTHS, key=len, reverse=True))
# “next year may ...” 常表示可能性，不据此缩窄到五月。
_RELATIVE_MONTH = rf"(?!may\b)(?:{ENGLISH_MONTH_PATTERN})\b\.?"
_DAYS = {
    "前天": -2, "day before yesterday": -2, "昨天": -1, "昨日": -1, "yesterday": -1,
    "今天": 0, "今日": 0, "刚才": 0, "刚刚": 0, "today": 0, "just now": 0,
    "明天": 1, "day after tomorrow": 2, "tomorrow": 1,
}
_OFFSETS = {"上上": -2, "上": -1, "去": -1, "last": -1, "下下": 2, "下": 1, "明": 1, "next": 1}
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WEEKDAY = "|".join(_WEEKDAYS)
_DAY_PATTERN = "|".join(word if not word.isascii() else rf"\b{word}\b" for word in _DAYS)
# 先匹配具体星期和月日，避免将 “last week on Friday” 再拆成 “last week”。
_RELATIVE = re.compile(
    rf"(?P<day>{_DAY_PATTERN})"
    rf"|\blast\s+(?P<previous>{_WEEKDAY})\b"
    r"|(?<![上下])(?P<direction>上上?|下下?|本|这)(?:个?星期|周)(?P<weekday>[一二三四五六日天末])?"
    r"|\b(?P<week>last|next|this) week"
    rf"(?:(?P<end>end)|(?:\s+on)?\s+(?P<name>{_WEEKDAY})|(?!\s+on\b))\b"
    r"|(?P<month>上|下|这|本)个?月(?:\s*(?P<number>\d{1,2})[号日])?"
    rf"|(?P<year>去|今|明)年(?:[{re.escape(YEAR_MONTH_SEPARATORS)}\s]*"
    r"(?P<ym>\d{1,2})\s*月(?:\s*(?P<ymd>\d{1,2})[号日])?)?"
    rf"|\b(?:(?P<before>{_RELATIVE_MONTH})\s*(?:,\s*)?(?:of\s+)?)?"
    r"(?P<english>last|next|this)\s+(?P<unit>month|year)\b"
    rf"(?:\s*(?:,\s*)?(?:in\s+)?(?P<after>{_RELATIVE_MONTH}))?",
    re.IGNORECASE | re.ASCII,
)


@dataclass(frozen=True, slots=True)
class RelativeTime:
    """同一指代可有不同原文，匹配来源时只比较日历单位、偏移及指定日。"""

    phrase: str = field(compare=False)
    unit: str
    offset: int
    day: int | None = None  # 星期从周一 0 起，月内日从 1 起
    month: int | None = None  # 相对年指定的月份

    @property
    def precision(self) -> str:
        """实体属性的最小精度。周和周末没有指定某一天时按月校验。"""
        if self.unit == "day" or self.day is not None:
            return "day"
        if self.unit == "year" and self.month is None:
            return "year"
        return "month"

    def start(self, observed: date) -> date:
        """返回日历起点。调用方决定是否保留整段、降低精度或仅用起点索引。"""
        if self.unit == "day":
            return observed + timedelta(days=self.offset)
        if self.unit == "last_weekday":
            days_back = (observed.weekday() - (self.day or 0)) % 7 or 7
            return observed - timedelta(days=days_back)
        if self.unit in {"week", "weekend"}:
            weekday = 5 if self.unit == "weekend" else self.day or 0
            return observed + timedelta(weeks=self.offset, days=weekday - observed.weekday())
        day = 1 if self.day is None else self.day
        if self.unit == "month":
            return _month_start(observed, self.offset).replace(day=day)
        return date(observed.year + self.offset, 1 if self.month is None else self.month, day)


def _relative_time(match: re.Match[str]) -> RelativeTime:
    phrase = match.group()
    if match["day"]:
        return RelativeTime(phrase, "day", _DAYS[phrase.casefold()])
    if match["previous"]:
        return RelativeTime(phrase, "last_weekday", -1, _WEEKDAYS.index(match["previous"].lower()))
    prefix = match["direction"] or match["english"] or match["week"] or phrase[0]
    offset = _OFFSETS.get(prefix.lower(), 0)
    if match["english"]:
        unit = match["unit"].lower()
        name = (match["before"] or match["after"] or "").lower().rstrip(".")
        month = ENGLISH_MONTHS.get(name) if unit == "year" else None
        return RelativeTime(phrase, unit, offset, month=month)
    if match["year"]:
        month = int(match["ym"]) if match["ym"] else None
        day = int(match["ymd"]) if match["ymd"] else None
        return RelativeTime(phrase, "year", offset, day, month)
    if match["month"]:
        number = match["number"]
        return RelativeTime(phrase, "month", offset, int(number) if number else None)
    if match["end"] or match["weekday"] == "末":
        return RelativeTime(phrase, "weekend", offset)
    day = None
    if match["weekday"]:
        day = "一二三四五六日".index(match["weekday"].replace("天", "日"))
    elif match["name"]:
        day = _WEEKDAYS.index(match["name"].lower())
    return RelativeTime(phrase, "week", offset, day)


def relative_times(text: str) -> list[RelativeTime]:
    """按原文顺序返回互不重叠的时间指代，不隐式取当前日期。"""
    return [_relative_time(match) for match in _RELATIVE.finditer(text)]


# 仅用于检查时间信息是否丢失。以下原文提示不参与日期推算。
_TIME_HINT = re.compile(
    rf"\b(?:tonight|(?:next|this)\s+(?:{_WEEKDAY})|"
    r"(?:\d+|one|two|three|four|five|six|seven)\s+"
    r"(?P<unit>day|week|month|year)s?\s+ago)\b", re.IGNORECASE | re.ASCII,
)


def relative_time_markers(text: str) -> Iterator[tuple[str, str]]:
    """返回需保留的相对时间原文及最低精度，含无法安全推算具体日期的提示。"""
    for item in relative_times(text):
        yield item.phrase, item.precision
    for match in _TIME_HINT.finditer(text):
        unit = (match["unit"] or "day").lower()
        yield match.group(), "month" if unit == "week" else unit


def first_absolute_date(text: str, now: datetime) -> datetime | None:
    """返回首个绝对日期的零点，月粒度取该月第一天。"""
    match = first_absolute_date_match(text, now)
    return match[0] if match is not None else None


def first_absolute_date_match(text: str, now: datetime) -> tuple[datetime, bool] | None:
    """返回首个绝对日期的零点与是否为月粒度（时区取 ``now`` 的时区）。

    - 「第一个」按文本位置计、跨形态一致（「6月6日团建，2026年6月8日吃饭」取
      6月6日）。带年份的日期用显式年份；无年份按 ``now.year`` 补齐（跨年写入/
      查询时两侧各按当时年份解释，见上）。查询侧与写入侧共用本规则，同一日期
      字符串在同一自然年内解析到同一天；跨年指代（如 1 月说「去年6月」）属相对
      时间词，由查询侧相对规则负责，不在本函数处理。
    - 非法日期（6月32日、13月）跳过并尝试后续匹配；全部不可解析返回 ``None``。
    - 区间表述（「6月20日到21日」）取首日；多日期内容也只记首个——直存链路每个
      unit 只有一个 ``t_event``，其余日期的拆分归 EXTRACT 链路，跨度建模归时间树
      结构，此处不展开。
    """
    return next(absolute_date_matches(text, now), None)


def absolute_date_matches(
    text: str, now: datetime | None,
) -> Iterator[tuple[datetime, bool]]:
    """没有时间基准时只接受显式年份，供单一日期校验和首个日期选择共用。"""
    tzinfo = (now.tzinfo if now else None) or UTC
    matches: list[tuple[int, re.Match[str]]] = []
    for pattern in _ABSOLUTE_DATE_PATTERNS:
        matches.extend((match.start(), match) for match in pattern.finditer(text))
    matches.extend((match.start(), match) for match in _ABSOLUTE_MONTH_PATTERN.finditer(text))
    # 同一位置优先使用完整日期，月粒度匹配在最后加入。
    matches.sort(key=lambda pair: pair[0])
    full_date_end = 0
    for position, match in matches:
        # “2025年的5月7日”中的月日只是完整日期的一部分。
        if match.end() <= full_date_end:
            continue
        month_only = match.re is _ABSOLUTE_MONTH_PATTERN
        if month_only:
            year, month = match.groups()
            day = "1"
        else:
            # 即使日期非法，也不能把其中的月份重新解释为裸月。
            full_date_end = match.end()
            *years, month, day = match.groups()
            year = years[0] if years else None
        if year is None:
            if now is None or _has_year_prefix(text, position):
                continue
            year = now.year
        try:
            yield datetime(int(year), int(month), int(day), tzinfo=tzinfo), month_only
        except ValueError:
            continue


def _month_start(observed: date, offset: int) -> date:
    year, month = divmod(observed.month - 1 + offset, 12)
    return date(observed.year + year, month + 1, 1)


def next_month(start: datetime) -> datetime:
    """给定月初，返回下月月初。"""
    day = _month_start(start.date(), 1)
    return start.replace(year=day.year, month=day.month, day=1)


_ROLLING_ZH = r"(?:最近|过去|近)\s*(\d+)\s*(天|日|周|星期)"
_ROLLING_EN = r"\b(?:last|past)\s+(\d+)\s+(days?|weeks?)\b"
# 同时命中多个时间词时，沿用日、周、月、年的优先级。
_WINDOW_ORDER = (
    ("day", -2), ("day", -1), ("day", 0),
    ("week", -2), ("week", -1), ("week", 0),
    ("month", -1), ("month", 1), ("month", 0),
    ("year_month", 0), ("year", -1), ("year", 1), ("year", 0),
)


def relative_time_window(
    text: str, now: datetime, *, local_calendar: bool, extended: bool = False,
) -> tuple[datetime, datetime, str] | None:
    """滚动窗口按实际时长，日历按当地零点。扩展查询还支持英文和未来月份、年份。"""
    pattern = f"{_ROLLING_ZH}|{_ROLLING_EN}" if extended else _ROLLING_ZH
    match = re.search(pattern, text, re.IGNORECASE)
    if match:
        try:
            amount, unit = (value for value in match.groups() if value is not None)
            count = int(amount)
            days = count * 7 if unit.casefold() in {"周", "星期", "week", "weeks"} else count
            return now - timedelta(days=days), now, "datetime"
        except (ValueError, OverflowError):
            # 数字或日期越界时继续尝试日历表达式。
            pass

    wall = now.astimezone().replace(tzinfo=None) if local_calendar else now
    try:
        window = _calendar_window(text, wall, extended)
    except (ValueError, OverflowError):
        return None
    if window is None:
        return None
    start, end, precision = window
    if local_calendar:
        start = local_calendar_boundary(start)
        if end is not None:
            end = local_calendar_boundary(end)
    # 本周、本月、今年截至原始时刻，避免夏令时回拨时重复转换。
    return start, end if end is not None else now, precision


def _calendar_window(
    text: str, now: datetime, extended: bool,
) -> tuple[datetime, datetime | None, str] | None:
    periods: dict[tuple[str, int], RelativeTime] = {}
    for item in relative_times(text):
        if not extended and item.phrase.isascii():
            continue
        if item.phrase.casefold() in {"just now", "刚才", "刚刚"}:
            continue
        # 指定周几、月内日仍查整周、整月；相对年带合法月份则只查该月。
        if item.month is not None and 1 <= item.month <= 12:
            periods.setdefault(("year_month", 0), item)
        elif extended or item.offset <= 0:
            unit = "week" if item.unit == "weekend" else item.unit
            periods.setdefault((unit, item.offset), item)

    for unit, offset in _WINDOW_ORDER:
        period = periods.get((unit, offset))
        if period is None:
            continue
        if unit == "year_month":
            period = replace(period, day=None)
        else:
            period = replace(period, unit=unit, day=None, month=None)
        day = period.start(now.date())
        start = now.replace(
            year=day.year, month=day.month, day=day.day, hour=0, minute=0, second=0, microsecond=0,
        )
        if unit == "day":
            return start, start + timedelta(days=1), "day"
        if offset == 0 and unit != "year_month":
            return start, None, "datetime"
        if unit == "week":
            return start, start + timedelta(days=7), "day"
        if unit in {"month", "year_month"}:
            return start, next_month(start), "month"
        return start, start.replace(year=start.year + 1), "year"
    return None
