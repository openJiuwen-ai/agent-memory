# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""从部署配置文件展开环境变量，验证两个 Redis 工厂收到同一开关。"""

import asyncio
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from fakeredis import FakeRedis
from fakeredis.aioredis import FakeRedis as AsyncFakeRedis
from redis import Redis
from redis.asyncio import Redis as AsyncRedis

from jiuwen_memory.common.lock.lock_impl import LockProducer
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.config import AssemblyContext
from jiuwen_memory.storage.kv_impl import KvProducer
from jiuwen_memory_entry.core.config_loader import load_layer

pytestmark = pytest.mark.integration
DEPLOY = Path(__file__).resolve().parents[3] / "deploy" / "docker"


@pytest.mark.parametrize("template", ["online", "local"])
@pytest.mark.parametrize(("value", "enabled"), [(None, True), ("off", False)])
def test_redis_lua_reaches_both_providers(template, value, enabled, monkeypatch):
    if value is None:
        monkeypatch.delenv("REDIS_LUA", raising=False)
    else:
        monkeypatch.setenv("REDIS_LUA", value)
    config = load_layer(str(DEPLOY / template / "config.yml"))["memory_api"]
    ctx = AssemblyContext.from_dict(config)
    kv = KvProducer.build_named("default", ctx)
    lock = LockProducer.build_named("dreaming", ctx)
    client = FakeRedis()
    with patch.object(Redis, "from_url", return_value=client), patch.object(
        FakeRedis, "eval", return_value=1
    ) as eval_call:
        assert kv.compare_and_swap(Scope(org="template"), "mode", None, b"value")
        assert eval_call.called is enabled
        kv.close()
    async_client = AsyncFakeRedis(decode_responses=True)
    register = Mock(wraps=async_client.register_script)
    with patch.object(AsyncRedis, "from_url", return_value=async_client), patch.object(
        async_client, "register_script", register
    ):
        assert lock.client is async_client
        # 脚本在首次 renew/release 时才惰性注册，仅建连不会触发。health() 是启动期
        # 预热脚本的入口：与 renew/release 共用连接池，且按同一开关决定是否注册。
        asyncio.run(lock.health())
        assert register.called is enabled, f"REDIS_LUA={value!r} 未传达到锁的 Lua 开关"
        if enabled:
            assert register.call_count == 2, "续期与释放各注册一个脚本"
