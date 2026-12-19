# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A configuration change takes effect on the next Redis operation."""

import pytest
from fakeredis import FakeRedis
from redis import Redis
from redis.exceptions import ResponseError

from jiuwen_memory.common.redis_compat import is_eval_disabled
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource
from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore

pytestmark = pytest.mark.unit

SCOPE = Scope(org="binding", user="user")
URL_A = "redis://original/0"
URL_B = "redis://next/0"


def test_bound_url_preserves_other_query_options(monkeypatch):
    observed = []

    def connect(url, **options):
        observed.append((url, options))
        return FakeRedis()

    monkeypatch.setattr(Redis, "from_url", connect)
    config = DictConfigSource({"kv_store.url": URL_A})
    store = RedisKVStore(config_source=config, space_query_index=False)
    store.health()
    socket_url = "unix:///tmp/redis-unit-test.sock"
    config.put(
        "kv_store.url",
        socket_url + "?db=3&decode%5Fresponses=0&client_name=unit%2Btest&decode_responses=true",
    )
    store.health()
    assert observed == [
        (URL_A, {"decode_responses": False}),
        (socket_url + "?db=3&client_name=unit%2Btest", {"decode_responses": False}),
    ]
    store.close()


def configured_client(clients, address):
    client = clients.get(address)
    assert client is not None, f"unexpected test Redis address: {address}"
    return client


@pytest.mark.parametrize(
    ("operation", "result", "final_value"),
    [
        (("compare_and_swap", (b"old", b"new"), {}), True, b"new"),
        (("compare_exchange", (b"old", b"new"), {}), True, b"new"),
        (("replace_if_value", (b"old", b"new"), {}), None, b"new"),
        (("delete_if_value", (b"old",), {}), True, None),
        (("migration_read", (), {"max_value_bytes": 3}), b"old", b"old"),
    ],
)
@pytest.mark.parametrize("mode", ["fallback", "retry"])
def test_config_switch_keeps_inflight_operation_on_original_redis(
    monkeypatch, operation, result, final_value, mode
):
    method, args, kwargs = operation
    config = DictConfigSource({"kv_store.url": URL_A})
    original, next_client = FakeRedis(), FakeRedis()
    clients = {URL_A: original, URL_B: next_client}
    monkeypatch.setattr(Redis, "from_url", lambda url, **options: configured_client(clients, url))
    original_store = RedisKVStore(url=URL_A, space_query_index=False)
    next_store = RedisKVStore(url=URL_B, space_query_index=False)
    for store in (original_store, next_store):
        store.insert(SCOPE, "key", b"old")
    store = RedisKVStore(
        config_source=config, space_query_index=False, redis_lua=mode == "fallback"
    )

    if mode == "fallback":
        def deny_eval(*args):
            config.put("kv_store.url", URL_B)
            raise ResponseError("unknown command 'EVAL'")

        monkeypatch.setattr(FakeRedis, "eval", deny_eval)
    else:
        # Change the watched value via another connection just before MULTI.
        with original.client() as leased:
            connection_type = type(leased.connection)
        send = connection_type.send_command

        def race_once(connection, command, *args, **kwargs):
            if command == "MULTI":
                monkeypatch.setattr(connection_type, "send_command", send)
                original_store.update(SCOPE, "key", b"old")
                config.put("kv_store.url", URL_B)
            return send(connection, command, *args, **kwargs)

        monkeypatch.setattr(connection_type, "send_command", race_once)

    # A different value makes an incorrectly rerouted read observable too.
    if method == "migration_read":
        next_store.update(SCOPE, "key", b"far too large")
    assert getattr(store, method)(SCOPE, "key", *args, **kwargs) == result
    assert original_store.read_many(SCOPE, ["key"]).get("key") == final_value
    assert store.get(SCOPE, "key") == (b"far too large" if method == "migration_read" else b"old")
    assert is_eval_disabled(original) == (mode == "fallback")
    assert not is_eval_disabled(next_client)


def test_config_switch_during_connect_pins_script_and_capability_memo(monkeypatch):
    config = DictConfigSource({"kv_store.url": URL_A})
    original, next_client = FakeRedis(), FakeRedis()

    def connect(url, **options):
        if url == URL_A:
            config.put("kv_store.url", URL_B)
            return original
        return next_client

    def deny_eval(*args):
        raise ResponseError("unknown command 'EVAL'")

    monkeypatch.setattr(FakeRedis, "eval", deny_eval)
    monkeypatch.setattr(Redis, "from_url", connect)
    store = RedisKVStore(config_source=config, space_query_index=False)
    assert store.compare_and_swap(SCOPE, "key", None, b"new")
    assert is_eval_disabled(original)
    assert not is_eval_disabled(next_client)
    assert not store.exists(SCOPE, "key")
    assert RedisKVStore(url=URL_A).get(SCOPE, "key") == b"new"


def test_zero_remaining_ttl_conflicts_without_changing_watched_value(monkeypatch):
    import time

    from jiuwen_memory.common.errors import ConflictError

    client = FakeRedis()
    monkeypatch.setattr(Redis, "from_url", lambda *args, **kwargs: client)
    store = RedisKVStore(url=URL_A, redis_lua=False, space_query_index=False)
    monkeypatch.setattr(time, "time", lambda: 100.0)
    store.insert(SCOPE, "key", b"old", ttl=1)
    # The fake server still contains the key with less than one millisecond left.
    monkeypatch.setattr(time, "time", lambda: 100.9999)
    assert store.exists(SCOPE, "key")
    assert store.remaining_ttl(SCOPE, "key") is None
    with pytest.raises(ConflictError):
        store.replace_if_value(SCOPE, "key", b"old", b"new")
    assert store.get(SCOPE, "key") == b"old"


def test_host_reconfiguration_during_lookup_keeps_connection_and_fingerprint_together(monkeypatch):
    class SwitchingConfig(DictConfigSource):
        def fetch(self, key):
            answer = super().fetch(key)
            if key == "kv_store.host" and answer == "original":
                self.put(key, "next")
            return answer

    clients = {"original": FakeRedis(), "next": FakeRedis()}
    monkeypatch.setattr("redis.Redis", lambda host, **options: configured_client(clients, host))
    store = RedisKVStore(
        config_source=SwitchingConfig({"kv_store.host": "original"}),
        redis_lua=False,
        space_query_index=False,
    )
    assert store.compare_and_swap(SCOPE, "key", None, b"original data")
    assert not store.exists(SCOPE, "key")
    assert clients["original"].dbsize() == 1
    assert clients["next"].dbsize() == 0
