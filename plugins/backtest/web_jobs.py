"""Synchronous WebTrade access to the shared backtest controller."""

from __future__ import annotations

import asyncio
import threading
import time

from concurrent.futures import TimeoutError as FutureTimeoutError

from .jobs import BacktestJobs


SHUTDOWN_TIMEOUT = 120.0


class WebJobsClosed(RuntimeError):
    """The WebTrade backtest bridge has been closed."""


class WebBacktestJobs:
    """One lazy event loop and one shared controller per web server."""

    def __init__(self, *, controller_factory=BacktestJobs):
        self._factory = controller_factory
        self._lock = threading.RLock()
        self._ready = threading.Event()
        self._thread = None
        self._loop = None
        self._controller = None
        self._active = None
        self._closed = False
        self._startup_error = None

    def _serve(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        try:
            self._loop = loop
            self._controller = self._factory()
            self._ready.set()
            loop.run_forever()
        except BaseException as exc:
            self._startup_error = exc
        finally:
            self._ready.set()
            try:
                loop.run_until_complete(
                    loop.shutdown_asyncgens()
                )
                loop.run_until_complete(
                    loop.shutdown_default_executor()
                )
            finally:
                loop.close()

    def _ensure_started(self):
        if self._closed:
            raise WebJobsClosed("Backtest service closed")

        if self._thread is None:
            self._thread = threading.Thread(
                target=self._serve,
                name="webtrade-backtest",
                daemon=True,
            )
            self._thread.start()

        if not self._ready.wait(timeout=5):
            raise RuntimeError("Backtest service startup timed out")

        if (
            self._startup_error is not None
            or self._loop is None
            or self._controller is None
            or not self._thread.is_alive()
        ):
            raise RuntimeError("Backtest service unavailable")

    async def _invoke(self, operation, args):
        controller = self._controller

        if operation == "start":
            owner, request = args
            job_id = controller.start(owner, request)
            self._active = (owner, job_id)
            return job_id

        if operation == "snapshot":
            return controller.snapshot(*args)

        if operation == "cancel":
            return controller.cancel(*args)

        if operation == "busy":
            return controller.is_busy()

        raise ValueError("Unsupported backtest operation")

    def _call(self, operation, *args):
        with self._lock:
            self._ensure_started()

            coroutine = self._invoke(operation, args)

            try:
                future = asyncio.run_coroutine_threadsafe(
                    coroutine, self._loop
                )
            except BaseException:
                coroutine.close()
                raise

        # Only short controller operations run on the loop.
        # Historical execution runs in the shared executor.
        return future.result()

    def start(self, owner, request):
        return self._call("start", owner, request)

    def snapshot(self, owner, job_id):
        return self._call("snapshot", owner, job_id)

    def cancel(self, owner, job_id):
        return self._call("cancel", owner, job_id)

    def is_busy(self):
        with self._lock:
            if self._closed:
                raise WebJobsClosed("Backtest service closed")

            if self._thread is None:
                return False

        return self._call("busy")

    async def _shutdown(self):
        if self._active is not None:
            owner, job_id = self._active

            try:
                self._controller.cancel(owner, job_id)
                await self._controller.wait(owner, job_id)
            except KeyError:
                pass

    def close(self):
        with self._lock:
            if self._closed:
                return

            self._closed = True

            if self._thread is None:
                return

            thread = self._thread

            if not self._ready.wait(timeout=5):
                raise RuntimeError(
                    "Backtest service shutdown unavailable"
                )

            loop = self._loop

            # A failed startup is already shutting down.
            # Never submit work to that terminating loop.
            if self._startup_error is not None:
                thread.join(timeout=5)

                if thread.is_alive():
                    raise RuntimeError(
                        "Failed backtest worker did not stop"
                    )

                return

            if (
                loop is None
                or loop.is_closed()
                or not thread.is_alive()
            ):
                return

            future = asyncio.run_coroutine_threadsafe(
                self._shutdown(), loop
            )

        deadline = time.monotonic() + SHUTDOWN_TIMEOUT

        try:
            future.result(timeout=SHUTDOWN_TIMEOUT)

        except FutureTimeoutError:
            # Leave cooperative cancellation running.
            # Stop the loop only when shutdown completes.
            def stop_when_finished(completed):
                if not loop.is_closed():
                    try:
                        loop.call_soon_threadsafe(loop.stop)
                    except RuntimeError:
                        pass

            future.add_done_callback(stop_when_finished)

            raise RuntimeError(
                "Backtest worker exceeded shutdown deadline"
            ) from None

        except BaseException:
            if not loop.is_closed():
                loop.call_soon_threadsafe(loop.stop)

            thread.join(
                timeout=max(
                    0.0, deadline - time.monotonic()
                )
            )

            raise

        else:
            if not loop.is_closed():
                loop.call_soon_threadsafe(loop.stop)

            thread.join(
                timeout=max(
                    0.0, deadline - time.monotonic()
                )
            )

            if thread.is_alive():
                raise RuntimeError(
                    "Backtest worker did not stop before deadline"
                )
