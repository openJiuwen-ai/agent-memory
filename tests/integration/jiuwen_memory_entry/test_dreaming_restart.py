# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Dreaming 的 SQLite 实例锁应在进程被强杀后立即释放。"""

import multiprocessing
from contextlib import closing

import pytest

from jiuwen_memory.api import Credentials, Scope, Surface, new_request_context
from jiuwen_memory.control.engine_impl.dreaming_registry import DreamingRegistry
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
from jiuwen_memory_entry.core.dev_security import with_local_dev_security
from jiuwen_memory_entry.core.profiles import Config
from jiuwen_memory_entry.http_server.__main__ import DreamingRestoreError, HttpServer

pytestmark = pytest.mark.integration


def _build_server(path):
    memory = {
        "globals": {
            "dreaming_registry_store": "registry",
            "memory_consolidation": {"enabled": True},
        },
        "kv_store": {
            "registry": {"target": "sqlite", "params": {"db_path": str(path), "fixed_path": True}},
        },
    }
    return HttpServer.build(with_local_dev_security(Config(settings={"memory_api": memory})))


def _serve_until_killed(path, ready, stop):
    with closing(_build_server(path)) as server:
        server.start()
        security = new_request_context(
            server.authenticator.authenticate(Credentials()), surface=Surface.HTTP,
        )
        server.register_profile_owner(security)
        ready.set()
        stop.wait(60)


def test_http_restart_after_forced_exit_recovers_one_timer(tmp_path):
    path = tmp_path / "registry.db"
    owner = Scope(org="local", user="developer")
    ctx = multiprocessing.get_context("spawn")
    ready, stop = ctx.Event(), ctx.Event()
    process = ctx.Process(target=_serve_until_killed, args=(path, ready, stop))
    process.start()
    try:
        assert ready.wait(30), "the first HTTP runtime failed to start"
        with closing(SQLiteKVStore(str(path))) as store:
            registry = DreamingRegistry(store)
            before = registry.find(owner, "memory_consolidate")
            assert before is not None
            with closing(_build_server(path)) as duplicate:
                with pytest.raises(DreamingRestoreError, match="实例锁"):
                    duplicate.start()
            assert registry.find(owner, "memory_consolidate") == before
            assert process.is_alive()
            process.kill()
            process.join(10)
            assert process.exitcode not in (None, 0)
            with closing(_build_server(path)) as restarted:
                restarted.start()
                after = registry.find(owner, "memory_consolidate")
                assert after is not None and after.job_id != before.job_id
                assert after.generation == before.generation + 1
                restarted.restore_dreaming()
                assert registry.load_all() == [after]
            assert registry.acquire_instance_lock(), "normal close should also allow takeover"
            registry.release_instance_lock()
    finally:
        if process.is_alive():
            process.kill()
            process.join(10)
        process.close()
