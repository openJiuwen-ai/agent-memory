# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the actual replacement script with a deterministic PTTL boundary."""

import secrets

import pytest

from jiuwen_memory.common.errors import BackendError, ConflictError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.storage._support import scope_namespace
from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore
from tests.integration.storage.fixtures import redis_test_client

pytestmark = pytest.mark.integration


def test_zero_remaining_ttl_conflicts_without_making_lua_replacement_permanent(monkeypatch):
    scope = Scope(org="conditional-expiry-" + secrets.token_hex(10), user="tester")
    # Override just the PTTL response inside the actual Redis Lua runtime. Waiting
    # for a client request to arrive in a particular millisecond is timing-dependent.
    zero_ttl = """
    local backend = redis
    local redis = {call = function(command, ...)
        if string.upper(command) == 'PTTL' then return 0 end
        return backend.call(command, ...)
    end}
    """
    with redis_test_client() as service:
        store = RedisKVStore(url=service.url, space_query_index=False)
        try:
            store.insert(scope, "key", b"old", ttl=60)

            def eval_with_zero_pttl(client, script, *args):
                return client.execute_command("EVAL", zero_ttl + script, *args)

            monkeypatch.setattr(type(store.client), "eval", eval_with_zero_pttl)
            with pytest.raises(ConflictError):
                store.replace_if_value(scope, "key", b"old", b"new")
            assert store.get(scope, "key") == b"old"
            assert 0 < store.remaining_ttl(scope, "key") <= 60
        finally:
            try:
                store.delete(scope, "key")
            finally:
                store.close()


@pytest.mark.parametrize("lua", [True, False], ids=["lua", "watch"])
@pytest.mark.parametrize("method", ["compare_exchange", "replace_if_value"])
def test_replacement_preserves_server_deadline(lua, method):
    scope = Scope(org="conditional-deadline-" + secrets.token_hex(10), user="tester")
    with redis_test_client() as service:
        store = RedisKVStore(url=service.url, redis_lua=lua, space_query_index=False)
        try:
            store.insert(scope, "key", b"old", ttl=60)
            [name] = service.client.scan_iter(match=scope_namespace(scope) + ":*")
            deadline = service.client.pexpiretime(name)
            getattr(store, method)(scope, "key", b"old", b"new")
            assert store.get(scope, "key") == b"new"
            assert service.client.pexpiretime(name) == deadline
        finally:
            try:
                store.delete(scope, "key")
            finally:
                store.close()


@pytest.mark.parametrize("server_error", ["ERR syntax error", "NOPERM SET denied"])
def test_lua_only_retries_unsupported_keepttl_option(monkeypatch, server_error):
    scope = Scope(org="conditional-legacy-" + secrets.token_hex(10), user="tester")
    server = """
    local backend = redis
    local redis = {call = backend.call, pcall = function(command, key, value, option)
        if command == 'SET' and option == 'KEEPTTL' then return {err=ARGV[4]} end
        return backend.pcall(command, key, value, option)
    end}
    """
    with redis_test_client() as service:
        store = RedisKVStore(url=service.url, space_query_index=False)
        try:
            store.insert(scope, "key", b"old", ttl=60)

            def eval_with_set_error(client, script, *args):
                return client.execute_command("EVAL", server + script, *args, server_error)

            monkeypatch.setattr(type(store.client), "eval", eval_with_set_error)
            if server_error == "ERR syntax error":
                store.replace_if_value(scope, "key", b"old", b"new")
                assert store.get(scope, "key") == b"new"
            else:
                with pytest.raises(BackendError):
                    store.replace_if_value(scope, "key", b"old", b"new")
                assert store.get(scope, "key") == b"old"
            assert 0 < store.remaining_ttl(scope, "key") <= 60
        finally:
            try:
                store.delete(scope, "key")
            finally:
                store.close()
