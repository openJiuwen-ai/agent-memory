# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Document read bounds shared by the provider and the private desktop extension."""

_UNBOUNDED_END = 10**9


def parse_line_range(args: dict) -> tuple[int, int] | None:
    """将 offset 和 limit 转为从 1 开始的闭区间，缺省上界由内核按文件长度裁剪。"""
    offset = args.get("offset")
    limit = args.get("limit")
    if offset is None and limit is None:
        return None
    start = max(int(offset or 1), 1)
    if limit is None:
        return (start, _UNBOUNDED_END)
    # A non-positive limit produces an empty range.
    return (start, start + int(limit) - 1)
