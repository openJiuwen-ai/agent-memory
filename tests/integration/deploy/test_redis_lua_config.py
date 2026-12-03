# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""从部署配置文件展开环境变量，验证两个 Redis 工厂收到同一开关。"""

from pathlib import Path
from unittest.mock import patch

import pytest

from jiuwen_memory.common.lock.lock_impl import LockProducer, redis_lock
from jiuwen_memory.config import AssemblyContext
from jiuwen_memory.storage.kv_impl import KvProducer, redis_kv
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
    with patch.object(redis_kv, "RedisKVStore", wraps=redis_kv.RedisKVStore) as build_kv:
        KvProducer.build_named("default", ctx)
    with patch.object(
        redis_lock, "RedisLockProvider", wraps=redis_lock.RedisLockProvider
    ) as build_lock:
        LockProducer.build_named("dreaming", ctx)
    assert build_kv.call_args.kwargs["redis_lua"] is enabled
    assert build_lock.call_args.kwargs["redis_lua"] is enabled
