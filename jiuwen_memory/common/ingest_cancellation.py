"""Task-local cooperative cancellation shared by ingest orchestration and model plugins."""

import time
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from itertools import groupby
from threading import Event
from time import monotonic

from jiuwen_memory.common.type_def import MemoryUnit, Scope


class IngestCancelled(Exception):
    """A running ingest observed its cancellation request."""

    # 仅由掌握提交边界的调用方确认。插件直接抛取消并不能证明未写入。
    before_memory_commit = False


ingest_cancel_signal: ContextVar[Event | None] = ContextVar("ingest_cancel_signal", default=None)
ingest_before_memory_commit: ContextVar[Callable[[], None] | None] = ContextVar(
    "ingest_before_memory_commit", default=None,
)
ingest_on_memory_created: ContextVar[Callable[[Scope, list[str]], None] | None] = ContextVar(
    "ingest_on_memory_created", default=None,
)


def report_ingest_created(units: Iterable[MemoryUnit]) -> None:
    """只递交已确认新建的记忆。保留输入顺序与完整归属，提交后不再检查取消。"""
    callback = ingest_on_memory_created.get()
    if callback is not None:
        for scope, group in groupby(units, key=lambda unit: unit.scope):
            callback(scope, [unit.id for unit in group])

ingest_deadline: ContextVar[float | None] = ContextVar("ingest_deadline", default=None)


def new_ingest_deadline(seconds: float) -> float:
    return monotonic() + seconds


@contextmanager
def ingest_time_budget(deadline: float | None):
    previous = ingest_deadline.get()
    if previous is not None:
        deadline = previous if deadline is None else min(previous, deadline)
    token = ingest_deadline.set(deadline)
    try:
        yield
    finally:
        ingest_deadline.reset(token)


def check_ingest_cancelled() -> None:
    signal = ingest_cancel_signal.get()
    if signal is not None and signal.is_set():
        raise IngestCancelled("ingest cancellation requested")
    deadline = ingest_deadline.get()
    if deadline is not None and monotonic() >= deadline:
        raise TimeoutError("media write exceeded its total time budget")


def wait_ingest_cancelled(seconds: float) -> None:
    """Wait between polling/retry attempts, waking immediately when cancelled."""
    signal = ingest_cancel_signal.get()
    if signal is None:
        time.sleep(seconds)
    elif signal.wait(seconds):
        check_ingest_cancelled()
