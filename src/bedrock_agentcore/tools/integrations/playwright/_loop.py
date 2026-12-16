"""The long-lived event loop thread that owns every Playwright object."""

import asyncio
import logging
import threading
from typing import Any, Coroutine, Optional, TypeVar

logger = logging.getLogger(__name__)

THREAD_NAME = "bedrock-agentcore-browser-loop"

T = TypeVar("T")

_CLOSED = "The browser tools have been closed"


def _run_forever(loop: asyncio.AbstractEventLoop) -> None:
    try:
        loop.run_forever()
        while tasks := asyncio.all_tasks(loop):  # cancelling can start more tasks
            for task in tasks:
                task.cancel()
            loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
        loop.run_until_complete(asyncio.sleep(0))  # run done-callbacks still queued, e.g. passing results to callers
    finally:
        loop.close()


class LoopThread:
    """A daemon thread running one event loop, started on first use."""

    def __init__(self) -> None:
        """Create the thread holder; nothing is started yet."""
        self._lock = threading.Lock()
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self._stopped = False

    def _ensure_started(self) -> asyncio.AbstractEventLoop:
        """Return the running loop; the caller holds ``_lock``."""
        if self._stopped:
            raise RuntimeError(_CLOSED)
        if self.loop is None:
            loop = asyncio.new_event_loop()
            thread = threading.Thread(target=_run_forever, args=(loop,), name=THREAD_NAME, daemon=True)
            thread.start()
            self.loop, self.thread = loop, thread
        return self.loop

    def in_loop_thread(self) -> bool:
        """Whether the caller is running on the loop thread."""
        return self.thread is not None and threading.current_thread() is self.thread

    async def run(self, coro: Coroutine[Any, Any, T]) -> T:
        """Run ``coro`` on the loop and await its result from any event loop."""
        with self._lock:  # scheduled before stop() queues loop.stop, so shutdown always sees the task
            try:
                loop = self._ensure_started()
            except BaseException:
                coro.close()
                raise
            in_loop = self.in_loop_thread()
            if not in_loop:
                future = asyncio.run_coroutine_threadsafe(self._guard(coro), loop)
        if in_loop:
            return await coro
        try:
            return await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            if self._stopped and future.cancelled():  # cancelled by shutdown before the task started
                coro.close()
                raise RuntimeError(_CLOSED) from None
            raise

    async def _guard(self, coro: Coroutine[Any, Any, T]) -> T:
        try:
            return await coro
        except asyncio.CancelledError:
            if self._stopped:  # cancelled by shutdown, not by the caller
                raise RuntimeError(_CLOSED) from None
            raise

    def stop(self, timeout: float) -> None:
        """Stop the loop and, unless called from the loop thread, join the thread."""
        with self._lock:
            self._stopped = True
            loop, thread = self.loop, self.thread
            if loop is None or thread is None:
                return
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                return  # loop already closed
        if threading.current_thread() is not thread:
            thread.join(timeout)
            if thread.is_alive():
                logger.warning("Browser event loop thread did not stop within %.0f s", timeout)
