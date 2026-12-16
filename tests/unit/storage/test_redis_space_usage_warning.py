# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""空间统计的未验证归属告警：告警是否发出是日志器契约，而不是 stderr 文本。

``RedisSpaceReader`` / ``RedisSpaceCache`` 对跳过记录的告警通过 ``log.warning`` 发出。
用最小客户端驱动 usage 扫描，在 logger 上挂接收集 Handler，直接断言已发出的记录，
不依赖 ``capfd`` 捕获的 stderr 文本（其依赖日志处理器的输出通道和错误处理行为）。
"""

from __future__ import annotations

import logging
from fnmatch import fnmatch

import pytest

from jiuwen_memory.common.type_def import MemoryUnit, Scope
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.storage._support import scope_namespace
from jiuwen_memory.storage.kv_impl.redis_space_cache import RedisSpaceReader

pytestmark = pytest.mark.unit

LOGGER = "jiuwen_memory.storage.kv_impl.redis_space_cache"
WARN_TEXT = "without verified space ownership"


class _FakeRedis:
    """只实现扫描路径用到的 scan / mget。"""

    def __init__(self, data: dict[bytes, bytes]) -> None:
        self.data = data

    def scan(self, cursor, match=None, count=None):
        del cursor, count
        pattern = match.decode() if isinstance(match, bytes) else match
        return 0, [key for key in self.data if fnmatch(key.decode(), pattern)]

    def mget(self, keys):
        return [self.data.get(key) for key in keys]


class _RecordCollector(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@pytest.fixture
def warnings():
    handler = _RecordCollector()
    logging.getLogger(LOGGER).addHandler(handler)
    try:
        yield handler
    finally:
        logging.getLogger(LOGGER).removeHandler(handler)


def _reader(data: dict[bytes, bytes]) -> RedisSpaceReader:
    return RedisSpaceReader(client=lambda: _FakeRedis(data), batch_size=3, cache=None)


def _key(scope: Scope, logical_key: str) -> bytes:
    return f"{scope_namespace(scope)}:{logical_key}".encode()


def test_ambiguous_bucket_warns_about_unverified_records(warnings) -> None:
    scope = Scope(org="org", user="u")
    owned = dumps(MemoryUnit(id="owned", scope=scope))
    foreign = dumps(MemoryUnit(id="foreign", scope=Scope(org="org", space="/", user="u")))
    reader = _reader(
        {
            _key(scope, "/messages/owned"): owned,
            _key(scope, "/messages/foreign"): foreign,
        }
    )

    row = reader.usage("org", "")

    assert row == (0, 1, len(owned)), "未验证归属记录不得计入用量"
    matches = [m for m in warnings.messages if WARN_TEXT in m]
    assert len(matches) == 1, "歧义桶跳过未验证记录时必须发出一次告警"


def test_verified_records_do_not_warn(warnings) -> None:
    scope = Scope(org="org", user="u")
    owned = dumps(MemoryUnit(id="owned", scope=scope))
    reader = _reader({_key(scope, "/messages/owned"): owned})

    row = reader.usage("org", "")

    assert row == (0, 1, len(owned)), "已验证记录计入用量"
    assert not [m for m in warnings.messages if WARN_TEXT in m], "全部记录已验证时不应告警"


def test_literal_underscore_name_is_not_an_ambiguous_bucket(warnings) -> None:
    scope = Scope(org="org", space="team_ops", user="u")
    owned = dumps(MemoryUnit(id="owned", scope=scope))
    reader = _reader({_key(scope, "/messages/owned"): owned})

    row = reader.usage("org", "team_ops")

    assert row == (0, 1, len(owned)), "字面下划线空间名按字面归属统计"
    assert not [m for m in warnings.messages if WARN_TEXT in m], "字面下划线名称不是歧义桶"
