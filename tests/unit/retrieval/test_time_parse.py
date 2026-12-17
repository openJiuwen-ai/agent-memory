"""Rule-based query time-constraint parsing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from jiuwen_memory.common import time_utils
from jiuwen_memory.retrieval.query_parser_impl import time_parse
from jiuwen_memory.retrieval.query_parser_impl.time_parse import parse_time

pytestmark = pytest.mark.unit

NOW = datetime(2026, 6, 16, 12, 0, tzinfo=UTC)


def test_yesterday_returns_day_bounds() -> None:
    lo, hi = parse_time("昨天的会议", now=NOW)

    assert lo == datetime(2026, 6, 15, tzinfo=UTC)
    assert hi == datetime(2026, 6, 16, tzinfo=UTC)


@pytest.mark.parametrize(
    ("query", "local_day", "expected_start", "expected_end"),
    [
        ("本周", (2026, 8, 31), (2026, 8, 30, 16), None),
        ("上周", (2026, 8, 31), (2026, 8, 23, 16), (2026, 8, 30, 16)),
        ("本月", (2026, 9, 1), (2026, 8, 31, 16), None),
        ("上月", (2026, 9, 1), (2026, 7, 31, 16), (2026, 8, 31, 16)),
        ("今年", (2026, 1, 1), (2025, 12, 31, 16), None),
        ("去年", (2026, 1, 1), (2024, 12, 31, 16), (2025, 12, 31, 16)),
        ("今年1月", (2026, 1, 1), (2025, 12, 31, 16), (2026, 1, 31, 16)),
        ("1月1日会议", (2026, 1, 1), (2025, 12, 31, 16), (2026, 1, 1, 16)),
        ("最近1天", (2026, 1, 1), (2025, 12, 30, 20), None),
    ],
)
def test_relative_calendar_uses_local_boundaries_before_utc_rollover(
    monkeypatch, query, local_day, expected_start, expected_end,
) -> None:
    local_zone = timezone(timedelta(hours=8))
    clock_utc = datetime(*local_day, 4, tzinfo=local_zone).astimezone(UTC)

    class LocalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(clock_utc.timestamp(), tz or local_zone)

        def astimezone(self, tz=None):
            value = self.replace(tzinfo=local_zone) if self.tzinfo is None else self
            return datetime.astimezone(value, tz or local_zone)

    monkeypatch.setattr(time_parse, "datetime", LocalClock)
    monkeypatch.setattr(time_utils, "datetime", LocalClock)
    start, end = parse_time(query)
    assert start == datetime(*expected_start, tzinfo=UTC)
    assert end == (datetime(*expected_end, tzinfo=UTC) if expected_end else clock_utc)


def test_recent_n_days_window_ends_now() -> None:
    lo, hi = parse_time("最近3天", now=NOW)

    assert lo == NOW - timedelta(days=3)
    assert hi == NOW


def test_no_time_expression_returns_none() -> None:
    assert parse_time("just coffee", now=NOW) == (None, None)


# -- 属性问闸门：含时间词但意图是属性查询时，清空 time_from/to 不下推事件窗 ---- #
# 属性问（多大/几岁/爱好/是谁/住址/名字/生日/年龄…）含「今年/昨天」时若按事件时间
# 窗下推，会把 t_event=None 的派生 unit 按缺失字段排他，系统性空召回。
@pytest.mark.parametrize(
    "query",
    [
        "王芳今年多大了",
        "李华今年几岁了",
        "陈静的爱好是什么",
        "王芳是谁",
        "李华的家庭住址在哪里",
        "陈静的生日是哪天",
        "王芳的年龄多少岁",
        "昨天聊了王芳的爱好",  # 含时间词但中心是属性问
    ],
)
def test_attribute_query_with_time_word_returns_none(query: str) -> None:
    """属性问命中关键词即清空时间窗，即便 query 含「今年/昨天」等时间词。"""
    assert parse_time(query, now=NOW) == (None, None)


@pytest.mark.parametrize(
    "query",
    [
        "昨天的会议",  # "会议"不是属性问关键词
        "上周做了什么",
        "最近3天发生了什么",
        "今天的工作记录",
    ],
)
def test_event_query_still_emits_window(query: str) -> None:
    """非属性问的事件问句仍正常解析时间窗。"""
    lo, hi = parse_time(query, now=NOW)
    assert lo is not None and hi is not None, f"事件问句 {query!r} 应有时间窗"


# -- 绝对日期：6月8日 / 2026-06-08 / 2026年6月8日 等应生成当日事件窗 ---------- #
# 缺口A（issue #252）：此前 _rule_based 只覆盖相对时间，绝对日期返回 (None, None)，
# 查询中的日期条件被整体丢弃，时间窗谓词不生成。


def test_absolute_month_day_returns_day_bounds() -> None:
    lo, hi = parse_time("我6月8日的记忆有什么", now=NOW)

    assert lo == datetime(2026, 6, 8, tzinfo=UTC)
    assert hi == datetime(2026, 6, 9, tzinfo=UTC)


def test_absolute_month_day_hao_suffix() -> None:
    lo, _ = parse_time("6月8号我和小王去了湘菜馆", now=NOW)

    assert lo == datetime(2026, 6, 8, tzinfo=UTC)


def test_absolute_date_with_explicit_year() -> None:
    lo, hi = parse_time("2025年6月8日的行程", now=NOW)

    assert lo == datetime(2025, 6, 8, tzinfo=UTC)
    assert hi == datetime(2025, 6, 9, tzinfo=UTC)


def test_absolute_date_iso_format() -> None:
    lo, _ = parse_time("2026-06-08发生了什么", now=NOW)

    assert lo == datetime(2026, 6, 8, tzinfo=UTC)


def test_invalid_absolute_date_returns_none() -> None:
    assert parse_time("我13月40日的记忆", now=NOW) == (None, None)


def test_attribute_query_with_absolute_date_returns_none() -> None:
    """属性问闸门对绝对日期同样生效：生日问句带日期也不下推事件窗。"""
    assert parse_time("王芳6月8日的生日是哪天", now=NOW) == (None, None)


def test_relative_time_still_wins_over_absolute_date() -> None:
    """相对时间词优先级高于绝对日期：命中相对规则即不再取日期窗口。"""
    lo, hi = parse_time("最近3天6月8日", now=NOW)

    assert lo == NOW - timedelta(days=3)
    assert hi == NOW


def test_absolute_date_followed_by_time_digits() -> None:
    """日期后紧跟时间数字（6月8日14点）仍应解析出当日窗口。"""
    lo, hi = parse_time("我6月8日14点的记忆有什么", now=NOW)

    assert lo == datetime(2026, 6, 8, tzinfo=UTC)
    assert hi == datetime(2026, 6, 9, tzinfo=UTC)


def test_year_insertion_form_resolves_explicit_year() -> None:
    """「2025年的6月8日」显式年份不得被 now.year 静默顶替。"""
    lo, hi = parse_time("2025年的6月8日的行程", now=NOW)

    assert lo == datetime(2025, 6, 8, tzinfo=UTC)
    assert hi == datetime(2025, 6, 9, tzinfo=UTC)


@pytest.mark.parametrize(
    "text",
    [
        "最近1000000000天",  # timedelta(days=10**9) 构造即溢出（上限 999999999）
        "过去1000000000周",
        "最近800000天",  # 构造成功（≈2190 年），now - delta 越过 datetime.min 溢出
        "过去200000周",  # ≈3800 年，减法溢出
    ],
)
def test_recent_n_days_overflow_returns_no_window(text: str) -> None:
    """N 超出 datetime 可表示范围：不下推时间窗（语义≈全部历史），不抛 OverflowError。"""
    assert parse_time(text, now=NOW) == (None, None)


def test_overflow_falls_through_to_later_rules() -> None:
    """相对时间溢出后继续尝试后续规则：文本同时含合法日期时取日期窗。"""
    lo, hi = parse_time("最近1000000000天，截止2026年6月8日", now=NOW)

    assert lo == datetime(2026, 6, 8, tzinfo=UTC)
    assert hi == datetime(2026, 6, 9, tzinfo=UTC)


@pytest.mark.parametrize("digits", [4300, 5000])
def test_huge_digit_string_returns_no_window(digits: int) -> None:
    """超长数字串触发 int(str) 4300 位上限（ValueError），与 timedelta 溢出同构回落空窗。"""
    assert parse_time("最近" + "9" * digits + "天", now=NOW) == (None, None)


@pytest.mark.parametrize("text", ["9999-12-31", "9999年12月31日"])
def test_max_date_absolute_window_returns_none(text: str) -> None:
    """绝对日期命中 datetime.max 边界（9999-12-31）：排他端越界同构回落 (None, None)。"""
    assert parse_time(text, now=NOW) == (None, None)


# -- 「年份词 + 月份」不得退化为整年 ----------------------------------------- #
@pytest.mark.parametrize(
    ("text", "start", "end"),
    [
        ("去年12月", datetime(2025, 12, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)),
        ("去年3月", datetime(2025, 3, 1, tzinfo=UTC), datetime(2025, 4, 1, tzinfo=UTC)),
        ("今年3月", datetime(2026, 3, 1, tzinfo=UTC), datetime(2026, 4, 1, tzinfo=UTC)),
        ("明年1月", datetime(2027, 1, 1, tzinfo=UTC), datetime(2027, 2, 1, tzinfo=UTC)),
        # 12 月的右端必须跨到次年 1 月 1 日，而非当年 12 月 31 日。
        ("今年12月", datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)),
    ],
)
def test_year_month_expression_returns_single_month_window(
    text: str,
    start: datetime,
    end: datetime,
) -> None:
    """「去年12月」这类表达给出单月窗；否则月份被年份规则吃掉，整年下推。"""
    assert parse_time(text, now=NOW) == (start, end)


@pytest.mark.parametrize(
    ("text", "start", "end"),
    [
        ("今年13月", datetime(2026, 1, 1, tzinfo=UTC), NOW),
        ("去年0月", datetime(2025, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)),
    ],
)
def test_out_of_range_month_falls_back_to_year_rule(
    text: str,
    start: datetime,
    end: datetime,
) -> None:
    """月份不在 1..12 时不构造单月窗，回落到原有「今年/去年」整年语义。"""
    assert parse_time(text, now=NOW) == (start, end)


@pytest.mark.parametrize(
    ("query", "start", "end"),
    [
        ("8月活动", (2026, 8, 1), (2026, 9, 1)),
        ("8月日本旅行", (2026, 8, 1), (2026, 9, 1)),
        ("2026年8月日报", (2026, 8, 1), (2026, 9, 1)),
        ("12月活动", (2026, 12, 1), (2027, 1, 1)),
        ("去年8月活动", (2025, 8, 1), (2025, 9, 1)),
        ("8月8日活动", (2026, 8, 8), (2026, 8, 9)),
    ],
)
def test_absolute_month_uses_full_month_window(query, start, end) -> None:
    assert parse_time(query, now=NOW) == (
        datetime(*start, tzinfo=UTC),
        datetime(*end, tzinfo=UTC),
    )


def test_month_window_overflow_returns_no_window() -> None:
    assert parse_time("9999年12月活动", now=NOW) == (None, None)


def test_month_age_does_not_filter_events() -> None:
    assert parse_time("8月龄体检", now=NOW) == (None, None)


def test_skip_invalid_mixed_date_before_valid_day() -> None:
    assert parse_time("2025-2月 29，2026年9月7日团建", now=NOW) == (
        datetime(2026, 9, 7, tzinfo=UTC),
        datetime(2026, 9, 8, tzinfo=UTC),
    )


def test_invalid_complete_date_does_not_become_month_window() -> None:
    assert parse_time("2026年8月，32日团建", now=NOW) == (None, None)


@pytest.mark.parametrize("text", ["去年（8月）杭州团建", "去年：8月杭州团建"])
def test_punctuated_relative_month(text):
    assert parse_time(text, now=NOW) == parse_time("去年8月杭州团建", now=NOW)
