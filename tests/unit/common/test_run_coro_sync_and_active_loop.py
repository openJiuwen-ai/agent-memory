# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for run_coro_sync and calling sync LocalMemoryAPI inside an active event loop."""

from __future__ import annotations

import asyncio
import contextvars
import threading
import warnings
from concurrent.futures import ThreadPoolExecutor

import pytest

from jiuwen_memory.api.memory_api import Context, DisclosureLevel
from jiuwen_memory.api.memory_api_impl.assembly import assemble, new_request_context
from jiuwen_memory.common.loop_runner import run_coro_sync
from jiuwen_memory.common.security.types import AuthContext, Surface
from jiuwen_memory.common.type_def import Scope

pytestmark = pytest.mark.unit

_TRACE_VAR: contextvars.ContextVar[str] = contextvars.ContextVar("trace_var", default="unset")


class _CustomBoomError(Exception):
    """Sentinel exception for propagation tests."""


def test_outside_running_loop_executes_directly_on_caller_thread() -> None:
    """Outside a running loop, run_coro_sync runs directly on the caller thread."""
    caller_tid = threading.get_ident()

    async def _work() -> tuple[int, str]:
        await asyncio.sleep(0)
        return threading.get_ident(), "ok"

    tid, val = run_coro_sync(_work())
    assert val == "ok"
    assert tid == caller_tid


def test_inside_running_loop_succeeds_and_preserves_contextvars() -> None:
    """Inside an active loop, run_coro_sync offloads to a worker thread and copies contextvars."""
    caller_tid = threading.get_ident()

    async def _inner() -> tuple[int, str]:
        await asyncio.sleep(0)
        return threading.get_ident(), _TRACE_VAR.get()

    async def _outer() -> tuple[int, str]:
        token = _TRACE_VAR.set("req-ctx-42")
        try:
            return run_coro_sync(_inner())
        finally:
            _TRACE_VAR.reset(token)

    tid, ctx_val = asyncio.run(_outer())
    assert tid != caller_tid
    assert ctx_val == "req-ctx-42"


def test_exception_propagation_outside_and_inside_loop() -> None:
    """Exceptions propagate faithfully both outside and inside an active event loop."""

    async def _fail() -> None:
        await asyncio.sleep(0)
        raise _CustomBoomError("boom-detail")

    with pytest.raises(_CustomBoomError, match="boom-detail"):
        run_coro_sync(_fail())

    async def _outer() -> None:
        with pytest.raises(_CustomBoomError, match="boom-detail"):
            run_coro_sync(_fail())

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        asyncio.run(_outer())
    assert not [w for w in caught if "was never awaited" in str(w.message)]


def test_concurrent_calls_inside_active_loops() -> None:
    """Concurrent threads with active event loops can call run_coro_sync safely."""

    def _thread_main(idx: int) -> int:
        async def _coro() -> int:
            await asyncio.sleep(0.005)
            return idx * 10

        async def _outer() -> int:
            return run_coro_sync(_coro())

        return asyncio.run(_outer())

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_thread_main, range(6)))

    assert sorted(results) == [0, 10, 20, 30, 40, 50]


def test_timeout_cancels_hanging_coro_inside_active_loop() -> None:
    """A hanging coroutine inside an active loop times out cleanly with TimeoutError."""

    async def _hang() -> None:
        await asyncio.sleep(10.0)

    async def _outer() -> None:
        with pytest.raises(TimeoutError, match="timed out"):
            run_coro_sync(_hang(), timeout=0.05)

    asyncio.run(_outer())


def test_inner_timeout_error_is_propagated_unmodified() -> None:
    """TimeoutError raised by the coroutine itself is propagated without being rewritten."""

    async def _raise_inner_timeout() -> None:
        await asyncio.sleep(0)
        raise TimeoutError("inner-original")

    async def _outer() -> None:
        with pytest.raises(TimeoutError, match="inner-original"):
            run_coro_sync(_raise_inner_timeout(), timeout=5.0)

    asyncio.run(_outer())


def test_sync_add_and_search_succeed_inside_asyncio_run() -> None:
    """LocalMemoryAPI.add() and search() work inside an active asyncio event loop."""
    api = assemble()
    scope = Scope(org="test-active-loop", agent="worker")
    security = new_request_context(AuthContext(actor=scope), surface=Surface.INTERNAL)
    try:

        async def _inside_workflow() -> tuple[int, int]:
            units = api.add(
                "Use parameterized SQL queries to prevent CWE-89 SQL injection.",
                scope,
                security=security,
                tags=["sqli", "remediation"],
            )
            res = api.search(
                "parameterized SQL injection",
                Context(scope=scope),
                security=security,
                top_k=3,
                disclosure=DisclosureLevel.L2,
            )
            return len(units or []), len(getattr(res, "items", []) or [])

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)
            added_count, hit_count = asyncio.run(_inside_workflow())

        assert added_count >= 1
        assert hit_count >= 1
        assert not [w for w in caught if "was never awaited" in str(w.message)]
    finally:
        close_fn = getattr(api, "close", None)
        if callable(close_fn):
            close_fn()
