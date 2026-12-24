# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Request-local media write lifetime; no queue, job ID or public API callback."""

import asyncio
from collections.abc import Callable, Coroutine
from threading import Event
from typing import Any, TypeVar

from jiuwen_memory.common.ingest_cancellation import ingest_cancel_signal
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.control.ingest_job import IngestCancellation, ingest_cancellation

T = TypeVar("T")
logger = get_logger(__name__)


def finish_video_archive(
    record: Callable[[], None], complete: Callable[[], None], recover: Callable[[], None]
) -> None:
    """Keep the write receipt independent of archive completion and recovery."""
    try:
        record()
        complete()
    except Exception as exc:
        logger.warning("Video archive completion deferred error_type=%s", type(exc).__name__)
        try:
            recover()
        except Exception as recovery_error:
            logger.warning(
                "Video archive recovery deferred error_type=%s", type(recovery_error).__name__
            )


async def media_write(write: Coroutine[Any, Any, T]) -> T:
    """Await one write, drain cancelled workers and propagate commit uncertainty."""
    state = ingest_cancellation.get()
    if state is not None:
        return await write  # SDK migration caller already owns the signal.
    state = IngestCancellation(Event())
    state_token = ingest_cancellation.set(state)
    signal_token = ingest_cancel_signal.set(state.requested)
    task = asyncio.create_task(write)
    try:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            state.requested.set()
            while not task.done():
                try:
                    await asyncio.wait([task])
                except asyncio.CancelledError:
                    continue
            if not task.cancelled():
                task.exception()
            raise
    except BaseException as error:
        error.unit_ids = state.unit_ids
        error.partial_write = state.write_started
        error.retry_requires_reconciliation = state.write_started
        raise
    finally:
        ingest_cancel_signal.reset(signal_token)
        ingest_cancellation.reset(state_token)
