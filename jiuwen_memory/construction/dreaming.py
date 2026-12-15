# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Replaceable operations for authorized ordinary-memory Dreaming."""

from abc import ABC, abstractmethod
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import ContextVar, copy_context
from threading import Event
from typing import TypeVar

from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.type_def import CandidateGroup, MemoryUnit, Scope
from jiuwen_memory.storage.security import StorageAccessContext

from .evolver import EvolveResult


class MemoryConsolidationProducer(Factory):
    TOP_NAME = "memory_consolidation"


class LongTermSummaryProducer(Factory):
    TOP_NAME = "long_term_summary"


class MemoryConsolidationOperator(ABC):
    # Existing operators can keep the original consolidate_units signature.
    supports_deferred_progress = False

    @abstractmethod
    def consolidate_units(
        self, scope: Scope, buckets: list[Scope], document: str | None,
        matches: Callable[[MemoryUnit], bool], authorize_read: Callable[[MemoryUnit], bool],
        authorize_write: Callable[[MemoryUnit, bool], None], check_cancelled: Callable[[], None],
        access: StorageAccessContext, groups: list[CandidateGroup] | None, *,
        collective: tuple[str, str] | None = None, result: EvolveResult,
        replay_personal: bool = False,
    ) -> EvolveResult:
        """Report committed changes. Opt-in operators accept a run ExitStack for progress."""


class LongTermSummaryOperator(ABC):
    @abstractmethod
    def summarize_documents(
        self, scope: Scope, buckets: list[Scope], document: str | None,
        matches: Callable[[MemoryUnit], bool], authorize_read: Callable[[MemoryUnit], bool],
        check_cancelled: Callable[[], None], access: StorageAccessContext, *,
        authorize_publish: Callable[[], None], on_publish: Callable[[str], None],
    ) -> list[str]:
        """Report each committed publication before checking cancellation again."""

    @abstractmethod
    def read(
        self, scope: Scope, source: str, authorize_read: Callable[[MemoryUnit], bool],
        access: StorageAccessContext,
    ) -> dict[str, str]:
        """Read a summary whose evidence is still current and authorized."""


_T = TypeVar("_T")
_R = TypeVar("_R")
_pool: ContextVar[ThreadPoolExecutor | None] = ContextVar("dreaming_pool", default=None)


def parallel(fn: Callable[[_T], _R], items: list[_T]) -> list[_R]:
    """Share a single pool. Nested callers run queued work rather than waiting for it."""
    if len(items) < 2:
        return [fn(item) for item in items]

    stopped = Event()

    def run(item):
        if stopped.is_set():
            return None
        try:
            return fn(item)
        except Exception:
            stopped.set()
            raise

    with ExitStack() as stack:
        pool = _pool.get()
        nested = pool is not None
        if pool is None:
            pool = stack.enter_context(ThreadPoolExecutor(3, thread_name_prefix="dreaming"))
            stack.callback(_pool.reset, _pool.set(pool))
        # Reserve one child for the parent so it cannot wait idle while all other
        # workers run its children and the next parent is still queued.
        queued = items[1:] if nested else items
        futures = [pool.submit(copy_context().run, run, item) for item in queued]
        results = []
        if nested:
            results.append(copy_context().run(run, items[0]))
        for item, future in zip(queued, futures, strict=True):
            if nested and future.cancel():
                results.append(copy_context().run(run, item))
            else:
                results.append(future.result())
        return results
