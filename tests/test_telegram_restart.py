import asyncio
import tempfile
from pathlib import Path
import json
from unittest.mock import AsyncMock, Mock

import pytest

import localdex_bot as B


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setattr(B, "ALLOWED_USERS", {123})
    monkeypatch.setattr(B, "RESTART_REQUESTED", False)
    monkeypatch.setattr(B, "ACTIVE_OPERATIONS", 0)
    monkeypatch.setenv("INVOCATION_ID", "a" * 32)

    root = B.data_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)

    marker_directory = tempfile.TemporaryDirectory(
        prefix="restart-test-", dir=root
    )

    marker = (
        Path(marker_directory.name)
        / "telegram-restart.json"
    )

    monkeypatch.setattr(
        B, "restart_marker", lambda: marker
    )

    update = Mock()
    update.effective_user.id = 123
    update.effective_chat.id = 123
    update.effective_chat.type = "private"
    update.message.reply_text = AsyncMock()

    context = Mock()
    context.application.stop_running = Mock()

    try:
        yield update, context, marker
    finally:
        marker_directory.cleanup()


def test_authorized_restart(state):
    update, context, marker = state

    asyncio.run(B.restart(update, context))

    assert B.RESTART_REQUESTED
    assert marker.is_file()
    assert json.loads(marker.read_text())["chat_id"] == 123
    context.application.stop_running.assert_called_once()


def test_unauthorized_restart(state):
    update, context, marker = state
    update.effective_user.id = 999

    asyncio.run(B.restart(update, context))

    assert not B.RESTART_REQUESTED
    assert not marker.exists()
    context.application.stop_running.assert_not_called()


def test_group_restart_rejected(state):
    update, context, marker = state
    update.effective_chat.type = "group"

    asyncio.run(B.restart(update, context))

    assert not B.RESTART_REQUESTED
    assert not marker.exists()
    context.application.stop_running.assert_not_called()


def test_unmanaged_restart_rejected(state, monkeypatch):
    update, context, marker = state
    monkeypatch.delenv("INVOCATION_ID", raising=False)

    asyncio.run(B.restart(update, context))

    assert not B.RESTART_REQUESTED
    assert not marker.exists()
    context.application.stop_running.assert_not_called()


def test_active_operation_blocks_restart(state, monkeypatch):
    update, context, marker = state
    monkeypatch.setattr(B, "ACTIVE_OPERATIONS", 1)

    asyncio.run(B.restart(update, context))

    assert not B.RESTART_REQUESTED
    assert not marker.exists()
    context.application.stop_running.assert_not_called()


def test_duplicate_restart_rejected(state, monkeypatch):
    update, context, marker = state
    monkeypatch.setattr(B, "RESTART_REQUESTED", True)

    asyncio.run(B.restart(update, context))

    assert not marker.exists()
    context.application.stop_running.assert_not_called()


def test_marker_failure_blocks_restart(state, monkeypatch):
    update, context, marker = state

    monkeypatch.setattr(
        B, "atomic_write_text",
        Mock(side_effect=OSError("storage unavailable")),
    )

    asyncio.run(B.restart(update, context))

    assert not B.RESTART_REQUESTED
    context.application.stop_running.assert_not_called()


def test_success_notification(state, monkeypatch):
    update, context, marker = state

    asyncio.run(B.restart(update, context))

    monkeypatch.setenv("INVOCATION_ID", "b" * 32)

    app = Mock()
    app.bot.send_message = AsyncMock()

    asyncio.run(B.post_start(app))

    app.bot.send_message.assert_awaited_once()
    assert not marker.exists()


def test_no_notification_same_invocation(state):
    update, context, marker = state

    asyncio.run(B.restart(update, context))

    app = Mock()
    app.bot.send_message = AsyncMock()

    asyncio.run(B.post_start(app))

    app.bot.send_message.assert_not_awaited()
    assert marker.exists()


def test_operation_tracking(state):
    async def handler(update, context):
        assert B.ACTIVE_OPERATIONS == 1
        return "completed"

    wrapped = B.tracked_operation(handler)

    assert asyncio.run(wrapped(None, None)) == "completed"
    assert B.ACTIVE_OPERATIONS == 0


def test_operation_tracking_exception(state):
    async def handler(update, context):
        raise RuntimeError("operation failed")

    wrapped = B.tracked_operation(handler)

    with pytest.raises(RuntimeError):
        asyncio.run(wrapped(None, None))

    assert B.ACTIVE_OPERATIONS == 0


def test_new_operation_blocked_during_restart(state, monkeypatch):
    monkeypatch.setattr(B, "RESTART_REQUESTED", True)

    handler = AsyncMock()
    wrapped = B.tracked_operation(handler)

    asyncio.run(wrapped(None, None))

    handler.assert_not_awaited()
    assert B.ACTIVE_OPERATIONS == 0


def test_background_task_blocks_restart(state):
    update, context, marker = state

    async def scenario():
        worker = asyncio.create_task(asyncio.sleep(60))

        try:
            await B.restart(update, context)
            assert not B.RESTART_REQUESTED
            assert not marker.exists()
            context.application.stop_running.assert_not_called()
        finally:
            worker.cancel()
            await asyncio.gather(
                worker, return_exceptions=True
            )

    asyncio.run(scenario())
