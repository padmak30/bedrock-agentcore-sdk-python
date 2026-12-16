import asyncio
import threading

import pytest

from bedrock_agentcore.tools.integrations.playwright import _loop
from bedrock_agentcore.tools.integrations.playwright._loop import LoopThread


async def test_stop_between_check_and_scheduling_cannot_strand_a_call(monkeypatch):
    thread = LoopThread()
    await thread.run(asyncio.sleep(0))
    schedule = asyncio.run_coroutine_threadsafe
    stopper = threading.Thread(target=thread.stop, args=(5,))

    def stop_first(coro, loop):
        stopper.start()
        stopper.join(0.3)  # with the fix, stop() waits for this call to be scheduled
        return schedule(coro, loop)

    monkeypatch.setattr(_loop.asyncio, "run_coroutine_threadsafe", stop_first)
    with pytest.raises(RuntimeError, match="The browser tools have been closed"):
        await asyncio.wait_for(thread.run(asyncio.sleep(1)), 3)
    stopper.join(5)
    assert not thread.thread.is_alive()


async def test_result_of_a_call_finishing_as_the_loop_stops_is_delivered():
    for _ in range(300):  # the old shutdown lost a result within ~40 rounds
        thread = LoopThread()
        await thread.run(asyncio.sleep(0))
        calls = [asyncio.ensure_future(thread.run(asyncio.sleep(0))) for _ in range(20)]
        await asyncio.sleep(0)
        stopper = threading.Thread(target=thread.stop, args=(5,))
        stopper.start()
        done, pending = await asyncio.wait(calls, timeout=3)
        assert not pending, "a call never finished"
        for call in done:
            assert call.exception() is None or "closed" in str(call.exception())
        stopper.join(5)
