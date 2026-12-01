# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression coverage for the Redis integration fixtures' optional-service policy."""

import secrets
import traceback

import pytest

from tests.integration.storage import fixtures

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("no_lua", "setting", "expected"),
    [
        (False, None, pytest.skip.Exception),
        (True, None, pytest.skip.Exception),
        (False, "HOST", pytest.fail.Exception),
        (False, "PORT", pytest.fail.Exception),
        (False, "URL", pytest.fail.Exception),
        (True, "HOST", pytest.fail.Exception),
        (True, "NO_LUA_PORT", pytest.fail.Exception),
        (True, "NO_LUA_URL", pytest.fail.Exception),
        (False, "ACL_ADMIN_URL", pytest.fail.Exception),
    ],
)
def test_unreachable_explicit_redis_fails(monkeypatch, no_lua, setting, expected):
    import redis

    for suffix in ("HOST", "PORT", "URL", "NO_LUA_PORT", "NO_LUA_URL"):
        monkeypatch.delenv("AGENT_MEMORY_TEST_REDIS_" + suffix, raising=False)
    url = "redis://localhost:6300/0"
    if setting:
        value = {"HOST": "localhost", "PORT": "6300", "NO_LUA_PORT": "6300"}.get(setting, url)
        monkeypatch.setenv("AGENT_MEMORY_TEST_REDIS_" + setting, value)

    secret = "probe-canary"

    def unavailable(client):
        raise redis.ConnectionError(secret)

    monkeypatch.setattr(redis.Redis, "ping", unavailable)
    with (
        pytest.raises(expected) as failure,
        fixtures.redis_test_client(
            no_lua=no_lua, admin_url=url if setting == "ACL_ADMIN_URL" else None
        ),
    ):
        raise AssertionError("an unreachable Redis target was accepted")
    report = "".join(traceback.format_exception(failure.value))
    assert "probe-canary" not in report


@pytest.mark.parametrize(
    "error", ["AuthenticationError", "AuthorizationError", "ResponseError", "RuntimeError"]
)
def test_default_redis_probe_surfaces_service_and_programming_errors(monkeypatch, error):
    import redis

    for suffix in ("HOST", "PORT", "URL"):
        monkeypatch.delenv("AGENT_MEMORY_TEST_REDIS_" + suffix, raising=False)
    exception = RuntimeError if error == "RuntimeError" else getattr(redis.exceptions, error)

    def failed_ping(client):
        raise exception("probe error")

    monkeypatch.setattr(redis.Redis, "ping", failed_ping)
    expected = RuntimeError if error == "RuntimeError" else pytest.fail.Exception
    with pytest.raises(expected), fixtures.redis_test_client():
        raise AssertionError("an invalid Redis probe was accepted")


def test_redis_fixture_repr_omits_authenticated_url(monkeypatch):
    import redis

    password = secrets.token_hex(12)
    url = f"redis://fixture-user:{password}@localhost:6300/0"
    monkeypatch.setenv("AGENT_MEMORY_TEST_REDIS_URL", url)
    monkeypatch.setattr(redis.Redis, "ping", lambda client: True)
    with fixtures.redis_test_client() as endpoint:
        assert endpoint.url == url
        assert password not in repr(endpoint)


@pytest.mark.parametrize(
    ("no_lua", "expected"),
    [(False, "redis://[::1]:6400/0"), (True, "redis://[::1]:6402/0")],
)
def test_host_and_port_select_the_requested_redis(monkeypatch, no_lua, expected):
    import redis

    for suffix in ("URL", "NO_LUA_URL"):
        monkeypatch.delenv("AGENT_MEMORY_TEST_REDIS_" + suffix, raising=False)
    monkeypatch.setenv("AGENT_MEMORY_TEST_REDIS_HOST", "::1")
    monkeypatch.setenv("AGENT_MEMORY_TEST_REDIS_PORT", "6400")
    monkeypatch.setenv("AGENT_MEMORY_TEST_REDIS_NO_LUA_PORT", "6402")
    monkeypatch.setattr(redis.Redis, "ping", lambda client: True)
    with fixtures.redis_test_client(no_lua=no_lua) as endpoint:
        assert endpoint.url == expected
