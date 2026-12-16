"""KVBackedMemberStore snapshot 腐蚀降级与写路径保护测试。"""

from __future__ import annotations

import json

import pytest

from jiuwen_memory.common.errors import ConflictError, NotFoundError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.storage.collective_members import Dimension, KVBackedMemberStore, Member

DIMENSION = Dimension(org="o1", space="s1", kind="team", id="t1")


class _MockKV:
    """最小 KV mock：只实现 get/supports_compare_and_swap。"""

    def __init__(self, data: bytes | None) -> None:
        self._data = data

    @staticmethod
    def supports_compare_and_swap() -> bool:
        return True

    def get(self, scope: Scope, key: str) -> bytes:
        if self._data is None:
            raise NotFoundError("file", key)
        return self._data

    def close(self) -> None:
        pass


def test_members_corrupt_json_returns_empty() -> None:
    """KV store 中的成员快照 JSON 腐蚀时，members() 降级返回空元组而非抛异常。"""
    kv = _MockKV(b"\xff\xfe not valid json \x00")
    store = KVBackedMemberStore(kv)  # type: ignore[arg-type]
    assert store.members(DIMENSION) == ()


def test_members_non_object_json_returns_empty() -> None:
    """JSON 解析成功但不是 dict（如 list）时，members() 降级返回空元组。"""
    kv = _MockKV(json.dumps([1, 2, 3]).encode())
    store = KVBackedMemberStore(kv)  # type: ignore[arg-type]
    assert store.members(DIMENSION) == ()


def test_members_valid_json_returns_existing() -> None:
    """正常 JSON dict 不受影响，members() 返回已写入的成员。"""
    snapshot = {"rosters": {"team": {"t1": [["u1", "", "manager", "active"]]}}}
    kv = _MockKV(json.dumps(snapshot).encode())
    store = KVBackedMemberStore(kv)  # type: ignore[arg-type]
    roster = store.members(DIMENSION)
    assert len(roster) == 1
    assert roster[0].scope.user == "u1"
    assert roster[0].role == "manager"


def test_mutate_corrupt_data_refuses_overwrite() -> None:
    """写路径遇到腐蚀数据时抛 ConflictError，不静默覆盖原始记录。"""
    kv = _MockKV(b"\xff\xfe not valid json \x00")
    store = KVBackedMemberStore(kv)  # type: ignore[arg-type]
    member = Member(scope=Scope(org="o1", space="s1", user="u1"), role="manager")
    with pytest.raises(ConflictError):
        store.initialize(DIMENSION, [member])


def test_active_dimensions_corrupt_data_raises() -> None:
    """快照损坏时反查路径抛 ConflictError，不静默返回空导致批量退场跳过。"""
    kv = _MockKV(b"\xff\xfe not valid json \x00")
    store = KVBackedMemberStore(kv)  # type: ignore[arg-type]
    scope = Scope(org="o1", space="s1", user="u1")
    with pytest.raises(ConflictError):
        store.active_dimensions(scope)
