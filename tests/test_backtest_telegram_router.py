import asyncio

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from plugins.backtest.telegram_router import BacktestTelegram
from plugins.backtest.wizard import Screen


def fixture():
    message = SimpleNamespace(
        message_id=10,
        text="BTC",
        reply_text=AsyncMock(),
        edit_text=AsyncMock(),
    )

    query = SimpleNamespace(
        message=message,
        data="backtest:source:binance",
        answer=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
    )

    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=123),
        effective_user=SimpleNamespace(id=123),
        message=message,
        callback_query=query,
    )

    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=message),
    )

    context = SimpleNamespace(
        bot=bot,
        application=SimpleNamespace(
            create_task=asyncio.create_task,
        ),
    )

    return update, context


def test_open_and_stale_callback():
    async def scenario():
        update, context = fixture()
        router = BacktestTelegram()
        key = ("123", None)

        await router.open(update, context, key)

        assert context.bot.send_message.await_count == 1

        update.callback_query.message = SimpleNamespace(
            message_id=999,
        )

        await router.callback(update, context, key)

        assert context.bot.send_message.await_count == 1

        update.callback_query.answer.assert_awaited_once_with(
            "Outdated backtest screen.",
            show_alert=True,
        )

    asyncio.run(scenario())


def test_valid_callback():
    async def scenario():
        update, context = fixture()
        router = BacktestTelegram()
        key = ("123", None)

        await router.open(update, context, key)
        await router.callback(update, context, key)

        assert context.bot.send_message.await_count == 2

        update.callback_query.answer.assert_awaited_once()

        update.callback_query.edit_message_reply_markup \
            .assert_awaited_once_with(reply_markup=None)

    asyncio.run(scenario())


def test_invalid_action():
    async def scenario():
        update, context = fixture()
        router = BacktestTelegram()
        key = ("123", None)

        await router.open(update, context, key)

        update.callback_query.data = "backtest:run"

        await router.callback(update, context, key)

        assert context.bot.send_message.await_count == 1

    asyncio.run(scenario())


def test_reset_invalidates_buttons():
    async def scenario():
        update, context = fixture()
        router = BacktestTelegram()
        key = ("123", None)

        await router.open(update, context, key)

        router.reset(key)

        await router.callback(update, context, key)

        assert context.bot.send_message.await_count == 1

    asyncio.run(scenario())


def test_busy_guard():
    async def scenario():
        update, context = fixture()

        jobs = SimpleNamespace(
            is_busy=lambda: True,
        )

        router = BacktestTelegram(jobs=jobs)

        await router.open(
            update, context, ("123", None)
        )

        update.message.reply_text.assert_awaited_once()
        context.bot.send_message.assert_not_awaited()

    asyncio.run(scenario())


def test_text_routing():
    async def scenario():
        update, context = fixture()

        wizard = Mock()

        wizard.handle_text.return_value = Screen(
            "Next screen", [], "await_year"
        )

        router = BacktestTelegram(wizard=wizard)

        key = ("123", None)

        await router.text(update, context, key)

        wizard.handle_text.assert_called_once_with(
            key, "BTC"
        )

        context.bot.send_message.assert_awaited_once()

    asyncio.run(scenario())


def test_cancel_ownership_and_message_binding():
    async def scenario():
        update, context = fixture()

        jobs = SimpleNamespace(
            is_busy=lambda: True,
            cancel=Mock(return_value=True),
        )

        router = BacktestTelegram(jobs=jobs)

        job_id = "a" * 32

        router._job_messages[job_id] = (
            "123:123", 123, 10
        )

        update.callback_query.data = (
            "backtest:cancel:" + job_id
        )

        update.effective_user.id = 456

        await router.cancel(update)
        jobs.cancel.assert_not_called()

        update.effective_user.id = 123
        update.callback_query.message.message_id = 999

        await router.cancel(update)
        jobs.cancel.assert_not_called()

        update.callback_query.message.message_id = 10

        await router.cancel(update)

        jobs.cancel.assert_called_once_with(
            "123:123", job_id
        )

    asyncio.run(scenario())


def test_run_consumes_request_once(monkeypatch):
    async def scenario():
        update, context = fixture()

        wizard = Mock()

        wizard.handle_callback.return_value = Screen(
            "Ready", [], "ready"
        )

        request = object()

        wizard.take_ready_request.return_value = request

        router = BacktestTelegram(wizard=wizard)

        start = AsyncMock()

        monkeypatch.setattr(router, "_start", start)

        key = ("123", None)

        router._screens[key] = (
            10, frozenset({"run"})
        )

        update.callback_query.data = "backtest:run"

        await router.callback(update, context, key)
        await router.callback(update, context, key)

        wizard.take_ready_request.assert_called_once_with(
            key
        )

        start.assert_awaited_once_with(
            update, context, request
        )

    asyncio.run(scenario())


def test_monitor_blocks_restart():
    async def scenario():
        router = BacktestTelegram()

        release = asyncio.Event()

        task = asyncio.create_task(release.wait())

        router._monitors.add(task)

        assert router.is_busy()

        release.set()
        await task

        assert not router.is_busy()

    asyncio.run(scenario())


def test_background_launch(monkeypatch):
    async def scenario():
        update, context = fixture()

        jobs = SimpleNamespace(
            is_busy=lambda: False,
            start=Mock(return_value="a" * 32),
        )

        router = BacktestTelegram(jobs=jobs)

        release = asyncio.Event()

        async def monitor(*args):
            await release.wait()

        monkeypatch.setattr(
            router, "_monitor", monitor
        )

        request = object()

        await router._start(
            update, context, request
        )

        jobs.start.assert_called_once_with(
            "123:123", request
        )

        assert router.is_busy()

        release.set()

        await asyncio.gather(*router._monitors)

        assert not router.is_busy()

    asyncio.run(scenario())
