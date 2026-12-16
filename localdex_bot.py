"""Standalone LocalDex Telegram bot — no Hermes or AI."""

import re
import os
import json
import asyncio
from functools import wraps
import logging
from paths import (
    env_file,
    data_dir,
    atomic_write_text,
    read_private_text,
)
from telegram import (
    BotCommand,
    BotCommandScopeDefault,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
)

from dotenv import dotenv_values
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
)

from localdex_adapter import LocalDexAdapter
from plugins.trade.wizard import (
    handle_trade_command,
    handle_trade_callback,
    handle_trade_text,
)

from plugins.trade import wizard as perpetual_wizard
from plugins.tradespot import wizard as spot_wizard
from plugins.tradespot.wizard import (
    handle_tradespot_command,
    handle_tradespot_callback,
    handle_tradespot_text,
)

from plugins.backtest.telegram_router import BacktestTelegram

BACKTEST = BacktestTelegram()

from plugins.exchange.wizard import EXCHANGE

ACTIVE_WIZARDS = {}

RESTART_EXIT_CODE = 75
RESTART_REQUESTED = False
ACTIVE_OPERATIONS = 0


def restart_marker():
    return data_dir() / "telegram-restart.json"


def managed_by_systemd():
    invocation = os.environ.get("INVOCATION_ID", "")
    return bool(re.fullmatch(r"[0-9a-fA-F]{32}", invocation))


async def restart(update, context):
    global RESTART_REQUESTED

    if not authorized(update):
        return

    if not managed_by_systemd():
        await update.message.reply_text(
            "Restart unavailable: bot is not running "
            "under a recognized systemd invocation."
        )
        return

    if RESTART_REQUESTED:
        await update.message.reply_text(
            "Restart already requested."
        )
        return

    if ACTIVE_OPERATIONS:
        await update.message.reply_text(
            "Restart postponed: trading operation active. "
            "Please try again shortly."
        )
        return

    if BACKTEST.is_busy():
        await update.message.reply_text(
            "Restart postponed: backtest active. "
            "Please wait for completion or cancel it."
        )
        return

    # Only explicitly identified trading jobs block restart.
    # Telegram polling and SDK infrastructure tasks are not
    # trading operations and must not prevent an idle restart.
    current = asyncio.current_task()
    pending = [
        task for task in asyncio.all_tasks()
        if task is not current
        and not task.done()
        and task.get_name().startswith("localdex-trading:")
    ]

    if pending:
        await update.message.reply_text(
            "Restart postponed: background work is active. "
            "Please try again shortly."
        )
        return

    try:
        atomic_write_text(
            restart_marker(),
            json.dumps({
                "chat_id": update.effective_chat.id,
                "user_id": update.effective_user.id,
                "invocation_id": os.environ["INVOCATION_ID"],
            }),
        )
    except Exception:
        logging.exception("Cannot save restart marker")
        await update.message.reply_text(
            "Restart refused: unable to save restart state."
        )
        return

    RESTART_REQUESTED = True

    try:
        await update.message.reply_text(
            "🔄 Restarting Telegram trading service...\\n"
            "Existing exchange orders and positions "
            "will remain unchanged."
        )
    finally:
        context.application.stop_running()


def telegram_commands():
    """Canonical native Telegram command menu."""
    return [
        BotCommand("trade", "Perpetual trading"),
        BotCommand("tradespot", "Spot trading"),
        BotCommand("backtest", "GoldenFib historical backtest"),
        BotCommand("exchange", "Exchange account management"),
        BotCommand("restart", "Restart trading service"),
    ]


async def sync_telegram_commands(bot):
    """Replace inherited command menus in supported private scopes."""
    commands = telegram_commands()

    scopes = [
        BotCommandScopeDefault(),
        BotCommandScopeAllPrivateChats(),
    ]

    scopes.extend(
        BotCommandScopeChat(chat_id=user_id)
        for user_id in sorted(ALLOWED_USERS)
    )

    successful = 0
    failed = 0

    for scope in scopes:
        for language in ("", "en", "fa"):
            try:
                result = await bot.set_my_commands(
                    commands,
                    scope=scope,
                    language_code=language,
                )
                if result is False:
                    raise RuntimeError(
                        "Telegram rejected command registration"
                    )
                successful += 1
            except Exception:
                failed += 1
                logging.warning(
                    "Telegram command menu synchronization failed: "
                    "scope=%s language=%s",
                    scope.type,
                    language or "default",
                )

    logging.info(
        "Telegram command menus synchronized: "
        "%s successful, %s failed",
        successful,
        failed,
    )


async def post_init(app):
    try:
        await sync_telegram_commands(app.bot)
    except Exception:
        logging.exception("Telegram command registration failed")

    async def notify_when_running():
        for _ in range(300):
            if app.running and app.updater.running:
                await post_start(app)
                return
            await asyncio.sleep(0.1)

    asyncio.create_task(
        notify_when_running(),
        name="localdex-restart-notification",
    )


async def post_start(app):
    marker = restart_marker()

    if not marker.exists():
        return

    try:
        payload = json.loads(read_private_text(marker))

        user_id = int(payload["user_id"])
        chat_id = int(payload["chat_id"])

        if user_id not in ALLOWED_USERS or chat_id != user_id:
            marker.unlink(missing_ok=True)
            return

        invocation = os.environ.get("INVOCATION_ID", "")

        if not managed_by_systemd():
            return

        if invocation == payload.get("invocation_id"):
            return

        await app.bot.send_message(
            chat_id=chat_id,
            text=(
                "🟢 Telegram trading service restarted "
                "successfully.\\n"
                "Open /trade, /tradespot or /backtest to continue."
            ),
        )

        marker.unlink(missing_ok=True)

    except Exception:
        logging.exception("Restart notification failed")


config = dotenv_values(env_file(), interpolate=False)

TOKEN = (config.get("TELEGRAM_BOT_TOKEN") or "").strip()

ALLOWED_USERS = {
    int(value)
    for value in re.split(
        r"[,\s]+",
        config.get("TELEGRAM_ALLOWED_USERS") or "",
    )
    if value.isdecimal()
}

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def authorized(update):
    user = update.effective_user
    chat = update.effective_chat
    return (
        user is not None
        and user.id in ALLOWED_USERS
        and chat is not None
        and chat.type == "private"
    )


def activate_wizard(message, mode):
    key = perpetual_wizard._chat_key_from_message(message)
    perpetual_wizard._WIZARD.reset(key)
    spot_wizard._WIZARD.reset(key)
    BACKTEST.reset(key)
    EXCHANGE.reset(key)
    ACTIVE_WIZARDS[key] = mode
    return key


async def trade(update, context):
    if not authorized(update):
        return

    activate_wizard(update.message, "trade")

    await handle_trade_command(
        LocalDexAdapter(context.bot),
        update.message,
    )


async def tradespot(update, context):
    if not authorized(update):
        return

    activate_wizard(update.message, "tradespot")

    await handle_tradespot_command(
        LocalDexAdapter(context.bot),
        update.message,
    )


async def backtest(update, context):
    if not authorized(update):
        return

    if BACKTEST.is_busy():
        await update.message.reply_text(
            "A backtest is already active."
        )
        return

    key = activate_wizard(update.message, "backtest")
    await BACKTEST.open(update, context, key)


async def exchange(update, context):
    if not authorized(update):
        return

    key = activate_wizard(update.message, "exchange")
    await EXCHANGE.open(update, context, key)


async def callback(update, context):
    query = update.callback_query

    if not authorized(update):
        await query.answer("Unauthorized", show_alert=True)
        return

    # Cancellation remains available after switching
    # to /trade or /tradespot.
    if query.data.startswith("backtest:cancel:"):
        await BACKTEST.cancel(update)
        return

    mode = query.data.split(":", 1)[0]
    key = perpetual_wizard._chat_key_from_message(query.message)

    if ACTIVE_WIZARDS.get(key) != mode:
        await query.answer(
            "Inactive session. Open /" + mode + " again.",
            show_alert=True,
        )
        return

    adapter = LocalDexAdapter(context.bot)

    if mode == "tradespot":
        await handle_tradespot_callback(adapter, query, query.data)
    elif mode == "trade":
        await handle_trade_callback(adapter, query, query.data)
    elif mode == "backtest":
        await BACKTEST.callback(update, context, key)
    elif mode == "exchange":
        await EXCHANGE.callback(update, context, key)


async def text(update, context):
    if not authorized(update):
        return

    key = perpetual_wizard._chat_key_from_message(update.message)
    mode = ACTIVE_WIZARDS.get(key)
    adapter = LocalDexAdapter(context.bot)

    if mode == "tradespot":
        await handle_tradespot_text(adapter, update.message)
    elif mode == "trade":
        await handle_trade_text(adapter, update.message)
    elif mode == "backtest":
        await BACKTEST.text(update, context, key)
    elif mode == "exchange":
        await EXCHANGE.text(update, context, key)



def tracked_operation(handler):
    @wraps(handler)
    async def wrapped(update, context):
        global ACTIVE_OPERATIONS

        if RESTART_REQUESTED:
            return

        ACTIVE_OPERATIONS += 1

        try:
            return await handler(update, context)
        finally:
            ACTIVE_OPERATIONS -= 1

    return wrapped


def main():
    if not TOKEN:
        raise RuntimeError("Telegram bot token missing")

    if not ALLOWED_USERS:
        raise RuntimeError("No authorized Telegram users")

    app = (
        Application.builder()
        .token(TOKEN)
        .concurrent_updates(False)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler("trade", tracked_operation(trade)))
    app.add_handler(CommandHandler("tradespot", tracked_operation(tradespot)))
    app.add_handler(
        CommandHandler("backtest", tracked_operation(backtest))
    )
    app.add_handler(
        CommandHandler("exchange", tracked_operation(exchange))
    )
    app.add_handler(CommandHandler("restart", restart))
    app.add_handler(
        CallbackQueryHandler(tracked_operation(callback), pattern=r"^(trade|tradespot|backtest|exchange):")
    )
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, tracked_operation(text))
    )

    print("LocalDex starting...")
    app.run_polling(drop_pending_updates=True)

    if RESTART_REQUESTED:
        raise SystemExit(RESTART_EXIT_CODE)


if __name__ == "__main__":
    main()
