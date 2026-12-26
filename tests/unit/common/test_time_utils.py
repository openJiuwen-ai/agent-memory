"""抽取、属性校验与检索共享的日历规则。"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from jiuwen_memory.common.time_utils import (
    absolute_date_matches,
    first_absolute_date,
    relative_times,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 6, 16, 12, 0, tzinfo=UTC)


def test_chinese_date_with_year() -> None:
    assert first_absolute_date("2026年6月8日我和小王去了湘菜馆", NOW) == datetime(
        2026, 6, 8, tzinfo=UTC
    )


def test_iso_date_with_dash() -> None:
    assert first_absolute_date("2026-06-08的行程", NOW) == datetime(2026, 6, 8, tzinfo=UTC)


def test_iso_range_keeps_first_date_for_direct_ingestion() -> None:
    assert first_absolute_date("2025-08-31至2025-09-03 出差", NOW) == datetime(
        2025, 8, 31, tzinfo=UTC
    )


def test_iso_date_with_slash() -> None:
    assert first_absolute_date("2026/6/8 出差", NOW) == datetime(2026, 6, 8, tzinfo=UTC)


def test_month_day_infers_year_from_now() -> None:
    assert first_absolute_date("6月8日我和小王去了湘菜馆", NOW) == datetime(2026, 6, 8, tzinfo=UTC)


def test_month_day_with_hao_suffix() -> None:
    assert first_absolute_date("6月8号团建", NOW) == datetime(2026, 6, 8, tzinfo=UTC)


def test_first_occurrence_wins() -> None:
    assert first_absolute_date("6月6日团建，6月8日吃饭", NOW) == datetime(2026, 6, 6, tzinfo=UTC)


@pytest.mark.parametrize(
    "text",
    [
        "13月40日我去了",  # 非法月日：整体取不出合法日期
        "6月83日吃饭",  # 非法日
        "2026年13月1日",  # 非法月
        "今天天气不错",  # 只有相对时间词，无绝对日期
        "just coffee",
        "",
    ],
)
def test_invalid_or_absent_date_returns_none(text: str) -> None:
    assert first_absolute_date(text, NOW) is None


def test_no_year_boundary_digits_not_swallowed() -> None:
    # 前置数字不属于日期：12026年 是非法年份，不应截出 2026 年
    assert first_absolute_date("编号12026年6月8日", NOW) is None


# -- 评审修复（PR !388 AI 审查 #1/#2/#3） --------------------------------------- #


def test_date_immediately_followed_by_time_digits() -> None:
    # 评审#1：「6月8日14点」日期后紧跟时间数字，此前被无年形态尾部 (?!\d) 排除，
    # 而带年形态经回溯能命中——两形态分叉，无年反而不出日期
    assert first_absolute_date("6月8日14点开会", NOW) == datetime(2026, 6, 8, tzinfo=UTC)
    assert first_absolute_date("我6月8日9:30出发", NOW) == datetime(2026, 6, 8, tzinfo=UTC)


def test_year_separator_insertions_keep_explicit_year() -> None:
    # 评审#3：「年」与月日之间的「的」/逗号/空白此前让带年形态漏匹配，显式年份
    # 掉进无年形态被 now.year 静默顶替为错年（不报错、返回错数据）
    assert first_absolute_date("2025年的6月8日团建", NOW) == datetime(2025, 6, 8, tzinfo=UTC)
    assert first_absolute_date("2025年，6月8日团建", NOW) == datetime(2025, 6, 8, tzinfo=UTC)
    assert first_absolute_date("2025年 6月8日团建", NOW) == datetime(2025, 6, 8, tzinfo=UTC)


def test_first_occurrence_wins_across_forms() -> None:
    # 评审#2：「第一个绝对日期」按文本位置计且跨形态一致——无年日期更靠前时，
    # 不应被更靠后的带年日期压过
    assert first_absolute_date("6月6日团建，2026年6月8日吃饭", NOW) == datetime(
        2026, 6, 6, tzinfo=UTC
    )


def test_position_order_skips_invalid_leading_with_year_form() -> None:
    # 位置优先与非法跳过的组合：非法带年日期不挡住更靠后的合法无年日期
    assert first_absolute_date("2026年13月40日，6月6日团建", NOW) == datetime(
        2026, 6, 6, tzinfo=UTC
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("8月部门组织团建", datetime(2026, 8, 1, tzinfo=UTC)),
        ("2025年的8月部门组织团建", datetime(2025, 8, 1, tzinfo=UTC)),
        ("13月团建，8月活动", datetime(2026, 8, 1, tzinfo=UTC)),
        ("8月活动，9月9日开会", datetime(2026, 8, 1, tzinfo=UTC)),
        ("去年 8月活动", None),
        ("去年（8月）杭州团建", None),
        ("去年：8月杭州团建", None),
        ("2026年13月，8月活动", datetime(2026, 8, 1, tzinfo=UTC)),
        pytest.param("去年 8月活动。" * 8000, None, id="dense-relative-months"),
        ("8月龄体检", None),
        ("8月龄宝宝于9月12日体检", datetime(2026, 9, 12, tzinfo=UTC)),
        ("2025/2月 29", None),
        ("2025-2月 29，2026年9月7日团建", datetime(2026, 9, 7, tzinfo=UTC)),
        ("2026年8月 32日团建", None),
        ("2026年8月，32日团建", None),
        ("2026年8月,32 团建", None),
        ("2026年8月，32日团建，9月活动", datetime(2026, 9, 1, tzinfo=UTC)),
        ("8月日本旅行", datetime(2026, 8, 1, tzinfo=UTC)),
        ("2026年8月日报", datetime(2026, 8, 1, tzinfo=UTC)),
        ("8月号码分配", datetime(2026, 8, 1, tzinfo=UTC)),
        ("编号12026年的8月", None),
        ("18月团建", None),
    ],
)
def test_first_absolute_date_handles_month_precision(text, expected) -> None:
    assert first_absolute_date(text, NOW) == expected


@pytest.mark.parametrize("text", ["2025年的5月7日", "2025年，5月7日", "2025-05-07"])
def test_absolute_date_count_ignores_nested_month_day(text):
    expected = [(datetime(2025, 5, 7, tzinfo=UTC), False)]
    assert list(absolute_date_matches(text, NOW)) == expected
    assert list(absolute_date_matches(f"5月6日和{text}", None)) == expected


def test_relative_source_matching_keeps_direction_and_weekday():
    friday, weekend, earlier = relative_times("上周五、上周末、上上周五")
    assert [friday] == relative_times("last week on Friday")
    assert friday != weekend and friday != earlier
    assert [x.start(NOW.date()).isoformat() for x in (friday, weekend, earlier)] == [
        "2026-06-12", "2026-06-13", "2026-06-05",
    ]
