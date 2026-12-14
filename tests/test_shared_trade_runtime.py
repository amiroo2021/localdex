"""Offline shared-runtime ownership and concurrency tests."""

import threading
import time

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from plugins.trade import runtime as R
from plugins.trade import tradedesk as F
from plugins.trade import spotdesk as S


@pytest.fixture
def runtime(monkeypatch):
    owner = R.TradingRuntime()
    monkeypatch.setattr(R, "_RUNTIME", owner)
    return owner


def test_runtime_singleton(runtime):
    assert R.get_runtime() is runtime
    assert R.get_runtime() is R.get_runtime()


def test_initial_state(runtime):
    assert runtime.active_operations == 0
    assert not runtime.busy


def test_operation_lifecycle(runtime):
    with runtime.operation():
        assert runtime.active_operations == 1
        assert runtime.busy

    assert runtime.active_operations == 0
    assert not runtime.busy


def test_nested_operation(runtime):
    with runtime.operation():
        with runtime.operation():
            assert runtime.active_operations == 2

        assert runtime.active_operations == 1

    assert not runtime.busy


def test_exception_releases_ownership(runtime):
    with pytest.raises(ValueError):
        with runtime.operation():
            raise ValueError("synthetic failure")

    assert not runtime.busy

    with runtime.operation():
        assert runtime.busy


def test_decorator_preserves_result(runtime):
    @R.coordinated
    def example(value):
        assert runtime.busy
        return value

    value = object()

    assert example(value) is value
    assert example.__name__ == "example"
    assert not runtime.busy


def test_decorator_preserves_exception(runtime):
    @R.coordinated
    def example():
        raise RuntimeError("synthetic failure")

    with pytest.raises(RuntimeError):
        example()

    assert not runtime.busy


@pytest.mark.parametrize(
    "module, getter, runtime_getter",
    [
        (F, "get_tradedesk", R.get_futures_desk),
        (S, "get_spotdesk", R.get_spot_desk),
    ],
)
def test_existing_singleton_reused(
    runtime, monkeypatch,
    module, getter, runtime_getter,
):
    monkeypatch.setattr(module, "_default_desk", None)

    original = getattr(module, getter)()

    assert runtime_getter() is original
    assert runtime_getter() is original


@pytest.mark.parametrize(
    "module, getter, class_name",
    [
        (F, "get_tradedesk", "TradeDesk"),
        (S, "get_spotdesk", "SpotDesk"),
    ],
)
def test_concurrent_singleton_creation(
    runtime, monkeypatch,
    module, getter, class_name,
):
    monkeypatch.setattr(module, "_default_desk", None)

    original = getattr(module, class_name)
    calls = []

    def create():
        calls.append(1)
        time.sleep(0.02)
        return original()

    monkeypatch.setattr(module, class_name, create)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda _: getattr(module, getter)(),
                range(16),
            )
        )

    assert len(calls) == 1
    assert all(item is results[0] for item in results)
    assert not runtime.busy


@pytest.mark.parametrize(
    "module, desk_class, filename",
    [
        (F, F.TradeDesk, "x_example_agent.py"),
        (S, S.SpotDesk, "x_example_spot_agent.py"),
    ],
)
def test_concurrent_discovery(
    runtime, monkeypatch, tmp_path,
    module, desk_class, filename,
):
    candidate = tmp_path / filename
    candidate.touch()

    calls = []

    agent = SimpleNamespace(
        name="example",
        list_accounts=lambda: [],
        capabilities=lambda: [],
        execute=lambda request: None,
    )

    def load(path):
        calls.append(path)
        time.sleep(0.02)
        return agent

    monkeypatch.setattr(
        module, "_iter_agent_files",
        lambda directory: [candidate],
    )

    monkeypatch.setattr(
        module, "_load_agent_module", load
    )

    desk = desk_class()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda _: desk.list_exchanges(),
                range(16),
            )
        )

    assert results == [["example"]] * 16
    assert len(calls) == 1
    assert not runtime.busy


def test_waiting_operations_counted(runtime):
    entered = threading.Event()
    release = threading.Event()

    def first():
        with runtime.operation():
            entered.set()
            assert release.wait(timeout=5)

    def second():
        with runtime.operation():
            return "complete"

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_job = pool.submit(first)

        try:
            assert entered.wait(timeout=3)

            second_job = pool.submit(second)

            deadline = time.monotonic() + 3

            while runtime.active_operations != 2:
                assert time.monotonic() < deadline
                time.sleep(0.001)

            assert runtime.busy
            assert not second_job.done()
        finally:
            release.set()

        first_job.result(timeout=3)
        assert second_job.result(timeout=3) == "complete"

    assert not runtime.busy


def test_futures_and_spot_share_execution_lock(runtime):
    entered = threading.Event()
    release = threading.Event()
    spot_entered = threading.Event()

    futures = F.TradeDesk()
    spot = S.SpotDesk()

    def futures_execute(request):
        entered.set()
        assert release.wait(timeout=5)
        return F.make_failure(
            "balance", "example", "test",
            "SYNTHETIC", "Offline test",
        )

    def spot_execute(request):
        spot_entered.set()
        return S.make_failure(
            "balance", "example", "test",
            "SYNTHETIC", "Offline test",
        )

    futures._loaded = True
    spot._loaded = True

    futures._agents = {
        "example": SimpleNamespace(
            execute=futures_execute
        )
    }

    spot._agents = {
        "example": SimpleNamespace(
            execute=spot_execute
        )
    }

    request = {
        "operation": "balance",
        "exchange": "example",
        "account": "test",
    }

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(futures.execute, request)

        try:
            assert entered.wait(timeout=3)

            second = pool.submit(spot.execute, request)

            deadline = time.monotonic() + 3

            while runtime.active_operations < 2:
                assert time.monotonic() < deadline
                time.sleep(0.001)

            assert not spot_entered.is_set()
            assert not second.done()
        finally:
            release.set()

        first.result(timeout=3)
        second.result(timeout=3)

    assert spot_entered.is_set()
    assert not runtime.busy


def test_spot_plan_ladder_reentrant(runtime):
    desk = S.SpotDesk()
    desk._loaded = True

    received = []

    def execute(request):
        received.append(dict(request))

        assert runtime.active_operations >= 2

        return S.make_failure(
            "plan_ladder", "example", "test",
            "SYNTHETIC", "Offline test",
        )

    desk._agents = {
        "example": SimpleNamespace(execute=execute)
    }

    request = {
        "operation": "ladder",
        "exchange": "example",
        "account": "test",
        "distribution": "gaussian",
    }

    response = desk.plan_ladder(request)

    assert response.operation == "plan_ladder"
    assert request["operation"] == "ladder"
    assert received[0]["distribution"] == "gaussian"
    assert not runtime.busy


@pytest.mark.parametrize(
    "desk_class",
    [F.TradeDesk, S.SpotDesk],
)
def test_agent_exception_releases_lock(runtime, desk_class):
    desk = desk_class()
    desk._loaded = True

    def execute(request):
        raise RuntimeError("synthetic failure")

    desk._agents = {
        "example": SimpleNamespace(execute=execute)
    }

    result = desk.execute({
        "operation": "balance",
        "exchange": "example",
        "account": "test",
    })

    assert not result.success
    assert not runtime.busy


def test_runtime_has_no_exchange_registry(runtime):
    assert not hasattr(runtime, "_agents")
    assert not hasattr(runtime, "credentials")
