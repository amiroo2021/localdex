import asyncio
import threading

import pytest

from plugins.trade.ladder_progress import (
    emit_progress,
    observe_telegram_ladder,
)


class BrokenQuery:
    async def edit_message_text(self, **kwargs):
        raise RuntimeError("Synthetic Telegram failure")


def broken(*args, **kwargs):
    raise RuntimeError("Synthetic observer failure")


def test_callback_exception_isolated():
    emit_progress(broken, placed=1, total=10)


@pytest.mark.parametrize(
    "attach_fails,detach_fails",
    [
        (True, False),
        (False, True),
        (True, True),
        (False, False),
    ],
)
def test_observer_lifecycle_failure_isolated(
    attach_fails, detach_fails
):
    calls = []

    def execute():
        calls.append("execute")
        return "execution-result"

    def attach(observer):
        if attach_fails:
            broken()

    def detach(observer):
        if detach_fails:
            broken()

    result = asyncio.run(
        observe_telegram_ladder(
            BrokenQuery(),
            execute,
            attach,
            detach,
        )
    )

    assert result == "execution-result"
    assert calls == ["execute"]


def test_progress_publication_preserves_result():
    observers = []

    def execute():
        for i in range(1000):
            emit_progress(
                observers[0],
                placed=i,
                total=1000,
            )
        return "completed"

    result = asyncio.run(
        observe_telegram_ladder(
            BrokenQuery(),
            execute,
            observers.append,
            lambda observer: None,
        )
    )

    assert result == "completed"


def test_slow_telegram_edit_does_not_block_execution():
    async def scenario():
        entered = threading.Event()
        completed = threading.Event()
        observers = []

        class SlowQuery:
            async def edit_message_text(self, **kwargs):
                entered.set()
                await asyncio.sleep(60)

        def execute():
            emit_progress(
                observers[0],
                placed=1,
                total=2,
            )

            assert entered.wait(5)

            emit_progress(
                observers[0],
                placed=2,
                total=2,
            )

            completed.set()
            return "completed"

        result = await asyncio.wait_for(
            observe_telegram_ladder(
                SlowQuery(),
                execute,
                observers.append,
                lambda observer: None,
            ),
            timeout=8,
        )

        assert completed.is_set()
        assert result == "completed"

    asyncio.run(scenario())


def test_webtrade_progress_lock_contention():
    from plugins.trade.web_ladder_jobs import WebLadderJobs

    jobs = WebLadderJobs()

    ready = threading.Event()
    proceed = threading.Event()
    completed = threading.Event()

    calls = []

    def execute(progress):
        calls.append("execute")
        ready.set()

        assert proceed.wait(5)

        progress({"placed": 5, "total": 10})

        completed.set()

        return "execution-result"

    job_id = jobs.start("owner", 10, execute)

    try:
        assert ready.wait(5)

        with jobs._lock:
            proceed.set()

            assert completed.wait(3), (
                "Progress publication blocked execution"
            )
    finally:
        proceed.set()
        jobs.close()

    result = jobs.snapshot("owner", job_id)

    assert result["finished"] is True
    assert result["result"] == "execution-result"
    assert result["frame"] is None
    assert calls == ["execute"]


def test_webtrade_invalid_progress_preserves_result():
    from plugins.trade.web_ladder_jobs import WebLadderJobs

    jobs = WebLadderJobs()

    calls = []

    def execute(progress):
        calls.append("execute")

        progress(None)
        progress(123)
        progress(object())

        return "execution-result"

    job_id = jobs.start("owner", 10, execute)

    jobs.close()

    result = jobs.snapshot("owner", job_id)

    assert result["finished"] is True
    assert result["result"] == "execution-result"
    assert calls == ["execute"]


def test_custom_progress_formatter():
    async def scenario():
        rendered = threading.Event()
        observers = []
        messages = []

        class Query:
            async def edit_message_text(self, **kwargs):
                messages.append(kwargs["text"])
                rendered.set()

        def renderer(frame):
            return f"Custom: {frame['placed']}/{frame['total']}"

        def execute():
            emit_progress(
                observers[0],
                placed=3,
                total=10,
            )

            assert rendered.wait(5)
            return "execution-result"

        result = await observe_telegram_ladder(
            Query(),
            execute,
            observers.append,
            lambda observer: None,
            renderer=renderer,
        )

        assert result == "execution-result"
        assert messages == ["Custom: 3/10"]

    asyncio.run(scenario())


def test_custom_formatter_failure_preserves_execution():
    async def scenario():
        attempted = threading.Event()
        observers = []

        def renderer(frame):
            attempted.set()
            raise ValueError("Synthetic formatter failure")

        def execute():
            emit_progress(
                observers[0],
                placed=1,
                total=10,
            )

            assert attempted.wait(5)
            return "execution-result"

        result = await observe_telegram_ladder(
            BrokenQuery(),
            execute,
            observers.append,
            lambda observer: None,
            renderer=renderer,
        )

        assert result == "execution-result"

    asyncio.run(scenario())


@pytest.mark.parametrize("suffix", ["confirm", "resume"])
def test_aftermath_dispatcher_progress_failure(
    monkeypatch, suffix
):
    from types import SimpleNamespace
    from plugins.trade import wizard

    async def scenario():
        attempted = threading.Event()
        executed = []
        messages = []

        state = SimpleNamespace(
            state="ladder_confirm",
            ladder={},
            symbol="BTC",
        )

        class Query:
            async def edit_message_text(self, **kwargs):
                text = kwargs["text"]

                if text == "FINAL EXECUTION RESULT":
                    messages.append(text)
                    return

                attempted.set()

                raise RuntimeError(
                    "Synthetic Telegram progress failure"
                )

        def execute(chat_key, action):
            executed.append(action)

            callback = state.ladder["on_progress"]

            callback({
                "placed": 1,
                "total": 10,
                "symbol": "BTC",
                "status": "submitting",
            })

            assert attempted.wait(5)

            callback({
                "placed": 10,
                "total": 10,
                "symbol": "BTC",
                "status": "verifying",
            })

            return SimpleNamespace(
                text="FINAL EXECUTION RESULT",
                buttons=[],
            )

        monkeypatch.setattr(
            wizard,
            "_WIZARD",
            SimpleNamespace(
                _state_for=lambda key: state,
                handle_callback=execute,
            ),
        )

        await wizard._dispatch_aftermath_ladder_in_background(
            None,
            Query(),
            ("test-chat",),
            suffix,
        )

        tasks = [
            task for task in asyncio.all_tasks()
            if task.get_name() == "localdex-trading:wizard"
        ]

        assert len(tasks) == 1

        await asyncio.wait_for(tasks[0], timeout=8)

        assert executed == [suffix]
        assert attempted.is_set()
        assert messages == ["FINAL EXECUTION RESULT"]
        assert state.ladder["in_flight"] is False
        assert "on_progress" not in state.ladder

    asyncio.run(scenario())
