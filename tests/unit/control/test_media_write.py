"""Direct media writes retain outcomes without submitting an ingest job."""

import asyncio

import pytest

from jiuwen_memory.common.ingest_cancellation import ingest_cancel_signal
from jiuwen_memory.control.ingest_job import begin_ingest_write, record_ingest_ids
from jiuwen_memory.control.media_write import media_write
from jiuwen_memory_entry.core.error_response import error_response

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("started", [False, True])
def test_timeout_preserves_commit_uncertainty(started):
    async def write():
        if started:
            begin_ingest_write()
            record_ingest_ids(None, ["clm-1"])
        raise TimeoutError("model timed out")

    with pytest.raises(TimeoutError) as caught:
        asyncio.run(media_write(write()))
    error = caught.value
    assert error.partial_write is started
    assert error.unit_ids == (("clm-1",) if started else ())
    status, body, _ = error_response(error, error)
    assert status == 504
    assert body["retry_requires_reconciliation"] is started
    assert ingest_cancel_signal.get() is None


def test_cancel_drains_write_and_propagates_committed_ids():
    async def scenario():
        entered = asyncio.Event()
        finished = asyncio.Event()

        async def write():
            begin_ingest_write()
            entered.set()
            signal = ingest_cancel_signal.get()
            while not signal.is_set():
                await asyncio.sleep(0)
            record_ingest_ids(None, ["clm-1"])
            finished.set()
            return []

        task = asyncio.create_task(media_write(write()))
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as caught:
            await asyncio.wait_for(task, 1)
        assert finished.is_set()
        assert caught.value.unit_ids == ("clm-1",)
        assert caught.value.retry_requires_reconciliation
        assert ingest_cancel_signal.get() is None

    asyncio.run(scenario())


def test_extract_failure_marks_native_write_as_requiring_reconciliation():
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    from types import SimpleNamespace

    from jiuwen_memory.control.engine_impl.grouped_write import GroupedWriteMixin

    def fail_extract(*_args):
        begin_ingest_write()
        raise TimeoutError("commit result is unknown")

    engine = GroupedWriteMixin()
    entry = SimpleNamespace(evolver=SimpleNamespace(evolve=fail_extract))
    with pytest.raises(TimeoutError) as caught:
        asyncio.run(media_write(engine._evolve_units([entry], [], grouped=False, guard=None)))
    assert caught.value.partial_write
    assert caught.value.retry_requires_reconciliation
