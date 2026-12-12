# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for RedisKVStore.scan() glob escaping and cross-scope isolation."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def import MemoryUnit, Scope, Segment, Temporal, memory_key
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore, _escape_redis_glob

pytestmark = pytest.mark.unit


def _redis_glob_match(pattern: str, text: str) -> bool:
    """Match Redis SCAN glob semantics (supporting \\ escapes, *, ?, and [...])."""
    p_len, t_len = len(pattern), len(text)

    def _match(pi: int, ti: int) -> bool:
        while pi < p_len:
            ch = pattern[pi]
            if ch == "*":
                while pi + 1 < p_len and pattern[pi + 1] == "*":
                    pi += 1
                if pi == p_len - 1:
                    return True
                for k in range(ti, t_len + 1):
                    if _match(pi + 1, k):
                        return True
                return False
            if ch == "?":
                if ti >= t_len:
                    return False
                pi += 1
                ti += 1
                continue
            if ch == "[":
                if ti >= t_len:
                    return False
                pi += 1
                neg = False
                if pi < p_len and pattern[pi] == "^":
                    neg = True
                    pi += 1
                matched = False
                while pi < p_len and pattern[pi] != "]":
                    if pattern[pi] == "\\" and pi + 1 < p_len:
                        pi += 1
                    start = pattern[pi]
                    if pi + 2 < p_len and pattern[pi + 1] == "-" and pattern[pi + 2] != "]":
                        end = pattern[pi + 2]
                        if start <= text[ti] <= end:
                            matched = True
                        pi += 3
                    else:
                        if text[ti] == start:
                            matched = True
                        pi += 1
                if pi < p_len and pattern[pi] == "]":
                    pi += 1
                if neg:
                    matched = not matched
                if not matched:
                    return False
                ti += 1
                continue
            if ch == "\\" and pi + 1 < p_len:
                pi += 1
                ch = pattern[pi]
            if ti >= t_len or text[ti] != ch:
                return False
            pi += 1
            ti += 1
        return ti == t_len

    return _match(0, 0)


class _RedisGlobFakeClient:
    def __init__(self, *, ignore_match: bool = False, duplicate_scan: bool = False) -> None:
        self.data: dict[bytes, bytes] = {}
        self.seen_patterns: list[str] = []
        self.mget_calls: list[list[bytes]] = []
        self._ignore_match = ignore_match
        self._duplicate_scan = duplicate_scan

    def set(self, key: str, value: bytes, *, nx: bool = False, xx: bool = False, px=None) -> bool:
        _ = px
        bkey = key.encode("utf-8")
        if nx and bkey in self.data:
            return False
        if xx and bkey not in self.data:
            return False
        self.data[bkey] = value
        return True

    def get(self, key: str) -> bytes | None:
        return self.data.get(key.encode("utf-8"))

    def scan_iter(self, match: str = "*") -> list[bytes]:
        self.seen_patterns.append(match)
        if self._ignore_match:
            keys = list(self.data.keys())
        else:
            keys = [
                raw
                for raw in self.data
                if _redis_glob_match(match, raw.decode("utf-8", errors="ignore"))
            ]
        if self._duplicate_scan:
            return keys + keys
        return keys

    def scan(self, cursor: int = 0, match: str = "*", count: int = 64) -> tuple[int, list[bytes]]:
        _ = (cursor, count)
        return 0, self.scan_iter(match=match)

    def eval(self, script: str, numkeys: int, key: str, max_bytes: int) -> list[Any]:
        _ = (script, numkeys)
        val = self.data.get(key.encode("utf-8"))
        if val is None:
            return [None, 0]
        if len(val) > max_bytes:
            return [None, 1]
        return [val, 0]

    def mget(self, keys: list[bytes]) -> list[bytes | None]:
        self.mget_calls.append(list(keys))
        return [self.data.get(k) for k in keys]

    @staticmethod
    def ping() -> bool:
        return True


class _FakeRedisKVStore(RedisKVStore):
    def __init__(self, *, ignore_match: bool = False, duplicate_scan: bool = False) -> None:
        super().__init__(space_query_index=False)
        self.fake = _RedisGlobFakeClient(
            ignore_match=ignore_match,
            duplicate_scan=duplicate_scan,
        )

    @property
    def client(self):
        return self.fake


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("plain", "plain"),
        ("org*", r"org\*"),
        ("u?1", r"u\?1"),
        ("team[ab]", r"team\[ab\]"),
        (r"a\b*c?[0-9]", r"a\\b\*c\?\[0-9\]"),
    ],
)
def test_escape_redis_glob_escapes_all_metacharacters(raw: str, expected: str) -> None:
    assert _escape_redis_glob(raw) == expected


@pytest.mark.parametrize(
    ("attacker_scope", "victim_scope"),
    [
        (Scope(org="*", space="s", user="u"), Scope(org="acme", space="s", user="u")),
        (Scope(org="acm?", space="s", user="u"), Scope(org="acme", space="s", user="u")),
        (Scope(org="acm[ez]", space="s", user="u"), Scope(org="acme", space="s", user="u")),
        (Scope(org="acme", space="*", user="u"), Scope(org="acme", space="prod", user="u")),
        (Scope(org="acme", space="s", user="*"), Scope(org="acme", space="s", user="alice")),
    ],
)
def test_scan_escapes_scope_wildcards_and_blocks_cross_tenant_leak(
    attacker_scope: Scope,
    victim_scope: Scope,
) -> None:
    store = _FakeRedisKVStore()
    store.insert(victim_scope, "memory/secret", b"victim-data")
    store.insert(attacker_scope, "memory/own", b"attacker-data")

    rows = store.scan(attacker_scope, "memory/")
    assert rows == [("memory/own", b"attacker-data")]
    assert len(store.fake.mget_calls) == 1
    assert all(b"victim" not in k for k in store.fake.mget_calls[0])


def test_scan_escapes_prefix_wildcards_and_backslashes() -> None:
    store = _FakeRedisKVStore()
    scope = Scope(org="acme", space="prod", user="alice")
    store.insert(scope, "item/a*b/1", b"star")
    store.insert(scope, "item/aXb/1", b"letter")
    store.insert(scope, "item/a?b/1", b"qmark")
    store.insert(scope, "item/a[0]b/1", b"bracket")
    store.insert(scope, r"item/a\b/1", b"slash")

    assert store.scan(scope, "item/a*b/") == [("item/a*b/1", b"star")]
    assert store.scan(scope, "item/a?b/") == [("item/a?b/1", b"qmark")]
    assert store.scan(scope, "item/a[0]b/") == [("item/a[0]b/1", b"bracket")]
    assert store.scan(scope, r"item/a\b/") == [(r"item/a\b/1", b"slash")]


def test_scan_filters_foreign_keys_before_mget_and_deduplicates_scan_repeats() -> None:
    store = _FakeRedisKVStore(ignore_match=True, duplicate_scan=True)
    scope_a = Scope(org="orgA", space="s1", user="u1")
    scope_b = Scope(org="orgB", space="s1", user="u1")
    store.insert(scope_a, "memory/k1", b"va")
    store.insert(scope_b, "memory/k1", b"vb")
    store.fake.data[b"\xff\xfe:nonutf8"] = b"junk"

    rows = store.scan(scope_a, "memory/")
    assert rows == [("memory/k1", b"va")]
    assert store.fake.mget_calls == [[b"orgA:s1:u1:_:_:memory/k1"]]


def test_list_inherits_wildcard_isolation_from_scan() -> None:
    store = _FakeRedisKVStore()
    victim = Scope(org="acme", space="prod", user="alice")
    attacker = Scope(org="acme", space="prod", user="*")
    victim_unit = MemoryUnit(
        id="u-victim",
        scope=victim,
        segments=[Segment(content="confidential")],
        temporal=Temporal(t_ingest=datetime(2026, 12, 10, tzinfo=UTC)),
    )
    store.insert(victim, memory_key(victim_unit.id), dumps(victim_unit))

    result = store.list(attacker)
    assert result.count == 0
    assert result.entries == []


def test_migration_records_escapes_scope_wildcards() -> None:
    store = _FakeRedisKVStore()
    victim = Scope(org="acme", space="prod", user="alice")
    attacker = Scope(org="*", space="prod", user="alice")
    store.insert(victim, memory_key("u-victim"), b"victim-payload")
    store.insert(attacker, memory_key("u-attacker"), b"attacker-payload")

    records = list(store.migration_records(attacker))
    assert [(r.key, r.value) for r in records] == [(memory_key("u-attacker"), b"attacker-payload")]
    assert store.fake.seen_patterns == [r"\*:prod:alice:_:_:/memory/*"]


def test_scopes_skips_invalid_legacy_namespaces_without_changing_keys() -> None:
    store = _FakeRedisKVStore(duplicate_scan=True)
    store.fake.data = dict.fromkeys(
        [b"team:..:_:_:_:old", b"team:ok:_:_:_:current", b"other:.:_:_:_:old",
         b"team:a/b:_:_:_:foreign", b"team:\x00:_:_:_:invalid", b"\xff"], b"value"
    )
    original = store.fake.data.copy()
    assert store.scopes() == [Scope(org="team", space="ok")]
    assert store.get(Scope(org="team", space="ok"), "current") == b"value"
    with pytest.raises(ValidationError):
        store.get(Scope(org="team", space=".."), "old")
    assert store.fake.data == original
