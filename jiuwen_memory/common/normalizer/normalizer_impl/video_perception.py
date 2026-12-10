"""Bounded video perception independent of ordered event consumption."""

from collections import OrderedDict, deque
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from threading import Condition, RLock
from typing import Any

from jiuwen_memory.common.ingest_cancellation import (
    IngestCancelled,
    check_ingest_cancelled,
    ingest_cancel_signal,
)


class VideoPerceptionPool:
    """Bound lookahead and active calls, prioritizing requested split pairs."""

    def __init__(self, workers: int, perceive: Callable[..., Any]) -> None:
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="video-vlm")
        self._workers = workers
        self._perceive = perceive
        self._context = copy_context()
        self._cancel = ingest_cancel_signal.get()
        self._lock = RLock()
        self._ready = Condition(self._lock)
        self._stopped = False
        self._failure: BaseException | None = None
        self._active = 0
        self._remaining: Iterator[dict] = iter(())
        self._exhausted = True
        self._base: deque[tuple[dict, Future]] = deque()
        self._splits: deque[tuple[tuple, Future]] = deque()
        self._cache: OrderedDict[tuple[float, float], Future] = OrderedDict()

    def _check(self) -> None:
        check_ingest_cancelled()
        if self._failure is not None:
            raise self._failure
        if self._stopped:
            raise IngestCancelled("video perception stopped")

    def _cached(self, args: tuple) -> tuple[Future, bool]:
        key = (args[0], args[1])
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key], True
        future = Future()
        self._cache[key] = future
        # Reuse only exact intervals; a parent caption cannot describe a child reliably.
        for old_key in list(self._cache):
            if len(self._cache) <= self._workers * 4:
                break
            if self._cache[old_key].done():
                del self._cache[old_key]
        return future, False

    def _launch(self, args: tuple, result: Future) -> None:
        self._active += 1
        context = self._context.copy()

        def run():
            with self._lock:
                self._check()
            value = self._perceive(*args)
            check_ingest_cancelled()
            return value

        def finished(task):
            with self._lock:
                self._active -= 1
                try:
                    result.set_result(task.result())
                except BaseException as exc:
                    result.set_exception(exc)
                    self._failure = exc
                self._pump()
                self._ready.notify_all()

        task = self._executor.submit(context.run, run)
        task.add_done_callback(finished)

    def _pump(self) -> None:
        # Consumers and completion callbacks call this under the scheduling lock.
        while (
            not self._stopped
            and self._failure is None
            and not (self._cancel is not None and self._cancel.is_set())
            and self._active < self._workers
        ):
            if self._splits:
                args, result = self._splits.popleft()
            else:
                if len(self._base) >= 2 * self._workers:
                    break
                segment = next(self._remaining, None)
                if segment is None:
                    self._exhausted = True
                    break
                args = (
                    round(float(segment["start_s"]), 3),
                    round(float(segment["end_s"]), 3),
                    str(segment["segment_id"]),
                )
                result, reused = self._cached(args)
                self._base.append((segment, result))
                if reused:
                    continue
            self._launch(args, result)

    def result(self, future: Future) -> Any:
        while True:
            with self._lock:
                self._check()
            try:
                return future.result(timeout=0.1)
            except TimeoutError:
                if future.done():
                    return future.result()

    def submit_splits(self, intervals: list[tuple[float, float, str]]) -> list[Future]:
        """Enqueue a split pair together, ahead of further base prefetch."""
        if len(intervals) > 2:
            raise ValueError("at most two split intervals may be submitted together")
        with self._lock:
            self._check()
            results = []
            for args in intervals:
                result, reused = self._cached(args)
                results.append(result)
                if not reused:
                    self._splits.append((args, result))
            self._pump()
            return results

    def perceive(self, start: float, end: float, tag: str) -> Any:
        return self.result(self.submit_splits([(start, end, tag)])[0])

    def ordered(self, segments: list[dict[str, Any]]) -> Iterator[tuple[dict, Any]]:
        with self._lock:
            self._check()
            self._remaining = iter(segments)
            self._exhausted = False
            self._pump()
        while True:
            with self._lock:
                self._check()
                if not self._base:
                    self._pump()
                    if not self._base and self._exhausted:
                        break
                    if not self._base:
                        self._ready.wait(timeout=0.1)
                        continue
                segment, future = self._base[0]
            value = self.result(future)
            with self._lock:
                self._base.popleft()
                self._pump()
            yield segment, value

    def close(self) -> None:
        with self._lock:
            self._stopped = True
            self._remaining = iter(())
            self._exhausted = True
            for _, future in self._splits:
                future.cancel()
            self._splits.clear()
            self._ready.notify_all()
        # Completion callbacks acquire the lock, so join outside it.
        self._executor.shutdown(wait=True, cancel_futures=True)
        self._cache.clear()
