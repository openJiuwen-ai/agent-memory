# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Redis scans use literal prefixes and reject foreign keys before reading values."""

from unittest.mock import Mock, PropertyMock, patch

import pytest

from jiuwen_memory.common.type_def import MemoryUnit, Scope, Segment, memory_key
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.storage._support import SCOPE_NAMESPACE_VERSION
from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore

pytestmark = pytest.mark.unit

V = SCOPE_NAMESPACE_VERSION

# Explicit wire patterns: fnmatch does not implement Redis backslash escaping.
LITERALS = [
    ("plain", "plain"),
    ("*", r"\*"),
    ("?", r"\?"),
    ("[ab]", r"\[ab\]"),
    ("[", r"\["),
    ("]", r"\]"),
    ("\\", r"\\"),
    (r"a\*[?]", r"a\\\*\[\?\]"),
    ("用户*", r"用户\*"),
]
# 反斜杠是路径不安全的 scope 取值，`_scope_segment` 直接拒绝，故不进 scope 维度用例。
SCOPE_LITERALS = [case for case in LITERALS if "\\" not in case[0]]
DIMENSIONS = ("org", "space", "user", "agent", "session")



@pytest.fixture
def redis_store():
    client = Mock()
    with patch.object(RedisKVStore, "client", new_callable=PropertyMock, return_value=client):
        yield RedisKVStore(space_query_index=False), client


@pytest.mark.parametrize("literal,escaped", SCOPE_LITERALS)
@pytest.mark.parametrize("dimension", DIMENSIONS)
@pytest.mark.parametrize("as_bytes", [False, True])
def test_scan_scope_uses_literal_wire_pattern(redis_store, literal, escaped, dimension, as_bytes):
    store, client = redis_store
    segments = ["o", "s", "u", "a", "z"]
    position = DIMENSIONS.index(dimension)
    segments[position] = literal
    scope = Scope(**dict(zip(DIMENSIONS, segments)))
    namespace = f"{V}:{':'.join(segments)}:"
    raw_key = namespace + "key"
    client.scan_iter.return_value = [raw_key.encode() if as_bytes else raw_key]
    client.mget.return_value = [b"value"]
    segments[position] = escaped

    assert store.scan(scope) == [("key", b"value")], "literal scope must round trip"
    client.scan_iter.assert_called_once_with(match=f"{V}:{':'.join(segments)}:*")


@pytest.mark.parametrize("literal,escaped", LITERALS)
def test_scan_prefix_uses_literal_wire_pattern(redis_store, literal, escaped):
    store, client = redis_store
    logical_key = "/".join((literal, "key"))
    client.scan_iter.return_value = [f"{V}:o:_:_:_:_:{logical_key}"]
    client.mget.return_value = [b"value"]

    assert store.scan(Scope(org="o"), literal) == [(logical_key, b"value")]
    client.scan_iter.assert_called_once_with(match=V + ":o:_:_:_:_:" + escaped + "*")


@pytest.mark.parametrize("as_bytes", [False, True])
def test_scan_excludes_foreign_keys_before_mget_and_skips_expired(redis_store, as_bytes):
    store, client = redis_store
    candidates = [
        f"{V}:o:s:u:a:z:pref/live", f"{V}:o:s:other:a:z:pref/secret",
        f"{V}:o:s:u:a:z:other/key", f"{V}:o:s:u:a:z:pref/expired",
    ]
    wire_keys = [key.encode() if as_bytes else key for key in candidates]
    client.scan_iter.return_value = wire_keys
    client.mget.return_value = [b"value", None]

    assert store.scan(Scope(org="o", space="s", user="u", agent="a", session="z"), "pref/") == [
        ("pref/live", b"value"),
    ], "foreign keys and expired values must not be returned"
    client.mget.assert_called_once_with([wire_keys[0], wire_keys[3]])


def test_scan_does_not_read_when_no_keys_match(redis_store):
    store, client = redis_store
    client.scan_iter.return_value = [f"{V}:other:_:_:_:_:key".encode()]

    assert store.scan(Scope(org="o")) == [], "foreign-only scan must be empty"
    client.mget.assert_not_called()


def test_list_isolates_wildcard_scope(redis_store):
    store, client = redis_store
    scope = Scope(org="o", user="*")
    unit = MemoryUnit(id="own", scope=scope, segments=[Segment(content="own")])
    key = memory_key(unit.id)
    own_key = f"{V}:o:_:*:_:_:" + key
    client.scan_iter.return_value = [own_key, f"{V}:o:_:alice:_:_:" + key]
    client.mget.return_value = [dumps(unit)]

    result = store.list(scope)
    assert result.count == 1, "list must only count the requested scope"
    client.scan_iter.assert_called_once_with(match=V + r":o:_:\*:_:_:/memory/*")
    client.mget.assert_called_once_with([own_key])


@pytest.mark.parametrize("literal,escaped", SCOPE_LITERALS)
def test_migration_uses_same_literal_pattern(redis_store, literal, escaped):
    store, client = redis_store
    client.scan.return_value = (0, [])

    assert list(store.migration_records(Scope(org=literal))) == [], "empty scan must terminate"
    client.scan.assert_called_once_with(
        cursor=0, match=f"{V}:" + escaped + ":_:_:_:_:/memory/*", count=64,
    )

