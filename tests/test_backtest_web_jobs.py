import threading
import time

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from plugins.backtest.jobs import BacktestJobs, JobBusy
from plugins.backtest.web_jobs import (
    WebBacktestJobs,
    WebJobsClosed,
)


def publish(result, **kwargs):
    return SimpleNamespace(
        result_id="synthetic-result",
        filenames=("report.txt", "buy.jpg"),
    )


def wait_status(bridge, owner, job_id, statuses):
    deadline = time.monotonic() + 5

    while time.monotonic() < deadline:
        snapshot = bridge.snapshot(owner, job_id)

        if snapshot.status in statuses:
            return snapshot

        time.sleep(0.01)

    pytest.fail("Job did not reach expected status")


@pytest.fixture
def controlled():
    entered = threading.Event()
    release = threading.Event()

    def execute(request, *, cancelled, on_progress):
        entered.set()
        on_progress({
            "stage": "historical",
            "completed": 10,
        })

        deadline = time.monotonic() + 5

        while not release.wait(0.01):
            if cancelled():
                raise RuntimeError("Cancelled")

            if time.monotonic() >= deadline:
                raise RuntimeError("Test deadline")

        return request

    bridge = WebBacktestJobs(
        controller_factory=lambda: BacktestJobs(
            execute=execute,
            publish=publish,
        )
    )

    try:
        yield bridge, entered, release
    finally:
        release.set()
        bridge.close()


def test_lazy_startup():
    bridge = WebBacktestJobs()

    assert bridge._thread is None
    assert bridge.is_busy() is False
    assert bridge._thread is None

    bridge.close()
    bridge.close()

    with pytest.raises(WebJobsClosed):
        bridge.start("owner", "request")


def test_background_progress_and_results(controlled):
    bridge, entered, release = controlled

    job = bridge.start("owner", "request")

    assert entered.wait(2)
    assert bridge.is_busy()

    snapshot = wait_status(
        bridge, "owner", job, {"RUNNING"}
    )

    assert snapshot.stage == "historical"
    assert snapshot.progress["completed"] == 10

    release.set()

    snapshot = wait_status(
        bridge, "owner", job, {"COMPLETE"}
    )

    assert snapshot.result_id == "synthetic-result"
    assert snapshot.filenames == (
        "report.txt", "buy.jpg"
    )


def test_owner_isolation(controlled):
    bridge, entered, release = controlled

    job = bridge.start("owner-a", "request")

    assert entered.wait(2)

    with pytest.raises(KeyError):
        bridge.snapshot("owner-b", job)

    with pytest.raises(KeyError):
        bridge.cancel("owner-b", job)

    release.set()


def test_busy_guard(controlled):
    bridge, entered, release = controlled

    bridge.start("owner-a", "request")
    assert entered.wait(2)

    with pytest.raises(JobBusy):
        bridge.start("owner-b", "request")

    release.set()


def test_concurrent_http_threads(controlled):
    bridge, entered, release = controlled

    def submit(index):
        try:
            return bridge.start(
                f"owner-{index}", "request"
            )
        except JobBusy:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(submit, range(8)))

    assert sum(result is not None for result in results) == 1
    assert entered.wait(2)

    release.set()


def test_cooperative_cancellation(controlled):
    bridge, entered, release = controlled

    job = bridge.start("owner", "request")
    assert entered.wait(2)

    assert bridge.cancel("owner", job)

    snapshot = wait_status(
        bridge, "owner", job, {"CANCELLED"}
    )

    assert snapshot.result_id is None
    assert not bridge.cancel("owner", job)


def test_close_cancels_and_joins(controlled):
    bridge, entered, release = controlled

    bridge.start("owner", "request")
    assert entered.wait(2)

    bridge.close()

    assert not bridge._thread.is_alive()

    with pytest.raises(WebJobsClosed):
        bridge.is_busy()


def test_sequential_reuse(controlled):
    bridge, entered, release = controlled

    first = bridge.start("owner", "first")
    assert entered.wait(2)

    release.set()

    wait_status(
        bridge, "owner", first, {"COMPLETE"}
    )

    deadline = time.monotonic() + 5

    while bridge.is_busy():
        assert time.monotonic() < deadline
        time.sleep(0.01)

    second = bridge.start("owner", "second")

    assert first != second

    wait_status(
        bridge, "owner", second, {"COMPLETE"}
    )

    assert bridge.snapshot(
        "owner", first
    ).status == "COMPLETE"


def test_startup_failure():
    def fail():
        raise RuntimeError("Synthetic startup failure")

    bridge = WebBacktestJobs(
        controller_factory=fail
    )

    try:
        with pytest.raises(RuntimeError):
            bridge.start("owner", "request")
    finally:
        bridge.close()


def test_shutdown_deadline_preserves_worker(monkeypatch):
    import threading
    import time

    from plugins.backtest import web_jobs
    from plugins.backtest.jobs import BacktestJobs

    entered = threading.Event()
    release = threading.Event()

    def execute(request, *, cancelled, on_progress):
        entered.set()

        if not release.wait(5):
            raise RuntimeError("Synthetic worker timeout")

        raise RuntimeError("Synthetic worker finished")

    bridge = web_jobs.WebBacktestJobs(
        controller_factory=lambda: BacktestJobs(
            execute=execute
        )
    )

    monkeypatch.setattr(
        web_jobs, "SHUTDOWN_TIMEOUT", 0.1
    )

    try:
        bridge.start("owner", "request")
        assert entered.wait(2)

        started = time.monotonic()

        with pytest.raises(
            RuntimeError,
            match="shutdown deadline",
        ):
            bridge.close()

        assert time.monotonic() - started < 2
        assert bridge._thread.is_alive()

    finally:
        release.set()

        if bridge._thread is not None:
            bridge._thread.join(timeout=5)
            assert not bridge._thread.is_alive()
