# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""查询时间约束解析：自然语言 → 事件时间窗 ``(time_from, time_to)``（event-time）。

**规则版**：覆盖中文常见相对时间（今天/昨天/前天/本周/上周/本月/上个月/今年/
去年/最近 N 天/过去 N 周…）与绝对日期（2026年6月8日 / 2026-06-08 / 6月8日/号，
无年份按当前年补齐，规则与写入侧共用 ：func:`common.time_utils.first_absolute_date`）。
命中即返回闭/半开区间的起止 ``datetime``，未命中返回 ``(None, None)``。

**属性问闸门**：属性问（多大/几岁/爱好/是谁/住址/名字/生日/年龄…）即使含时间词
（如「王芳今年多大了」「李华上周爱好是什么」）也不应下推事件窗——这是属性查询
而非事件时间检索，误下推会让无事件时间（``t_event=None``）的派生 unit 在索引里
被 ``t_event GTE/LT`` 按缺失字段排他。命中属性问关键词即清空 ``time_from/to``。

**LLM 钩子**：:func:`parse_time` 接受可选 ``llm``——规则未命中时可委托 LLM 解析
（如解析「去年双十一前后」这类规则难穷举的表述）。默认不启用（传 ``None``），由
调用方决定是否注入，避免规则可控性被弱模型噪声污染。
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from jiuwen_memory.common.time_utils import first_absolute_date

TimeWindow = tuple[datetime | None, datetime | None]

# 属性问强信号关键词：命中即判为属性问，清空时间窗。
# 必须避开「会议/工作」等中性名词——误判会让真事件问句漏召回；
# 这些词是「询问对象属性」的高置信信号（多大/几岁 = 年龄、爱好 = 偏好、
# 是谁/叫什么/名字 = 身份、住址/地址 = 位置、生日 = 纪念日）。
_ATTRIBUTE_QUERY_PATTERN = re.compile(
    r"多大|几岁|多少岁|多大了|爱好|是谁|叫什么|叫什么名字|名字|"
    r"住址|住哪|住在哪|地址|生日|年龄|岁数"
)


def _day_bounds(d: datetime) -> tuple[datetime, datetime]:
    start = d.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=1)


def _month_start(d: datetime) -> datetime:
    return d.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


_YEAR_MONTH_PATTERN = re.compile(r"(?P<year>去年|今年|明年)\s*(?P<month>\d{1,2})\s*月")


def _year_month_window(text: str, now: datetime) -> tuple[datetime, datetime] | None:
    """Resolve "去年12月 / 今年3月 / 明年1月" into a single-month window.

    The year rules below fire on any occurrence of 去年/今年/明年, so without this
    check "今年3月" collapses into the whole year and the month is dropped.
    """
    match = _YEAR_MONTH_PATTERN.search(text)
    if match is None:
        return None
    month = int(match.group("month"))
    if not 1 <= month <= 12:
        return None
    offset = {"去年": -1, "今年": 0, "明年": 1}[match.group("year")]
    try:
        start = now.replace(
            year=now.year + offset,
            month=month,
            day=1,
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
    except ValueError:
        return None
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)
    return start, end


def _calendar_window(text: str, now: datetime) -> tuple[datetime, datetime | None] | None:
    """Resolve relative calendar periods; an open end denotes the current instant."""
    if "前天" in text:
        return _day_bounds(now - timedelta(days=2))
    if "昨天" in text or "昨日" in text:
        return _day_bounds(now - timedelta(days=1))
    if "今天" in text or "今日" in text:
        return _day_bounds(now)

    week_start = (now - timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    if "上周" in text or "上星期" in text:
        return week_start - timedelta(days=7), week_start
    if "本周" in text or "这周" in text or "这星期" in text:
        return week_start, None

    month_start = _month_start(now)
    if "上个月" in text or "上月" in text:
        prev_end = month_start
        prev_start = _month_start(month_start - timedelta(days=1))
        return prev_start, prev_end
    if "本月" in text or "这个月" in text:
        return month_start, None

    year_start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    year_month_window = _year_month_window(text, now)
    if year_month_window is not None:
        return year_month_window
    if "去年" in text:
        return year_start.replace(year=year_start.year - 1), year_start
    if "今年" in text:
        return year_start, None

    return None


def _rule_based(text: str, now: datetime, *, local_calendar: bool) -> TimeWindow:
    t = text.strip()

    # 最近/过去 N 天｜周（到 now）
    m = re.search(r"(最近|过去|近)\s*(\d+)\s*(天|日|周|星期)", t)
    if m:
        try:
            # int 转换须在 try 内：正则 \d+ 可匹配超长数字串，CPython 3.11+ 对
            # int(str) 有 4300 位上限，超限抛 ValueError（非 OverflowError）。
            n = int(m.group(2))
            delta = timedelta(weeks=n) if m.group(3) in ("周", "星期") else timedelta(days=n)
            return now - delta, now
        except (OverflowError, ValueError):
            # N 超出 datetime 可表示范围（如「最近1000000000天」）或超出 int 转换
            # 上限（≥4300 位数字串）：语义上等价于全部历史，不下推时间窗；
            # 继续尝试后续规则，最终自然回落 (None, None)。
            pass

    calendar_now = now.astimezone().replace(tzinfo=None) if local_calendar else now
    calendar_window = _calendar_window(t, calendar_now)
    if calendar_window is not None:
        start, end = calendar_window
        if local_calendar:
            # Resolve each local boundary separately, including when the UTC offsets differ.
            start = start.astimezone(UTC)
            if end is not None:
                end = end.astimezone(UTC)
        return start, end if end is not None else now

    # 绝对日期（2026年6月8日 / 2026-06-08 / 6月8日/号）：生成当日事件窗。放在相对
    # 规则之后——相对词（今天/最近3天）是更强的意图信号；与写入侧共用
    # common.time_utils 的同一份规则，无年份日期两侧都按各自 now 的年份补齐。
    date_hit = first_absolute_date(t, now)
    if date_hit is not None:
        try:
            # 当日窗的排他端（start + 1 天）在 date_hit 为 9999-12-31 时越过
            # datetime.max 抛 OverflowError，与相对时间溢出同构回落空窗。
            return _day_bounds(date_hit)
        except (ValueError, OverflowError):
            return None, None

    return None, None


def parse_time(
    text: str,
    now: datetime | None = None,
    llm: object = None,  # LLM 钩子：注入即在规则未命中时委托其解析（默认不启用）
) -> TimeWindow:
    """解析 ``text`` 中的事件时间约束，返回 ``(time_from, time_to)``。

    属性问（命中 ``_ATTRIBUTE_QUERY_PATTERN``）直接返回 ``(None, None)``——
    属性查询不应被误当事件时间检索下推，否则 ``t_event=None`` 的派生 unit
    会被索引按缺失字段排他，系统性空召回。
    未传 ``now`` 时，相对日、周、月、年采用进程本地日历，返回 UTC 边界。
    传入 ``now`` 时使用其日历。绝对日期与滚动窗口的默认参考时间仍为 UTC。
    """
    if _ATTRIBUTE_QUERY_PATTERN.search(text):
        return None, None
    win = _rule_based(text, now or datetime.now(UTC), local_calendar=now is None)
    if win != (None, None):
        return win
    # 规则未命中：此处可接 LLM 解析（钩子）。默认 llm=None，不启用。
    # if llm is not None: return _llm_based(llm, text, now)
    return None, None
