# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""查询时间约束解析：自然语言 → 事件时间窗 ``(time_from, time_to)``（event-time）。

**规则版**：覆盖中文常见相对时间（今天/昨天/前天/本周/上周/本月/上个月/今年/
去年/最近 N 天/过去 N 周…）与绝对日期（2026年6月8日 / 2026-06-08 / 6月8日/号，
无年份按当前年补齐），以及「8月」「2026年8月」等月粒度日期。规则与写入侧共用。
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

from jiuwen_memory.common.time_utils import (
    ISO_DATE_RANGE,
    YEAR_MONTH_RANGE,
    first_absolute_date_match,
    local_calendar_boundary,
    next_month,
    relative_time_window,
)

TimeWindow = tuple[datetime | None, datetime | None]

# 属性问强信号关键词：命中即判为属性问，清空时间窗。
# 必须避开「会议/工作」等中性名词——误判会让真事件问句漏召回；
# 这些词是「询问对象属性」的高置信信号（多大/几岁 = 年龄、爱好 = 偏好、
# 是谁/叫什么/名字 = 身份、住址/地址 = 位置、生日 = 纪念日）。
_ATTRIBUTE_QUERY_PATTERN = re.compile(
    r"多大|几岁|多少岁|多大了|爱好|是谁|叫什么|叫什么名字|名字|"
    r"住址|住哪|住在哪|地址|生日|年龄|岁数"
)


def _rule_based(text: str, now: datetime, *, local_calendar: bool) -> TimeWindow:
    t = text.strip()
    relative = relative_time_window(t, now, local_calendar=local_calendar)
    if relative:
        return relative[0], relative[1]

    calendar_now = now.astimezone().replace(tzinfo=None) if local_calendar else now
    # 绝对日期沿用写入侧的起点和粒度；相对词仍优先。
    date_hit = first_absolute_date_match(t, calendar_now)
    if date_hit is not None:
        start, month_only = date_hit
        if (month_only and YEAR_MONTH_RANGE.search(t)) or ISO_DATE_RANGE.search(t):
            # 范围交给自动时序检索处理，避免提前按其中一天或一个月过滤。
            return None, None
        try:
            end = next_month(start) if month_only else start + timedelta(days=1)
            if local_calendar:
                return local_calendar_boundary(start), local_calendar_boundary(end)
            return start, end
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
    传入 ``now`` 时使用其日历。绝对日期也按本地日历；滚动窗口以当前 UTC 时刻为参考。
    """
    if _ATTRIBUTE_QUERY_PATTERN.search(text):
        return None, None
    win = _rule_based(text, now or datetime.now(UTC), local_calendar=now is None)
    if win != (None, None):
        return win
    # 规则未命中：此处可接 LLM 解析（钩子）。默认 llm=None，不启用。
    # if llm is not None: return _llm_based(llm, text, now)
    return None, None
