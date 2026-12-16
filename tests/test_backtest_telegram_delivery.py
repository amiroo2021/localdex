import asyncio

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from telegram.error import BadRequest

from plugins.backtest import telegram_delivery as delivery


def request():
    return SimpleNamespace(
        provider="binance",
        market="futures",
        price_side="bid",
        symbol="BTCUSDT",
        side="both",
        percentage=Decimal("0.001"),
    )


def snapshot(status="RUNNING", stage="replay"):
    return SimpleNamespace(
        job_id="a" * 32,
        status=status,
        stage=stage,
        elapsed_seconds=65,
        result_id="b" * 32 if status == "COMPLETE" else None,
        filenames=("report.txt", "buy.jpg", "sell.jpg"),
    )


def bot():
    return SimpleNamespace(
        send_message=AsyncMock(),
        send_photo=AsyncMock(),
        send_document=AsyncMock(),
        edit_message_text=AsyncMock(),
    )


def test_progress():
    text = delivery.progress_text(
        request(), snapshot()
    )

    assert "BTCUSDT" in text
    assert "BINANCE FUTURES" in text
    assert "BOTH" in text
    assert "0.001" in text
    assert "1m 05s" in text
    assert "Running historical replay" in text

    keyboard = delivery.progress_keyboard(snapshot())

    callback = keyboard.inline_keyboard[0][0].callback_data

    assert callback == "backtest:cancel:" + "a" * 32
    assert len(callback.encode()) <= 64


@pytest.mark.parametrize(
    "status",
    [
        "CANCELLING",
        "PUBLISHING",
        "COMPLETE",
        "FAILED",
        "CANCELLED",
    ],
)
def test_no_cancel_button_after_boundary(status):
    assert delivery.progress_keyboard(
        snapshot(status)
    ) is None


def test_report_splitting():
    original = (
        "BTCUSDT BUY\n" * 500
        + "📊" * 4000
    )

    chunks = delivery.split_report(original)

    assert "".join(chunks) == original

    assert all(
        0 < len(chunk.encode("utf-16-le")) // 2 <= 3500
        for chunk in chunks
    )


def test_complete_delivery():
    async def scenario():
        client = bot()

        artifacts = {
            "report.txt": b"BTCUSDT BUY SELL",
            "buy.jpg": b"synthetic buy chart",
            "sell.jpg": b"synthetic sell chart",
        }

        def reader(result_id, filename):
            assert result_id == "b" * 32
            return artifacts[filename]

        failures = await delivery.deliver_result(
            client,
            123,
            snapshot("COMPLETE", "complete"),
            reader=reader,
        )

        assert failures == ()

        assert client.send_message.await_count == 1
        assert client.send_photo.await_count == 2
        assert client.send_document.await_count == 3

        for call in client.send_photo.await_args_list:
            assert call.kwargs["chat_id"] == 123

        for call in client.send_document.await_args_list:
            filename = call.kwargs["filename"]

            assert (
                call.kwargs["document"].getvalue()
                == artifacts[filename]
            )

    asyncio.run(scenario())


def test_photo_failure_preserves_documents():
    async def scenario():
        client = bot()

        client.send_photo.side_effect = BadRequest(
            "Synthetic photo failure"
        )

        failures = await delivery.deliver_result(
            client,
            123,
            snapshot("COMPLETE", "complete"),
            reader=lambda *args: b"test",
        )

        assert len(failures) == 2
        assert client.send_document.await_count == 3

    asyncio.run(scenario())


def test_incomplete_job_rejected():
    async def scenario():
        client = bot()

        with pytest.raises(ValueError):
            await delivery.deliver_result(
                client, 123, snapshot()
            )

        client.send_message.assert_not_awaited()
        client.send_photo.assert_not_awaited()
        client.send_document.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "status",
    ["FAILED", "CANCELLED"],
)
def test_terminal_monitor(status):
    async def scenario():
        client = bot()

        final = snapshot(status, status.lower())

        jobs = SimpleNamespace(
            snapshot=lambda *args: final,
            wait=AsyncMock(return_value=final),
        )

        result = await delivery.monitor_job(
            client,
            123,
            456,
            jobs,
            "owner",
            "a" * 32,
            request(),
            interval=0.01,
        )

        assert result.status == status

        jobs.wait.assert_awaited_once()

        client.edit_message_text.assert_awaited_once()
        client.send_photo.assert_not_awaited()
        client.send_document.assert_not_awaited()

    asyncio.run(scenario())


def test_successful_monitor(monkeypatch):
    async def scenario():
        client = bot()

        final = snapshot("COMPLETE", "complete")

        states = iter([
            snapshot(),
            final,
        ])

        jobs = SimpleNamespace(
            snapshot=lambda *args: next(states),
            wait=AsyncMock(return_value=final),
        )

        send = AsyncMock(return_value=())

        monkeypatch.setattr(
            delivery,
            "deliver_result",
            send,
        )

        result = await delivery.monitor_job(
            client,
            123,
            456,
            jobs,
            "owner",
            "a" * 32,
            request(),
            interval=0.01,
        )

        assert result.status == "COMPLETE"

        assert client.edit_message_text.await_count == 2

        jobs.wait.assert_awaited_once()
        send.assert_awaited_once_with(
            client, 123, final
        )

    asyncio.run(scenario())


def test_unchanged_progress_message():
    async def scenario():
        client = bot()

        client.edit_message_text.side_effect = BadRequest(
            "Message is not modified"
        )

        assert await delivery._edit_progress(
            client,
            123,
            456,
            request(),
            snapshot(),
        )

    asyncio.run(scenario())
