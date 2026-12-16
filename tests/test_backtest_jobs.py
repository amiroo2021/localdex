import asyncio
import threading

from types import SimpleNamespace

import pytest

from plugins.backtest.jobs import BacktestJobs, JobBusy


def saved():
    return SimpleNamespace(
        result_id="a" * 32,
        filenames=("report.txt", "buy.jpg"),
    )


async def wait_event(event):
    assert await asyncio.to_thread(event.wait, 3)


async def finish(jobs, owner, job_id):
    return await asyncio.wait_for(
        jobs.wait(owner, job_id), 5
    )


def test_success():
    async def scenario():
        calls = []

        def execute(request, *, cancelled, on_progress):
            assert not cancelled()
            on_progress({
                "stage": "replay",
                "processed": 100,
            })
            return request

        def publish(result, **kwargs):
            calls.append((result, kwargs))
            return saved()

        jobs = BacktestJobs(
            execute=execute,
            publish=publish,
        )

        job_id = jobs.start("owner", "request")
        result = await finish(jobs, "owner", job_id)

        assert result.status == "COMPLETE"
        assert result.result_id == "a" * 32
        assert result.filenames == (
            "report.txt", "buy.jpg"
        )
        assert calls == [
            (
                "request",
                {
                    "include_charts": True,
                    "image_format": "jpeg",
                },
            )
        ]
        assert not jobs.is_busy()
        assert not jobs.cancel("owner", job_id)

    asyncio.run(scenario())


def test_busy_progress_and_ownership():
    async def scenario():
        entered = threading.Event()
        release = threading.Event()

        def execute(request, *, cancelled, on_progress):
            on_progress({
                "stage": "historical",
                "processed": 12,
            })
            entered.set()
            assert release.wait(5)
            return request

        jobs = BacktestJobs(
            execute=execute,
            publish=lambda *a, **k: saved(),
        )

        job_id = jobs.start("alice", "request")

        try:
            await wait_event(entered)

            assert jobs.is_busy()

            snapshot = jobs.snapshot("alice", job_id)
            assert snapshot.status == "RUNNING"
            assert snapshot.stage == "historical"
            assert snapshot.progress["processed"] == 12

            snapshot.progress["processed"] = 999

            assert jobs.snapshot(
                "alice", job_id
            ).progress["processed"] == 12

            with pytest.raises(JobBusy):
                jobs.start("bob", "duplicate")

            with pytest.raises(KeyError):
                jobs.snapshot("bob", job_id)

            with pytest.raises(KeyError):
                jobs.cancel("bob", job_id)

            with pytest.raises(KeyError):
                await jobs.wait("bob", job_id)

        finally:
            release.set()

        result = await finish(jobs, "alice", job_id)
        assert result.status == "COMPLETE"

    asyncio.run(scenario())


def test_cooperative_cancellation():
    async def scenario():
        entered = threading.Event()
        release = threading.Event()
        publications = []

        def execute(request, *, cancelled, on_progress):
            entered.set()
            assert release.wait(5)
            assert cancelled()
            return request

        jobs = BacktestJobs(
            execute=execute,
            publish=lambda *a, **k: publications.append(a),
        )

        job_id = jobs.start("owner", "request")

        try:
            await wait_event(entered)

            assert jobs.cancel("owner", job_id)
            assert jobs.cancel("owner", job_id)

            assert jobs.is_busy()
            assert jobs.snapshot(
                "owner", job_id
            ).status == "CANCELLING"

            with pytest.raises(JobBusy):
                jobs.start("owner", "duplicate")

        finally:
            release.set()

        result = await finish(jobs, "owner", job_id)

        assert result.status == "CANCELLED"
        assert result.result_id is None
        assert not publications
        assert not jobs.is_busy()

    asyncio.run(scenario())


def test_cancelled_waiter_does_not_cancel_worker():
    async def scenario():
        entered = threading.Event()
        release = threading.Event()

        def execute(request, *, cancelled, on_progress):
            entered.set()
            assert release.wait(5)
            assert not cancelled()
            return request

        jobs = BacktestJobs(
            execute=execute,
            publish=lambda *a, **k: saved(),
        )

        job_id = jobs.start("owner", "request")

        try:
            await wait_event(entered)

            waiter = asyncio.create_task(
                jobs.wait("owner", job_id)
            )

            await asyncio.sleep(0)
            waiter.cancel()

            with pytest.raises(asyncio.CancelledError):
                await waiter

            assert jobs.is_busy()

            with pytest.raises(JobBusy):
                jobs.start("owner", "duplicate")

        finally:
            release.set()

        result = await finish(jobs, "owner", job_id)

        assert result.status == "COMPLETE"
        assert not jobs.is_busy()

    asyncio.run(scenario())


def test_publication_boundary():
    async def scenario():
        entered = threading.Event()
        release = threading.Event()

        def publish(result, **kwargs):
            entered.set()
            assert release.wait(5)
            return saved()

        jobs = BacktestJobs(
            execute=lambda request, **k: request,
            publish=publish,
        )

        job_id = jobs.start("owner", "request")

        try:
            await wait_event(entered)

            assert jobs.snapshot(
                "owner", job_id
            ).status == "PUBLISHING"

            assert not jobs.cancel("owner", job_id)
            assert jobs.is_busy()

            with pytest.raises(JobBusy):
                jobs.start("owner", "duplicate")

        finally:
            release.set()

        result = await finish(jobs, "owner", job_id)

        assert result.status == "COMPLETE"
        assert not jobs.is_busy()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "failure_stage",
    ["execution", "publication"],
)
def test_failure_and_reuse(failure_stage):
    async def scenario():
        calls = []

        def execute(request, **kwargs):
            if (
                request == "bad"
                and failure_stage == "execution"
            ):
                raise ValueError("private diagnostic")

            return request

        def publish(result, **kwargs):
            calls.append(result)

            if (
                result == "bad"
                and failure_stage == "publication"
            ):
                raise ValueError("private diagnostic")

            return saved()

        jobs = BacktestJobs(
            execute=execute,
            publish=publish,
        )

        first = jobs.start("owner", "bad")
        failed = await finish(jobs, "owner", first)

        assert failed.status == "FAILED"
        assert failed.result_id is None
        assert failed.error == "Backtest execution failed"
        assert not jobs.is_busy()

        second = jobs.start("owner", "good")
        completed = await finish(jobs, "owner", second)

        assert completed.status == "COMPLETE"
        assert calls[-1] == "good"

    asyncio.run(scenario())


def test_retention():
    async def scenario():
        jobs = BacktestJobs(
            execute=lambda request, **k: request,
            publish=lambda *a, **k: saved(),
            max_completed=2,
        )

        ids = []

        for i in range(5):
            job_id = jobs.start("owner", i)
            ids.append(job_id)

            result = await finish(
                jobs, "owner", job_id
            )
            assert result.status == "COMPLETE"

        await asyncio.sleep(0)

        for job_id in ids[:-2]:
            with pytest.raises(KeyError):
                jobs.snapshot("owner", job_id)

        for job_id in ids[-2:]:
            assert jobs.snapshot(
                "owner", job_id
            ).status == "COMPLETE"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "owner",
    ["", " ", None, 123],
)
def test_invalid_owner(owner):
    async def scenario():
        jobs = BacktestJobs()

        with pytest.raises(ValueError):
            jobs.start(owner, "request")

        assert not jobs.is_busy()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "limit",
    [0, -1, True, 1.5, None],
)
def test_invalid_retention_limit(limit):
    with pytest.raises(ValueError):
        BacktestJobs(max_completed=limit)


def test_progress_filtering():
    async def scenario():
        entered = threading.Event()
        release = threading.Event()

        def execute(request, *, cancelled, on_progress):
            on_progress({
                "stage": "replay",
                "processed": 20,
                "internal": object(),
                123: "invalid key",
            })

            entered.set()
            assert release.wait(5)
            return request

        jobs = BacktestJobs(
            execute=execute,
            publish=lambda *a, **k: saved(),
        )

        job_id = jobs.start("owner", "request")

        try:
            await wait_event(entered)

            assert jobs.snapshot(
                "owner", job_id
            ).progress == {
                "stage": "replay",
                "processed": 20,
            }

        finally:
            release.set()

        await finish(jobs, "owner", job_id)

    asyncio.run(scenario())
