"""Frontend-independent background historical backtest jobs."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid

from dataclasses import dataclass, field
from typing import Any, Callable

logger = logging.getLogger(__name__)


class JobBusy(RuntimeError):
    """A backtest worker is already active."""


class JobCancelled(RuntimeError):
    """Cancellation was requested before publication."""


@dataclass(frozen=True)
class JobSnapshot:
    job_id: str
    status: str
    stage: str
    progress: dict
    result_id: str | None
    filenames: tuple[str, ...]
    error: str | None
    elapsed_seconds: float


@dataclass
class _Job:
    job_id: str
    owner: str
    request: Any

    status: str = "QUEUED"
    stage: str = "queued"

    progress: dict = field(default_factory=dict)
    cancellation: threading.Event = field(
        default_factory=threading.Event
    )
    lock: Any = field(default_factory=threading.RLock)

    started: float = field(default_factory=time.monotonic)
    finished: float | None = None

    result_id: str | None = None
    filenames: tuple[str, ...] = ()
    error: str | None = None

    task: asyncio.Future | None = None


class BacktestJobs:
    """One active worker per controller.

    Public methods are called from the owning event loop.
    Worker state is protected by a thread lock.
    """

    def __init__(
        self,
        *,
        execute: Callable | None = None,
        publish: Callable | None = None,
        max_completed: int = 32,
    ):
        if type(max_completed) is not int or max_completed < 1:
            raise ValueError("Invalid completed-job limit")

        self._execute = execute
        self._publish = publish
        self._max_completed = max_completed

        self._jobs: dict[str, _Job] = {}
        self._active: _Job | None = None
        self._loop = None

    def _check_loop(self):
        loop = asyncio.get_running_loop()

        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise RuntimeError("Backtest controller loop mismatch")

        return loop

    def is_busy(self) -> bool:
        job = self._active
        return (
            job is not None
            and job.task is not None
            and not job.task.done()
        )

    def start(self, owner: str, request: Any) -> str:
        self._check_loop()

        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("Invalid job owner")

        if self.is_busy():
            raise JobBusy("A backtest is already running")

        job = _Job(
            job_id=uuid.uuid4().hex,
            owner=owner,
            request=request,
        )

        self._jobs[job.job_id] = job
        self._active = job

        job.task = self._loop.run_in_executor(
            None, self._worker, job
        )
        job.task.add_done_callback(
            lambda future: self._worker_done(job, future)
        )

        self._prune()
        return job.job_id

    def _owned(self, owner: str, job_id: str) -> _Job:
        job = self._jobs.get(job_id)

        if job is None or job.owner != owner:
            raise KeyError("Backtest job not found")

        return job

    def snapshot(self, owner: str, job_id: str) -> JobSnapshot:
        self._check_loop()
        job = self._owned(owner, job_id)

        with job.lock:
            end = (
                job.finished
                if job.finished is not None
                else time.monotonic()
            )

            return JobSnapshot(
                job_id=job.job_id,
                status=job.status,
                stage=job.stage,
                progress=dict(job.progress),
                result_id=job.result_id,
                filenames=job.filenames,
                error=job.error,
                elapsed_seconds=max(0.0, end - job.started),
            )

    def cancel(self, owner: str, job_id: str) -> bool:
        self._check_loop()
        job = self._owned(owner, job_id)

        with job.lock:
            if job.status not in (
                "QUEUED", "RUNNING", "CANCELLING"
            ):
                return False

            job.cancellation.set()
            job.status = "CANCELLING"
            return True

    async def wait(self, owner: str, job_id: str) -> JobSnapshot:
        self._check_loop()
        job = self._owned(owner, job_id)

        if job.task is not None:
            await asyncio.shield(job.task)

        return self.snapshot(owner, job_id)

    def _prune(self):
        completed = [
            job_id
            for job_id, job in self._jobs.items()
            if job.task is not None and job.task.done()
        ]

        excess = len(completed) - self._max_completed

        if excess > 0:
            for job_id in completed[:excess]:
                del self._jobs[job_id]

    @staticmethod
    def _check_cancel(job: _Job):
        if job.cancellation.is_set():
            raise JobCancelled("Backtest cancelled")

    @staticmethod
    def _progress(job: _Job, payload: dict):
        BacktestJobs._check_cancel(job)

        if not isinstance(payload, dict):
            return

        with job.lock:
            if job.cancellation.is_set():
                raise JobCancelled("Backtest cancelled")

            job.progress = {
                key: value
                for key, value in payload.items()
                if isinstance(key, str)
                and isinstance(
                    value, (str, int, float, bool, type(None))
                )
            }

            stage = payload.get("stage")

            if isinstance(stage, str):
                job.stage = stage[:120]

    def _worker(self, job: _Job):
        try:
            with job.lock:
                self._check_cancel(job)
                job.status = "RUNNING"
                job.stage = "starting"

            execute = self._execute

            if execute is None:
                from .execution import execute_backtest
                execute = execute_backtest

            result = execute(
                job.request,
                cancelled=job.cancellation.is_set,
                on_progress=lambda payload: self._progress(
                    job, payload
                ),
            )

            # Publication is a non-cancellable commit boundary.
            with job.lock:
                self._check_cancel(job)
                job.status = "PUBLISHING"
                job.stage = "publishing"

            publish = self._publish

            if publish is None:
                from .outputs import save_backtest_outputs
                publish = save_backtest_outputs

            saved = publish(
                result,
                include_charts=True,
                image_format="jpeg",
            )

            with job.lock:
                job.result_id = saved.result_id
                job.filenames = tuple(saved.filenames)
                job.status = "COMPLETE"
                job.stage = "complete"

        except Exception:
            with job.lock:
                if job.cancellation.is_set():
                    job.status = "CANCELLED"
                    job.stage = "cancelled"
                else:
                    job.status = "FAILED"
                    job.stage = "failed"
                    job.error = "Backtest execution failed"

                    logger.exception(
                        "Backtest job %s failed",
                        job.job_id,
                    )

        finally:
            with job.lock:
                job.finished = time.monotonic()

    def _worker_done(self, job: _Job, future):
        try:
            future.result()
        except BaseException:
            with job.lock:
                job.status = "FAILED"
                job.stage = "failed"
                job.error = "Backtest worker interrupted"
                job.finished = time.monotonic()

        self._prune()
