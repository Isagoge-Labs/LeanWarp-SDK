"""An asyncio face on the client: each call runs in a worker thread.

Every method of `LeanWarpCloud` is available as a coroutine with the same
arguments, retries, deadlines and result. Calls made together run together, up
to ``concurrency`` at a time, over one connection pool, on the client's own
threads: never the event loop's default executor, which the application's own
thread work shares. Cancelling a coroutine stops waiting for its call; the call
itself still ends by its own deadline and keeps its place in ``concurrency``
until then. ``close`` waits for such calls.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .client import LeanWarpCloud
from .errors import UsageError

# Context-manager and lifecycle methods are the async client's own.
_OWN = frozenset({"close"})


class AsyncLeanWarpCloud:
    """``await client.check(...)`` for every ``LeanWarpCloud`` method.

    Accepts `LeanWarpCloud`'s arguments, or wraps an existing client.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        client: LeanWarpCloud | None = None,
        concurrency: int = 16,
        **options: Any,
    ) -> None:
        if not 1 <= concurrency <= 100:
            raise UsageError("concurrency must be between 1 and 100")
        if client is not None and (api_key is not None or options):
            raise UsageError("pass either a client or its arguments, not both")
        self.client = client if client is not None else LeanWarpCloud(api_key, **options)
        self._concurrency = concurrency
        self._slots: asyncio.Semaphore | None = None
        # Calls whose threads have not finished, and whether close has begun.
        self._active = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._closing = False
        # One thread per slot, made as calls need them: an admitted call starts at once.
        self._threads: ThreadPoolExecutor | None = None
        # Close's one cleanup, shared by every close and finished even if they are cancelled.
        self._cleanup: asyncio.Future[None] | None = None

    def __getattr__(self, name: str) -> Callable[..., Awaitable[Any]]:
        method = getattr(LeanWarpCloud, name, None)
        if name.startswith("_") or name in _OWN or not callable(method):
            raise AttributeError(name)

        @functools.wraps(method)
        async def call(*args: Any, **kwargs: Any) -> Any:
            if self.closing():
                raise UsageError("the client is closed")
            if self._slots is None:
                self._slots = asyncio.Semaphore(self._concurrency)
            slots, loop = self._slots, asyncio.get_running_loop()
            # Counted from admission, so close also waits for calls queued for a slot.
            self._active += 1
            self._idle.clear()

            def leave() -> None:
                self._active -= 1
                if not self._active:
                    self._idle.set()

            try:
                await slots.acquire()
            except BaseException:
                leave()
                raise
            released = False

            def finished() -> None:
                # Exactly once, whether the call ran or never started.
                nonlocal released
                if not released:
                    released = True
                    slots.release()
                    leave()

            if self.closing():
                finished()
                raise UsageError("the client is closed")

            def work() -> Any:
                # The slot follows the thread, not the await: a cancelled caller's
                # call keeps its place until it ends by its own deadline.
                try:
                    if self._closing:
                        # Close began before this call started: it never starts.
                        raise UsageError("the client is closed")
                    return method(self.client, *args, **kwargs)
                finally:
                    loop.call_soon_threadsafe(finished)

            def settled(future: asyncio.Future[Any]) -> None:
                if future.cancelled():
                    # Cancelled before its thread took it: ``work`` never ran.
                    finished()
                else:
                    # Observed here, so a call whose caller stopped waiting is never
                    # reported as an unhandled failure; a waiting caller still gets it.
                    future.exception()

            try:
                future = self._submit(work)
            except BaseException:
                finished()
                raise
            future.add_done_callback(settled)
            # Cancelling this wait leaves the call running. Its callback observes
            # any later error even if the caller has gone away.
            await asyncio.wait((future,))
            return future.result()

        return call

    def _executor(self) -> ThreadPoolExecutor:
        if self._threads is None:
            self._threads = ThreadPoolExecutor(self._concurrency, thread_name_prefix="leanwarp")
        return self._threads

    def _submit(self, work: Callable[[], Any]) -> asyncio.Future[Any]:
        # ThreadPoolExecutor can queue a call and then raise when starting a thread.
        # Only an accepted submission may touch the transport.
        handed = threading.Event()
        accepted = False
        context = contextvars.copy_context()

        def run() -> Any:
            handed.wait()
            if accepted:
                return context.run(work)
            return None

        try:
            future = asyncio.get_running_loop().run_in_executor(self._executor(), run)
            accepted = True
            return future
        finally:
            handed.set()

    def closing(self) -> bool:
        """Whether close has begun: new calls, and calls still queued, are refused."""
        return self._closing

    async def close(self) -> None:
        """Refuse new calls, wait for running ones to end, then close the pool."""
        self._closing = True
        if self._cleanup is None:
            self._cleanup = asyncio.ensure_future(self._close())
            # Observed, so a failure no close is still awaiting is never reported as
            # unhandled; every close awaiting it still raises it.
            self._cleanup.add_done_callback(lambda done: done.cancelled() or done.exception())
        cleanup = self._cleanup
        await asyncio.wait((cleanup,))
        cleanup.result()

    async def _close(self) -> None:
        await self._idle.wait()
        try:
            try:
                cleanup = self._submit(self.client.close)
            except BaseException:
                # The transport was never touched. A later close can submit again.
                self._cleanup = None
                raise
            await cleanup
        finally:
            if self._threads is not None:
                self._threads.shutdown(wait=False)
                self._threads = None

    async def __aenter__(self) -> AsyncLeanWarpCloud:
        return self

    async def __aexit__(self, *_args: object) -> None:
        await self.close()
