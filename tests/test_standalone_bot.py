"""Offline standalone Telegram bot tests."""

import asyncio
import importlib
from pathlib import Path
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import paths


@pytest.fixture
def root(tmp_path, monkeypatch):
    directory = tmp_path / "PortableDex"
    directory.mkdir()

    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: directory,
    )

    return directory


def load_bot(root, content=None):
    if content is not None:
        target = root / ".env"
        target.write_text(content)
        target.chmod(0o600)

    sys.modules.pop("localdex_bot", None)
    source = (
        Path(__file__).resolve().parent.parent
        / "localdex_bot.py"
    )

    spec = importlib.util.spec_from_file_location(
        "localdex_bot", source
    )

    module = importlib.util.module_from_spec(spec)
    sys.modules["localdex_bot"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def bot(root):
    module = load_bot(
        root,
        "TELEGRAM_BOT_TOKEN=123456:synthetic-token\n"
        "TELEGRAM_ALLOWED_USERS=10001,10002\n",
    )

    yield module

    sys.modules.pop("localdex_bot", None)


def update(user=10001, chat_type="private"):
    return SimpleNamespace(
        effective_user=(
            SimpleNamespace(id=user)
            if user is not None else None
        ),
        effective_chat=(
            SimpleNamespace(type=chat_type)
            if chat_type is not None else None
        ),
        message=Mock(),
        callback_query=SimpleNamespace(
            data="trade:test",
            message=Mock(),
            answer=AsyncMock(),
        ),
    )


def test_local_configuration(bot):
    assert bot.TOKEN == "123456:synthetic-token"
    assert bot.ALLOWED_USERS == {10001, 10002}


def test_inherited_credentials_ignored(root, monkeypatch):
    monkeypatch.setenv(
        "TELEGRAM_BOT_TOKEN", "foreign-token"
    )
    monkeypatch.setenv(
        "TELEGRAM_ALLOWED_USERS", "99999"
    )

    bot = load_bot(
        root,
        "TELEGRAM_BOT_TOKEN=local-token\n"
        "TELEGRAM_ALLOWED_USERS=10001\n",
    )

    assert bot.TOKEN == "local-token"
    assert bot.ALLOWED_USERS == {10001}


def test_missing_env_no_fallback(root, monkeypatch):
    monkeypatch.setenv(
        "TELEGRAM_BOT_TOKEN", "foreign-token"
    )
    monkeypatch.setenv(
        "TELEGRAM_ALLOWED_USERS", "99999"
    )

    bot = load_bot(root)

    assert bot.TOKEN == ""
    assert bot.ALLOWED_USERS == set()


def test_interpolation_disabled(root, monkeypatch):
    monkeypatch.setenv(
        "FOREIGN_TOKEN", "foreign-secret"
    )
    monkeypatch.setenv(
        "FOREIGN_USERS", "99999"
    )

    bot = load_bot(
        root,
        "TELEGRAM_BOT_TOKEN=${FOREIGN_TOKEN}\n"
        "TELEGRAM_ALLOWED_USERS=${FOREIGN_USERS}\n",
    )

    assert bot.TOKEN == "${FOREIGN_TOKEN}"
    assert bot.ALLOWED_USERS == set()


def test_hermes_home_not_created(root, monkeypatch):
    monkeypatch.delenv("HERMES_HOME", raising=False)

    load_bot(root)

    assert "HERMES_HOME" not in os.environ


def test_hermes_home_not_modified(root, monkeypatch):
    monkeypatch.setenv(
        "HERMES_HOME", "/foreign/installation"
    )

    load_bot(root)

    assert os.environ["HERMES_HOME"] == (
        "/foreign/installation"
    )


def test_foreign_working_directory(root, monkeypatch):
    foreign = root.parent / "ForeignDex"
    foreign.mkdir()

    (foreign / ".env").write_text(
        "TELEGRAM_BOT_TOKEN=foreign-token\n"
        "TELEGRAM_ALLOWED_USERS=99999\n"
    )

    monkeypatch.chdir(foreign)

    bot = load_bot(
        root,
        "TELEGRAM_BOT_TOKEN=local-token\n"
        "TELEGRAM_ALLOWED_USERS=10001\n",
    )

    assert bot.TOKEN == "local-token"
    assert bot.ALLOWED_USERS == {10001}


def test_independent_installations(root, monkeypatch):
    first = load_bot(
        root,
        "TELEGRAM_BOT_TOKEN=first-token\n"
        "TELEGRAM_ALLOWED_USERS=10001\n",
    )

    second_root = root.parent / "AnotherDex"
    second_root.mkdir()

    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: second_root,
    )

    second = load_bot(
        second_root,
        "TELEGRAM_BOT_TOKEN=second-token\n"
        "TELEGRAM_ALLOWED_USERS=20001\n",
    )

    assert first.TOKEN == "first-token"
    assert second.TOKEN == "second-token"
    assert first.ALLOWED_USERS == {10001}
    assert second.ALLOWED_USERS == {20001}


@pytest.mark.parametrize(
    "user,chat_type,expected",
    [
        (10001, "private", True),
        (10002, "private", True),
        (99999, "private", False),
        (10001, "group", False),
        (10001, "supergroup", False),
        (10001, "channel", False),
        (None, "private", False),
        (10001, None, False),
    ],
)
def test_authorization(bot, user, chat_type, expected):
    assert bot.authorized(
        update(user, chat_type)
    ) is expected


def test_missing_token_blocks_startup(bot, monkeypatch):
    monkeypatch.setattr(bot, "TOKEN", "")
    builder = Mock()

    monkeypatch.setattr(
        bot.Application, "builder", builder
    )

    with pytest.raises(
        RuntimeError, match="token missing"
    ):
        bot.main()

    builder.assert_not_called()


def test_missing_users_blocks_startup(bot, monkeypatch):
    monkeypatch.setattr(bot, "ALLOWED_USERS", set())
    builder = Mock()

    monkeypatch.setattr(
        bot.Application, "builder", builder
    )

    with pytest.raises(
        RuntimeError, match="No authorized"
    ):
        bot.main()

    builder.assert_not_called()


@pytest.mark.parametrize("mode", ["trade", "tradespot"])
def test_authorized_command(bot, monkeypatch, mode):
    activate = Mock()
    handler = AsyncMock()
    adapter = Mock()

    monkeypatch.setattr(
        bot, "activate_wizard", activate
    )
    monkeypatch.setattr(
        bot, f"handle_{mode}_command", handler
    )
    monkeypatch.setattr(
        bot, "LocalDexAdapter", lambda value: adapter
    )

    event = update()
    context = SimpleNamespace(bot=Mock())

    asyncio.run(getattr(bot, mode)(event, context))

    activate.assert_called_once_with(
        event.message, mode
    )
    handler.assert_awaited_once_with(
        adapter, event.message
    )


@pytest.mark.parametrize("mode", ["trade", "tradespot"])
def test_unauthorized_command(bot, monkeypatch, mode):
    activate = Mock()
    handler = AsyncMock()

    monkeypatch.setattr(
        bot, "activate_wizard", activate
    )
    monkeypatch.setattr(
        bot, f"handle_{mode}_command", handler
    )

    asyncio.run(
        getattr(bot, mode)(
            update(user=99999),
            SimpleNamespace(bot=Mock()),
        )
    )

    activate.assert_not_called()
    handler.assert_not_awaited()


def test_wizard_switch_resets_both(bot, monkeypatch):
    perpetual_reset = Mock()
    spot_reset = Mock()

    monkeypatch.setattr(
        bot.perpetual_wizard,
        "_chat_key_from_message",
        lambda message: "chat-1",
    )
    monkeypatch.setattr(
        bot.perpetual_wizard._WIZARD,
        "reset",
        perpetual_reset,
    )
    monkeypatch.setattr(
        bot.spot_wizard._WIZARD,
        "reset",
        spot_reset,
    )

    bot.activate_wizard(Mock(), "trade")
    assert bot.ACTIVE_WIZARDS["chat-1"] == "trade"

    bot.activate_wizard(Mock(), "tradespot")
    assert bot.ACTIVE_WIZARDS["chat-1"] == "tradespot"

    assert perpetual_reset.call_count == 2
    assert spot_reset.call_count == 2


def test_unauthorized_callback(bot, monkeypatch):
    trade_handler = AsyncMock()
    spot_handler = AsyncMock()

    monkeypatch.setattr(
        bot, "handle_trade_callback", trade_handler
    )
    monkeypatch.setattr(
        bot, "handle_tradespot_callback", spot_handler
    )

    event = update(user=99999)

    asyncio.run(
        bot.callback(event, SimpleNamespace(bot=Mock()))
    )

    event.callback_query.answer.assert_awaited_once_with(
        "Unauthorized", show_alert=True
    )

    trade_handler.assert_not_awaited()
    spot_handler.assert_not_awaited()


@pytest.mark.parametrize("mode", ["trade", "tradespot"])
def test_callback_routing(bot, monkeypatch, mode):
    trade_handler = AsyncMock()
    spot_handler = AsyncMock()
    adapter = Mock()

    monkeypatch.setattr(
        bot, "handle_trade_callback", trade_handler
    )
    monkeypatch.setattr(
        bot, "handle_tradespot_callback", spot_handler
    )
    monkeypatch.setattr(
        bot, "LocalDexAdapter", lambda value: adapter
    )
    monkeypatch.setattr(
        bot.perpetual_wizard,
        "_chat_key_from_message",
        lambda message: "chat-1",
    )

    bot.ACTIVE_WIZARDS["chat-1"] = mode

    event = update()
    event.callback_query.data = mode + ":test"

    asyncio.run(
        bot.callback(event, SimpleNamespace(bot=Mock()))
    )

    selected = (
        trade_handler if mode == "trade"
        else spot_handler
    )
    other = (
        spot_handler if mode == "trade"
        else trade_handler
    )

    selected.assert_awaited_once_with(
        adapter,
        event.callback_query,
        mode + ":test",
    )
    other.assert_not_awaited()


def test_inactive_callback_rejected(bot, monkeypatch):
    handler = AsyncMock()

    monkeypatch.setattr(
        bot, "handle_trade_callback", handler
    )
    monkeypatch.setattr(
        bot.perpetual_wizard,
        "_chat_key_from_message",
        lambda message: "chat-1",
    )

    bot.ACTIVE_WIZARDS["chat-1"] = "tradespot"

    event = update()

    asyncio.run(
        bot.callback(event, SimpleNamespace(bot=Mock()))
    )

    handler.assert_not_awaited()

    event.callback_query.answer.assert_awaited_once_with(
        "Inactive session. Open /trade again.",
        show_alert=True,
    )


@pytest.mark.parametrize(
    "mode,user",
    [
        ("trade", 10001),
        ("tradespot", 10001),
        (None, 10001),
        ("trade", 99999),
        ("tradespot", 99999),
    ],
)
def test_text_routing(bot, monkeypatch, mode, user):
    trade_handler = AsyncMock()
    spot_handler = AsyncMock()
    adapter = Mock()

    monkeypatch.setattr(
        bot, "handle_trade_text", trade_handler
    )
    monkeypatch.setattr(
        bot, "handle_tradespot_text", spot_handler
    )
    monkeypatch.setattr(
        bot, "LocalDexAdapter", lambda value: adapter
    )
    monkeypatch.setattr(
        bot.perpetual_wizard,
        "_chat_key_from_message",
        lambda message: "chat-1",
    )

    if mode:
        bot.ACTIVE_WIZARDS["chat-1"] = mode

    event = update(user=user)

    asyncio.run(
        bot.text(event, SimpleNamespace(bot=Mock()))
    )

    if mode == "trade" and user == 10001:
        trade_handler.assert_awaited_once_with(
            adapter, event.message
        )
    else:
        trade_handler.assert_not_awaited()

    if mode == "tradespot" and user == 10001:
        spot_handler.assert_awaited_once_with(
            adapter, event.message
        )
    else:
        spot_handler.assert_not_awaited()


def test_startup_handler_registration(bot, monkeypatch):
    application = Mock()
    builder = Mock()

    builder.token.return_value = builder
    builder.concurrent_updates.return_value = builder
    builder.post_init.return_value = builder
    builder.build.return_value = application

    monkeypatch.setattr(
        bot.Application,
        "builder",
        lambda: builder,
    )

    bot.main()

    builder.token.assert_called_once_with(bot.TOKEN)
    builder.concurrent_updates.assert_called_once_with(False)

    handlers = [
        call.args[0]
        for call in application.add_handler.call_args_list
    ]

    assert len(handlers) == 7
    assert handlers[3].commands == frozenset({"exchange"})
    assert handlers[3].callback.__wrapped__ is bot.exchange
    assert handlers[4].callback is bot.restart
    assert handlers[4].commands == frozenset({"restart"})

    assert handlers[0].commands == frozenset({"trade"})
    assert handlers[1].commands == frozenset({"tradespot"})
    assert handlers[2].commands == frozenset({"backtest"})
    assert handlers[2].callback.__wrapped__ is bot.backtest
    assert handlers[5].callback.__wrapped__ is bot.callback
    assert handlers[6].callback.__wrapped__ is bot.text

    application.run_polling.assert_called_once_with(
        drop_pending_updates=True
    )
