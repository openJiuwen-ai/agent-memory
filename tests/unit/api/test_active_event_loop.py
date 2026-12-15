# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""活动事件循环内调用同步 MemoryAPI（Issue #378 / GitHub #786）。

``add`` / ``search`` 等同步入口内部桥接协程，活动 loop 内直接调用原先抛
``RuntimeError: asyncio.run() cannot be called from a running event loop``。
"""

import asyncio

import pytest

from jiuwen_memory.api import assemble_runtime
from jiuwen_memory.common.type_def import Context
from tests.unit.api.fixtures import HOME, runtime_config, security_for

pytestmark = pytest.mark.unit


def test_sync_add_and_search_inside_running_event_loop():
    runtime = assemble_runtime(config=runtime_config("in_memory"))
    try:
        api = runtime.api
        security = security_for(api, HOME)

        async def scenario():
            units = api.add("sql injection remediation", HOME, security=security)
            result = api.search(
                "sql injection", Context(scope=HOME), security=security, top_k=3
            )
            return units, result

        units, result = asyncio.run(scenario())
    finally:
        runtime.close()

    assert units, "add 在活动事件循环内应返回写入的记忆"
    assert units[0].id in {hit.unit_id for hit in result.items}
