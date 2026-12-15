"""分布式锁的契约与两个实现的行为校验。

契约是异步的，而本仓未装 pytest-asyncio，故沿用既有约定：同步用例内 ``asyncio.run``。

Redis 实现用假客户端校验**调用装配**（``SET NX PX`` 的参数、CAS 脚本的 keys/args），
Lua 语义由假客户端模拟而非真实执行——假客户端不能替代真 Redis 验证脚本的原子性，
这部分留给集成测试。互斥、租约、重入、看门狗等行为语义在 ``memory`` 实现上验证，
两个实现共用同一套 ``LockProvider`` 模板逻辑。
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

import pytest

import jiuwen_memory.common.lock.lock_impl  # noqa: F401  触发自注册
from jiuwen_memory.common.errors import BackendError, ValidationError
from jiuwen_memory.common.ingest_cancellation import IngestCancelled
from jiuwen_memory.common.lock import (
    KEY_PREFIX,
    LockHandle,
    LockProducer,
    LockTimeoutError,
)
from jiuwen_memory.common.lock.lock_impl import in_memory_lock
from jiuwen_memory.common.lock.lock_impl.in_memory_lock import InMemoryLockProvider
from jiuwen_memory.common.lock.lock_impl.redis_lock import _RELEASE_LUA, RedisLockProvider
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.config import AssemblyContext
from jiuwen_memory.control.engine_impl.dreaming_registry import DreamingRegistry
from tests.unit.common.fixtures import LockTestClock

pytestmark = pytest.mark.unit

_SCOPE = Scope(org="acme", space="prod", user="u1")


def _provider(*, lease_ms: int = 30_000, wait_timeout_ms: int = 0) -> InMemoryLockProvider:
    return InMemoryLockProvider(lease_ms=lease_ms, wait_timeout_ms=wait_timeout_ms)


async def _acquire_elsewhere(
    provider: InMemoryLockProvider,
    scope: Scope = _SCOPE,
    name: str = "write",
    *,
    wait_timeout_ms: int = 0,
) -> LockHandle:
    """从另一个 task 获取。

    同 task 内重复获取一定被判为重入（这是契约），故凡是要验证互斥的用例都必须换 task
    竞争，否则测到的是重入路径而非互斥路径。
    """
    return await asyncio.create_task(provider.acquire(scope, name, wait_timeout_ms=wait_timeout_ms))


async def _assert_held(
    provider: InMemoryLockProvider, scope: Scope = _SCOPE, name: str = "write"
) -> None:
    with pytest.raises(LockTimeoutError):
        await _acquire_elsewhere(provider, scope, name)


# -- 注册与装配 ------------------------------------------------------------------ #


def test_both_implementations_registered() -> None:
    assert LockProducer.known() == ["memory", "redis"]


def test_top_name_is_a_known_config_section() -> None:
    from jiuwen_memory.common.factory.factory import Factory

    assert "lock" in Factory.known_top_names()


def test_memory_builder_applies_lease_and_timeout(monkeypatch) -> None:
    clock = LockTestClock()
    monkeypatch.setattr(in_memory_lock, "time", types.SimpleNamespace(monotonic=clock.monotonic))
    provider = LockProducer.build(
        "memory", {"lease_ms": 200, "wait_timeout_ms": 30}, AssemblyContext()
    )
    assert isinstance(provider, InMemoryLockProvider)

    async def scenario() -> None:
        await provider.acquire(_SCOPE, "write")
        clock.advance(201)  # 超过配置的租约，锁过期，他人可获取。
        fresh = await _acquire_elsewhere(provider)
        await provider.release(fresh)

        await provider.acquire(_SCOPE, "write", lease_ms=30_000)

        started = time.monotonic()
        with pytest.raises(LockTimeoutError):
            await asyncio.create_task(provider.acquire(_SCOPE, "write"))
        assert time.monotonic() - started >= 0.02

    asyncio.run(scenario())


# -- 锁键 ------------------------------------------------------------------------ #


def test_key_renders_five_segments_with_placeholder() -> None:
    key = InMemoryLockProvider.build_key(_SCOPE, "write")
    assert key == f"{KEY_PREFIX}:v2/:acme:prod:u1:_:_:write"


def test_key_prefix_separates_locks_from_kv_namespace() -> None:
    """KV 数据键是版本化命名空间，锁必须带自己的前缀，否则共用一个库会撞键。"""
    assert InMemoryLockProvider.build_key(_SCOPE, "write").startswith(f"{KEY_PREFIX}:")


def test_key_escapes_separators_in_scope_values() -> None:
    key = InMemoryLockProvider.build_key(Scope(org="a/b", user="c:d"), "write")
    assert key == f"{KEY_PREFIX}:v2/:a%2Fb:_:c%3Ad:_:_:write"


def test_key_granularity_is_the_callers_choice() -> None:
    """同一用户下，scope 收窄或 name 变化都得到不同的键。"""
    user_level = InMemoryLockProvider.build_key(_SCOPE, "write")
    session_level = InMemoryLockProvider.build_key(
        Scope(org="acme", space="prod", user="u1", session="s1"), "write"
    )
    other_purpose = InMemoryLockProvider.build_key(_SCOPE, "evolve")
    assert len({user_level, session_level, other_purpose}) == 3


@pytest.mark.parametrize("name", ["", "   ", None])
def test_empty_name_rejected(name) -> None:
    with pytest.raises(ValidationError):
        InMemoryLockProvider.build_key(_SCOPE, name)


# -- 互斥与有界等待 --------------------------------------------------------------- #


def test_second_acquire_blocks_until_release() -> None:
    provider = _provider()

    async def scenario() -> list[str]:
        order: list[str] = []
        first = await provider.acquire(_SCOPE, "write")

        async def contender() -> None:
            handle = await provider.acquire(_SCOPE, "write", wait_timeout_ms=2_000)
            order.append("second-acquired")
            await provider.release(handle)

        task = asyncio.create_task(contender())
        await asyncio.sleep(0.05)
        order.append("first-releasing")
        await provider.release(first)
        await task
        return order

    assert asyncio.run(scenario()) == ["first-releasing", "second-acquired"]


def test_wait_timeout_zero_tries_once_then_raises() -> None:
    provider = _provider()

    async def scenario() -> None:
        await provider.acquire(_SCOPE, "write")
        started = time.monotonic()
        with pytest.raises(LockTimeoutError):
            await _acquire_elsewhere(provider)
        assert time.monotonic() - started < 0.05

    asyncio.run(scenario())


def test_bounded_wait_gives_up_instead_of_spinning_forever() -> None:
    provider = _provider()

    async def scenario() -> None:
        await provider.acquire(_SCOPE, "write")
        started = time.monotonic()
        with pytest.raises(LockTimeoutError):
            await _acquire_elsewhere(provider, wait_timeout_ms=100)
        elapsed = time.monotonic() - started
        assert 0.09 <= elapsed < 1.0

    asyncio.run(scenario())


def test_different_keys_do_not_contend() -> None:
    provider = _provider()

    async def scenario() -> None:
        await provider.acquire(_SCOPE, "write")
        other_user = await provider.acquire(Scope(org="acme", space="prod", user="u2"), "write")
        other_name = await provider.acquire(_SCOPE, "evolve")
        assert other_user.token != other_name.token

    asyncio.run(scenario())


# -- 租约 ------------------------------------------------------------------------ #


def test_lease_expiry_lets_another_holder_in(monkeypatch) -> None:
    provider = _provider(lease_ms=50)
    clock = LockTestClock()
    monkeypatch.setattr(in_memory_lock, "time", types.SimpleNamespace(monotonic=clock.monotonic))

    async def scenario() -> None:
        first = await provider.acquire(_SCOPE, "write")
        clock.advance(49)
        await _assert_held(provider)
        clock.advance(2)
        second = await _acquire_elsewhere(provider)
        assert second.token != first.token
        await provider.release(second)

    asyncio.run(scenario())


def test_stale_release_does_not_free_the_new_holders_lock(monkeypatch) -> None:
    """租约过期后他人拿到同名锁，原持有者的 release 必须是空操作。"""
    provider = _provider()
    clock = LockTestClock()
    monkeypatch.setattr(in_memory_lock, "time", types.SimpleNamespace(monotonic=clock.monotonic))

    async def scenario() -> None:
        stale = await provider.acquire(_SCOPE, "write", lease_ms=50)
        clock.advance(51)
        fresh = await _acquire_elsewhere(provider)
        assert fresh.token != stale.token

        await provider.release(stale)

        await _assert_held(provider)
        await provider.release(fresh)
        next_holder = await _acquire_elsewhere(provider)
        await provider.release(next_holder)

    asyncio.run(scenario())


def test_renew_extends_lease_and_fails_after_loss(monkeypatch) -> None:
    provider = _provider(lease_ms=200)
    clock = LockTestClock()
    monkeypatch.setattr(in_memory_lock, "time", types.SimpleNamespace(monotonic=clock.monotonic))

    async def scenario() -> None:
        handle = await provider.acquire(_SCOPE, "write")
        clock.advance(150)
        assert await provider.renew(handle) is True
        clock.advance(100)
        await _assert_held(provider)  # 已越过初始租约，但续期后的租约仍有效。

        clock.advance(101)  # 续期后的租约也到期。
        stolen = await _acquire_elsewhere(provider)
        assert stolen.token != handle.token
        assert await provider.renew(handle) is False
        await provider.release(stolen)

    asyncio.run(scenario())


# -- 重入 ------------------------------------------------------------------------ #


def test_same_task_reentry_returns_the_same_token() -> None:
    provider = _provider()

    async def scenario() -> None:
        outer = await provider.acquire(_SCOPE, "write")
        inner = await provider.acquire(_SCOPE, "write")
        assert inner.reentrant is True
        assert inner.token == outer.token

        await provider.release(inner)
        await _assert_held(provider)  # 内层释放只递减计数，不解锁

        await provider.release(outer)
        await _acquire_elsewhere(provider)

    asyncio.run(scenario())


def test_child_task_is_not_treated_as_reentry() -> None:
    """重入以 asyncio.Task 为身份边界：create_task 派生的子任务正常参与竞争。"""
    provider = _provider()

    async def scenario() -> None:
        await provider.acquire(_SCOPE, "write")

        async def child() -> None:
            with pytest.raises(LockTimeoutError):
                await provider.acquire(_SCOPE, "write", wait_timeout_ms=0)

        await asyncio.create_task(child())

    asyncio.run(scenario())


def test_nested_guard_starts_only_one_renewer() -> None:
    provider = _provider(lease_ms=30_000)

    async def scenario() -> None:
        before = len(asyncio.all_tasks())
        async with provider.guard(_SCOPE, "write"):
            outer_renewers = len(asyncio.all_tasks()) - before
            async with provider.guard(_SCOPE, "write") as inner:
                assert inner.reentrant is True
                assert len(asyncio.all_tasks()) - before == outer_renewers
        assert outer_renewers == 1

    asyncio.run(scenario())


# -- guard 与看门狗 --------------------------------------------------------------- #


def test_guard_releases_on_exception() -> None:
    provider = _provider()

    async def scenario() -> None:
        with pytest.raises(RuntimeError):
            async with provider.guard(_SCOPE, "write"):
                raise RuntimeError("boom")
        await provider.acquire(_SCOPE, "write", wait_timeout_ms=0)

    asyncio.run(scenario())


def test_watchdog_keeps_the_lock_past_its_lease(monkeypatch) -> None:
    provider = _provider(lease_ms=90)
    clock = LockTestClock()
    # 替换后端的 time 引用，不能改全局 time.monotonic，否则会影响事件循环及超时。
    monkeypatch.setattr(in_memory_lock, "time", types.SimpleNamespace(monotonic=clock.monotonic))

    async def scenario() -> None:
        renewed = asyncio.Event()
        renew_results: list[bool] = []
        original_renew = provider.renew

        async def observed_renew(handle, *, lease_ms=None):
            result = await original_renew(handle, lease_ms=lease_ms)
            renew_results.append(result)
            renewed.set()
            return result

        monkeypatch.setattr(provider, "renew", observed_renew)
        async with provider.guard(_SCOPE, "write") as handle:
            # 保留真实 guard/续租任务，每推进一次虚拟时间都等待后端实际完成续租。
            # 主机即使暂停超过 90ms，也不会意外推进测试中的租约时钟。
            for _ in range(9):
                renewed.clear()
                clock.advance(30)
                await asyncio.wait_for(renewed.wait(), timeout=5.0)
                assert handle.lost.is_set() is False
            assert clock.monotonic() > handle.lease_ms / 1000.0
            assert all(renew_results), "每轮都必须真实续租成功"
            await _assert_held(provider)
        fresh = await _acquire_elsewhere(provider)
        await provider.release(fresh)

    asyncio.run(scenario())


class _RenewFailingLockProvider(InMemoryLockProvider):
    """模拟后端在看门狗续租时报告已失去持有权。"""

    async def renew(self, handle: LockHandle, *, lease_ms: int | None = None) -> bool:
        return False


def test_watchdog_does_not_revive_an_expired_lease(monkeypatch) -> None:
    """模拟 CI 停顿超过租约：必须报告失锁，而不是为了续租测试恢复过期持有权。"""
    now = [100.0]
    monkeypatch.setattr(
        "jiuwen_memory.common.lock.lock_impl.in_memory_lock.time",
        types.SimpleNamespace(monotonic=lambda: now[0]),
    )
    provider = _provider(lease_ms=90)

    async def scenario() -> None:
        async with provider.guard(_SCOPE, "write") as handle:
            now[0] += 0.10
            await asyncio.wait_for(handle.lost.wait(), timeout=5.0)
            fresh = await _acquire_elsewhere(provider)
            assert fresh.token != handle.token
            assert await provider.renew(handle) is False
        await _assert_held(provider)  # 旧 guard 的释放也不能删除新持有者。
        await provider.release(fresh)

    asyncio.run(scenario())


def test_watchdog_signals_loss_instead_of_silently_continuing() -> None:
    provider = _RenewFailingLockProvider(lease_ms=90, wait_timeout_ms=0)

    async def scenario() -> None:
        async with provider.guard(_SCOPE, "write") as handle:
            await asyncio.wait_for(handle.lost.wait(), timeout=1.0)
            assert handle.lost.is_set() is True

    asyncio.run(scenario())


def test_guard_without_auto_renew_starts_no_task() -> None:
    provider = _provider()

    async def scenario() -> None:
        before = len(asyncio.all_tasks())
        async with provider.guard(_SCOPE, "write", auto_renew=False):
            assert len(asyncio.all_tasks()) == before

    asyncio.run(scenario())


# -- Redis 实现：调用装配 ---------------------------------------------------------- #


class _FakeScript:
    """模拟 redis-py 的 Script 对象；按脚本源码分派到对应的 CAS 语义。"""

    def __init__(self, backing: _FakeRedis, source: str) -> None:
        self._backing = backing
        self._source = source

    async def __call__(self, keys, args, client=None):
        self._backing.calls.append((self._source, list(keys), list(args)))
        key = keys[0]
        if self._backing.store.get(key) != args[0]:
            return 0
        if "DEL" in self._source:
            self._backing.store.pop(key, None)
            return 1
        self._backing.expiries[key] = int(args[1])
        return 1


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.expiries: dict[str, int] = {}
        self.calls: list[tuple] = []
        self.set_calls: list[dict] = []
        self.pinged = False
        self.connection_url: str | None = None
        self.connection_options: dict = {}

    async def set(self, key, value, nx=False, px=None):
        self.set_calls.append({"key": key, "value": value, "nx": nx, "px": px})
        if nx and key in self.store:
            return None
        self.store[key] = value
        self.expiries[key] = px
        return True

    def register_script(self, source: str) -> _FakeScript:
        return _FakeScript(self, source)

    async def aclose(self) -> None:
        pass

    async def ping(self) -> bool:
        self.pinged = True
        return True


def _install_fake_redis(monkeypatch, fake: _FakeRedis) -> None:
    """在模块边界替换 redis.asyncio，保留 Provider 的惰性建连与脚本注册路径。"""

    class _RedisFactory:
        @staticmethod
        def from_url(url: str, **options) -> _FakeRedis:
            fake.connection_url = url
            fake.connection_options = options
            return fake

    redis_module = types.ModuleType("redis")
    redis_module.asyncio = types.SimpleNamespace(Redis=_RedisFactory)
    monkeypatch.setitem(sys.modules, "redis", redis_module)


def _redis_provider(monkeypatch, **kwargs) -> tuple[RedisLockProvider, _FakeRedis]:
    fake = _FakeRedis()
    _install_fake_redis(monkeypatch, fake)
    provider = RedisLockProvider(url="redis://localhost:6379/1", **kwargs)
    return provider, fake


def test_redis_acquire_uses_set_nx_px(monkeypatch) -> None:
    provider, fake = _redis_provider(monkeypatch, lease_ms=30_000)

    handle = asyncio.run(provider.acquire(_SCOPE, "write"))

    assert fake.set_calls == [
        {
            "key": f"{KEY_PREFIX}:v2/:acme:prod:u1:_:_:write",
            "value": handle.token,
            "nx": True,
            "px": 30_000,
        }
    ]


def test_redis_release_is_a_cas_on_the_token(monkeypatch) -> None:
    provider, fake = _redis_provider(monkeypatch)

    async def scenario() -> None:
        handle = await provider.acquire(_SCOPE, "write")
        await provider.release(handle)
        assert handle.key not in fake.store

        # 他人持有时，本方的释放不得删掉这把锁
        fake.store[handle.key] = "someone-else"
        await provider.release(handle)
        assert fake.store[handle.key] == "someone-else"

    asyncio.run(scenario())
    assert all(source is _RELEASE_LUA for source, _, _ in fake.calls)


def test_redis_renew_is_a_cas_and_reports_loss(monkeypatch) -> None:
    provider, fake = _redis_provider(monkeypatch, lease_ms=1_000)

    async def scenario() -> None:
        handle = await provider.acquire(_SCOPE, "write")
        assert await provider.renew(handle, lease_ms=5_000) is True
        assert fake.expiries[handle.key] == 5_000

        fake.store[handle.key] = "someone-else"
        assert await provider.renew(handle) is False

    asyncio.run(scenario())


def test_redis_health_pings(monkeypatch) -> None:
    provider, fake = _redis_provider(monkeypatch)
    asyncio.run(provider.health())
    assert fake.pinged is True


def test_redis_acquire_times_out_when_held(monkeypatch) -> None:
    provider, fake = _redis_provider(monkeypatch)
    fake.store[f"{KEY_PREFIX}:v2/:acme:prod:u1:_:_:write"] = "someone-else"

    with pytest.raises(LockTimeoutError):
        asyncio.run(provider.acquire(_SCOPE, "write", wait_timeout_ms=0))


def test_redis_connect_failure_is_a_backend_error() -> None:
    """fail-closed：建连失败一律抛错，不静默降级为无锁。"""
    provider = RedisLockProvider(url="not-a-url")
    handle = LockHandle(key="k", token="t", lease_ms=1)

    with pytest.raises(BackendError):
        asyncio.run(provider.release(handle))


# -- Redis builder：装配期 TLS 校验 ------------------------------------------------ #


def _build_redis(params: dict):
    return LockProducer.build("redis", params, AssemblyContext())


def test_redis_builder_requires_url() -> None:
    with pytest.raises(ValidationError):
        _build_redis({})


def test_redis_builder_defaults_lease_and_timeout(monkeypatch) -> None:
    provider = _build_redis({"url": "redis://localhost:6379/1"})
    fake = _FakeRedis()
    _install_fake_redis(monkeypatch, fake)

    asyncio.run(provider.acquire(_SCOPE, "write", wait_timeout_ms=0))
    assert fake.set_calls[0]["px"] == 30_000


def test_redis_builder_allows_plaintext_when_verify_off(monkeypatch) -> None:
    provider = _build_redis({"url": "redis://localhost:6379/1", "ssl_verify": "false"})
    fake = _FakeRedis()
    _install_fake_redis(monkeypatch, fake)

    assert provider.client is fake
    assert fake.connection_options == {"decode_responses": True}


def test_redis_builder_requires_ca_cert_when_verify_on() -> None:
    with pytest.raises(ValidationError):
        _build_redis({"url": "rediss://localhost:6379/1", "ssl_verify": "true"})


def test_redis_builder_rejects_plaintext_scheme_when_verify_on(tmp_path) -> None:
    ca = tmp_path / "ca.pem"
    ca.write_text("x")
    with pytest.raises(ValidationError):
        _build_redis(
            {
                "url": "redis://localhost:6379/1",
                "ssl_verify": "true",
                "ssl_ca_cert": str(ca),
            }
        )


def test_redis_builder_rejects_tls_query_params_when_verify_on(tmp_path) -> None:
    """URL query 会覆盖 kwargs 并可能悄悄关掉校验，必须拦在装配期。"""
    ca = tmp_path / "ca.pem"
    ca.write_text("x")
    with pytest.raises(ValidationError):
        _build_redis(
            {
                "url": "rediss://localhost:6379/1?ssl_cert_reqs=none",
                "ssl_verify": "true",
                "ssl_ca_cert": str(ca),
            }
        )


def test_redis_builder_passes_ca_cert_when_verify_on(monkeypatch, tmp_path) -> None:
    ca = tmp_path / "ca.pem"
    ca.write_text("x")
    provider = _build_redis(
        {
            "url": "rediss://localhost:6379/1",
            "ssl_verify": "true",
            "ssl_ca_cert": str(ca),
        }
    )
    fake = _FakeRedis()
    _install_fake_redis(monkeypatch, fake)

    assert provider.client is fake
    assert fake.connection_options == {
        "decode_responses": True,
        "ssl_ca_certs": str(ca),
    }


# ---- F10：互斥范围声明与内存锁的跨线程/跨事件循环原子性 -------------------- #


def test_mutex_scope_defaults_process_redis_cross_instance() -> None:
    from jiuwen_memory.common.lock import MutexScope

    assert InMemoryLockProvider().mutex_scope is MutexScope.PROCESS, (
        "进程内锁必须如实声明为 PROCESS，不能冒充跨实例"
    )
    redis_provider = RedisLockProvider(url="redis://localhost:6379/0")
    assert redis_provider.mutex_scope is MutexScope.CROSS_INSTANCE, (
        "Redis 锁跨实例生效，multi_instance 部署依赖这条声明"
    )


def test_in_memory_lock_atomic_across_event_loops() -> None:
    """同步 add 每次 asyncio.run 新建事件循环，HTTP 又是多线程：CAS 必须真正互斥。"""
    provider = InMemoryLockProvider(lease_ms=30_000, wait_timeout_ms=0)
    barrier = threading.Barrier(8)

    def attempt() -> bool:
        async def run() -> bool:
            barrier.wait(timeout=5)
            try:
                await provider.acquire(_SCOPE, "infer_write", wait_timeout_ms=0)
            except LockTimeoutError:
                return False
            return True

        return asyncio.run(run())

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(lambda _: attempt(), range(8)))

    assert sum(outcomes) == 1, "同键并发获取必须恰好一个成功"


def test_defaults_declare_memory_lock() -> None:
    from jiuwen_memory.config.defaults import default_config_dict

    config = default_config_dict()
    assert config["lock"]["default"]["target"] == "memory", (
        "基线必须显式声明 memory 锁；写入链路不在代码里兜底"
    )


@pytest.fixture
def loop_bound_redis(monkeypatch):
    """Model redis-py loop affinity with a shared Redis keyspace across connections."""
    clients = []
    store = {}

    class LoopBoundRedis(_FakeRedis):
        def __init__(self):
            super().__init__()
            self.store = store
            self.loop = None
            self.closed = False
            self.registered_scripts = []

        def _check_open(self):
            assert not self.closed, "Redis operation used a closed client"
            loop = asyncio.get_running_loop()
            if self.loop is None:
                self.loop = loop
            assert loop is self.loop, "Redis connection reused across loops"

        async def set(self, *args, **kwargs):
            self._check_open()
            return await super().set(*args, **kwargs)

        def register_script(self, source):
            self.registered_scripts.append(source)
            script = super().register_script(source)

            async def run(*, keys, args, client=None):
                self._check_open()
                return await script(keys, args, client=client)

            return run

        async def ping(self):
            self._check_open()
            return await super().ping()

        async def aclose(self):
            self._check_open()
            self.closed = True
            await super().aclose()

    def from_url(*args, **kwargs):
        client = LoopBoundRedis()
        clients.append(client)
        return client

    module = types.ModuleType("redis")
    module.asyncio = types.SimpleNamespace(Redis=types.SimpleNamespace(from_url=from_url))
    monkeypatch.setitem(sys.modules, "redis", module)
    return RedisLockProvider(url="redis://localhost"), clients, store


def test_redis_guards_finish_before_their_request_loop_closes(loop_bound_redis) -> None:
    """模拟 HTTP 连续 asyncio.run；连接与关闭必须都属于创建连接的循环。"""
    provider, clients, store = loop_bound_redis

    async def request():
        async with provider.guard(_SCOPE, "write", wait_timeout_ms=0) as handle:
            assert await provider.renew(handle), "the active request must be able to renew"

    asyncio.run(request())
    asyncio.run(request())
    assert not store, "either request left its lock behind"
    assert all(client.closed for client in clients), "request left an open Redis connection"


def test_redis_reuses_script_wrappers_only_within_their_pool(loop_bound_redis) -> None:
    provider, clients, store = loop_bound_redis

    async def run_writes():
        await provider.open_connection()
        try:
            for _ in range(2):
                async with provider.guard(_SCOPE, "write", auto_renew=False) as handle:
                    assert await provider.renew(handle), "each write must be able to renew its lock"
                assert not store, "each write must release its lock"
        finally:
            await provider.close_connection()

    asyncio.run(run_writes())
    asyncio.run(run_writes())

    assert len(clients) == 2
    for client in clients:
        assert len(client.calls) == 4
        assert len(client.registered_scripts) == len(set(client.registered_scripts)) == 2, (
            "each pool must register its renew and release wrappers once"
        )


def test_redis_overlapping_guards_keep_pool_until_last_release(loop_bound_redis) -> None:
    provider, clients, store = loop_bound_redis

    async def requests():
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def overlapping_request():
            async with provider.guard(_SCOPE, "second") as handle:
                entered.set()
                await finish.wait()
                assert await provider.renew(handle), "remaining guard must still own its token"

        async with provider.guard(_SCOPE, "first"):
            task = asyncio.create_task(overlapping_request())
            await asyncio.wait_for(entered.wait(), timeout=2)
        try:
            assert len(clients) == 1 and not clients[0].closed, "peer still holds a guard"
        finally:
            finish.set()
            await task

    asyncio.run(requests())
    assert not store and clients[0].closed, "both guards must release before the pool closes"


def test_dreaming_keeper_reuses_pool_and_closes_it_on_shutdown(
    loop_bound_redis, monkeypatch
) -> None:
    provider, clients, store = loop_bound_redis
    registry = DreamingRegistry(None, lock=provider)
    renewals = threading.Semaphore(0)
    renew = provider.renew

    async def observe_renewal(handle, *, lease_ms=None):
        result = await renew(handle, lease_ms=lease_ms)
        if result:
            renewals.release()
        return result

    monkeypatch.setattr(provider, "renew", observe_renewal)
    try:
        assert registry.acquire_instance_lock(ttl_seconds=1.5)
        for _ in range(2):
            assert renewals.acquire(timeout=5), "Dreaming did not renew the instance lock"
        assert registry.owns_instance_lock

        assert len(clients) == 1 and not clients[0].closed, (
            "Dreaming must keep one connection pool across acquires and renewals"
        )

        async def request():
            async with provider.guard(_SCOPE, "write"):
                pass

        asyncio.run(request())
        assert len(clients) == 2 and clients[1].closed, (
            "the same provider's temporary request loop must close its own pool"
        )
        assert not clients[0].closed, "the request must leave the Dreaming pool open"
    finally:
        registry.release_instance_lock()

    assert len(clients) == 2 and all(client.closed for client in clients)
    assert not store, "Dreaming shutdown must also release its lease"


@pytest.mark.parametrize("precreate", [False, True], ids=["async-client", "sync-precreated"])
def test_redis_raw_client_closes_only_on_its_owner_loop(loop_bound_redis, precreate) -> None:
    provider, clients, _ = loop_bound_redis
    precreated = provider.client if precreate else None

    with asyncio.Runner() as owner, asyncio.Runner() as peer:
        async def open_raw():
            raw = provider.client
            await raw.ping()
            return raw

        async def use_and_close_peer_pool():
            await provider.open_connection()
            await provider.health()
            await provider.close_connection()
            with pytest.raises(BackendError, match="different event loop"):
                _ = provider.client

        raw = owner.run(open_raw())
        if precreate:
            assert raw is precreated
        try:
            peer.run(use_and_close_peer_pool())
            assert len(clients) == 2 and clients[1].closed
            assert not raw.closed
            owner.run(raw.ping())
        finally:
            owner.run(provider.close_connection())
        assert raw.closed


async def _fail_to_close(self):
    raise TimeoutError("connection teardown timed out")


@pytest.mark.parametrize("close_fails", [False, True], ids=["clean-close", "failed-close"])
@pytest.mark.parametrize("error_type", [LockTimeoutError, IngestCancelled, ValueError])
def test_redis_guard_keeps_original_exception(
    loop_bound_redis, monkeypatch, caplog, close_fails, error_type
) -> None:
    provider, clients, store = loop_bound_redis
    key = provider.build_key(_SCOPE, "write")

    if close_fails:
        monkeypatch.setattr(_FakeRedis, "aclose", _fail_to_close)

    async def request():
        async with provider.guard(_SCOPE, "write", wait_timeout_ms=0):
            assert error_type is not LockTimeoutError, "entered critical section without the lock"
            raise error_type("critical section stopped")

    if error_type is LockTimeoutError:
        store[key] = "held-by-peer"

    with pytest.raises(error_type):
        asyncio.run(request())

    assert len(clients) == 1 and clients[0].closed
    assert store == ({key: "held-by-peer"} if error_type is LockTimeoutError else {})
    assert ("auto-close failed" in caplog.text) is close_fails


def test_redis_auto_close_error_preserves_acquired_handle(loop_bound_redis, monkeypatch) -> None:
    provider, clients, store = loop_bound_redis

    monkeypatch.setattr(_FakeRedis, "aclose", _fail_to_close)

    async def request():
        handle = await provider.acquire(_SCOPE, "write", wait_timeout_ms=0)
        assert store[handle.key] == handle.token
        await provider.release(handle)

    asyncio.run(request())
    assert len(clients) == 2 and all(client.closed for client in clients)
    assert not store


def test_redis_explicit_close_reports_failure(loop_bound_redis, monkeypatch) -> None:
    provider, clients, _ = loop_bound_redis

    monkeypatch.setattr(_FakeRedis, "aclose", _fail_to_close)

    async def owner():
        await provider.open_connection()
        with pytest.raises(BackendError, match="redis lock close"):
            await provider.close_connection()

    asyncio.run(owner())
    assert len(clients) == 1 and clients[0].closed


def test_redis_auto_close_preserves_task_cancellation(loop_bound_redis, monkeypatch) -> None:
    provider, _, _ = loop_bound_redis

    async def cancel_close(self):
        raise asyncio.CancelledError

    monkeypatch.setattr(_FakeRedis, "aclose", cancel_close)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(provider.health())


def test_redis_open_and_close_during_borrow(loop_bound_redis) -> None:
    provider, clients, store = loop_bound_redis

    async def request():
        async with provider.guard(_SCOPE, "write"):
            await provider.open_connection()
            await provider.open_connection()
            assert len(clients) == 1
        assert not clients[0].closed, "explicit opening must retain the borrowed pool"

        async with provider.guard(_SCOPE, "write") as handle:
            await provider.close_connection()
            await provider.close_connection()
            assert not clients[0].closed, "close must wait for the active borrower"
            assert await provider.renew(handle)
        assert len(clients) == 1 and clients[0].closed

    asyncio.run(request())
    assert not store


def test_redis_concurrent_request_loops_use_distinct_pools(loop_bound_redis) -> None:
    provider, clients, store = loop_bound_redis
    both_inside = threading.Barrier(2)

    def run_request(name):
        async def request():
            async with provider.guard(_SCOPE, name) as handle:
                await provider.health()
                both_inside.wait(timeout=5)
                assert await provider.renew(handle)

        asyncio.run(request())

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(run_request, ("first", "second")))
    assert len(clients) == 2 and len({client.loop for client in clients}) == 2
    assert all(client.closed for client in clients) and not store


@pytest.mark.parametrize("error_type", [LockTimeoutError, BackendError])
def test_dreaming_retry_reuses_keeper_pool(loop_bound_redis, monkeypatch, error_type) -> None:
    provider, clients, store = loop_bound_redis
    registry = DreamingRegistry(None, lock=provider)
    original_set = _FakeRedis.set
    attempts = []

    async def fail_first_set(self, *args, **kwargs):
        attempts.append(self)
        if len(attempts) == 1:
            if error_type is BackendError:
                raise ConnectionError("Redis unavailable")
            return None
        return await original_set(self, *args, **kwargs)

    monkeypatch.setattr(_FakeRedis, "set", fail_first_set)
    try:
        if error_type is BackendError:
            with pytest.raises(BackendError, match="Redis unavailable"):
                registry.acquire_instance_lock()
        else:
            assert not registry.acquire_instance_lock()
        assert len(clients) == 1 and not clients[0].closed
        assert registry.acquire_instance_lock()
        assert attempts == [clients[0], clients[0]]
    finally:
        registry.release_instance_lock()
    assert len(clients) == 1 and clients[0].closed
    assert not store
