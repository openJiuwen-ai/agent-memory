# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for run_coro_sync and calling sync LocalMemoryAPI inside an active event loop."""

from __future__ import annotations

import asyncio
import contextvars
import threading
import warnings

import pytest

from jiuwen_memory.api.memory_api import Context, DisclosureLevel
from jiuwen_memory.api.memory_api_impl.assembly import assemble, new_request_context
from jiuwen_memory.common.loop_runner import run_coro_sync
from jiuwen_memory.common.security.types import AuthContext, Surface
from jiuwen_memory.common.type_def import Scope


_TRACE_VAR: contextvars.ContextVar[str] = contextvars.ContextVar("trace_var", default="unset")


class _CustomBoomError(Exception):
    pass


class TestRunCoroSync:
    def test_outside_running_loop_executes_directly_on_caller_thread(self) -> None:
        caller_tid = threading.get_ident()

        async def _work() -> tuple[int, str]:
            await asyncio.sleep(0)
            return threading.get_ident(), "ok"

        tid, val = run_coro_sync(_work())
        assert val == "ok"
        assert tid == caller_tid

    def test_inside_running_loop_succeeds_and_preserves_contextvars(self) -> None:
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

    def test_exception_propagation_outside_and_inside_loop(self) -> None:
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

    def test_concurrent_calls_inside_active_loops(self) -> None:
        results: list[int] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def _thread_main(idx: int) -> None:
            async def _coro() -> int:
                await asyncio.sleep(0.005)
                return idx * 10

            async def _outer() -> int:
                return run_coro_sync(_coro())

            try:
                val = asyncio.run(_outer())
                with lock:
                    results.append(val)
            except BaseException as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=_thread_main, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        assert sorted(results) == [0, 10, 20, 30, 40, 50]

    def test_timeout_cancels_hanging_coro_inside_active_loop(self) -> None:
        async def _hang() -> None:
            await asyncio.sleep(10.0)

        async def _outer() -> None:
            with pytest.raises(TimeoutError, match="timed out"):
                run_coro_sync(_hang(), timeout=0.05)

        asyncio.run(_outer())


class TestLocalMemoryAPIInsideActiveEventLoop:
    def test_sync_add_and_search_succeed_inside_asyncio_run(self) -> None:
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
