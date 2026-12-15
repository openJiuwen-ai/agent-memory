"""SQLite prefix queries use literal, case-sensitive matching."""

import pytest

from jiuwen_memory.common.type_def import Scope, memory_key
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore

pytestmark = pytest.mark.unit
SCOPE = Scope(org="acme", space="work", user="alice", agent="bot", session="s1")


@pytest.fixture
def store():
    backend = SQLiteKVStore(":memory:")
    yield backend
    backend.close()


@pytest.mark.parametrize(
    ("prefix", "other"),
    [
        ("user_a/", "userXa/"),
        ("user%a/", "userXYZa/"),
        ("user_a/", "USER_A/"),
        ("路径/", "其他/"),
        ("user\\a/", "usera/"),
        ("literal\x00part/", "literal\x00other/"),
        ("\x00part/", "\x00other/"),
    ],
)
def test_scan_matches_literal_prefix(store, prefix, other):
    store.insert(SCOPE, prefix, b"exact")
    store.insert(SCOPE, prefix + "item", b"child")
    store.insert(SCOPE, other + "item", b"unrelated")
    store.insert(SCOPE, prefix + "expired", b"expired", ttl=-1)
    store.insert(Scope(org="other"), prefix + "foreign", b"foreign")

    assert store.get(SCOPE, prefix + "item") == b"child"
    assert dict(store.scan(SCOPE, prefix)) == {prefix: b"exact", prefix + "item": b"child"}


def test_scan_empty_prefix_returns_all_live_keys(store):
    for key in ("", "plain", "UPPER", "percent%", "under_score", "中文"):
        store.insert(SCOPE, key, key.encode())
    store.insert(SCOPE, "expired", b"expired", ttl=-1)

    assert dict(store.scan(SCOPE)) == {
        key: key.encode() for key in ("", "plain", "UPPER", "percent%", "under_score", "中文")
    }


def test_migration_only_returns_exact_memory_namespace_across_pages(store):
    expected = [memory_key(f"{index:03d}") for index in range(130)]
    for key in expected:
        store.insert(SCOPE, key, b"value")
    for key in ("/MEMORY/000", "/Memory/001", "/messages/000"):
        store.insert(SCOPE, key, b"unrelated")
    store.insert(SCOPE, memory_key("expired"), b"expired", ttl=-1)
    store.insert(Scope(org="other"), memory_key("foreign"), b"foreign")

    records = list(store.migration_records(SCOPE))
    assert [record.key for record in records] == expected
    assert all(record.value == b"value" for record in records)
    resumed = list(store.migration_records(SCOPE, after=records[63].cursor))
    assert [record.key for record in resumed] == expected[64:]
