"""Standalone LocalDex Telegram bot — no Hermes or AI."""

import os
import re
import logging
from pathlib import Path

from dotenv import dotenv_values
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
)

ROOT = Path(__file__).resolve().parent
os.environ["HERMES_HOME"] = str(ROOT)

from localdex_adapter import LocalDexAdapter
from plugins.trade.wizard import (
    handle_trade_command,
    handle_trade_callback,
    handle_trade_text,
)

from plugins.trade import wizard as perpetual_wizard
from plugins.trade import tradespot_wizard as spot_wizard
from plugins.trade.tradespot_wizard import (
    handle_tradespot_command,
    handle_tradespot_callback,
    handle_tradespot_text,
)

ACTIVE_WIZARDS = {}

config = dotenv_values(ROOT / ".env")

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


async def callback(update, context):
    query = update.callback_query

    if not authorized(update):
        await query.answer("Unauthorized", show_alert=True)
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


def main():
    if not TOKEN:
        raise RuntimeError("Telegram bot token missing")

    if not ALLOWED_USERS:
        raise RuntimeError("No authorized Telegram users")

    app = (
        Application.builder()
        .token(TOKEN)
        .concurrent_updates(False)
        .build()
    )

    app.add_handler(CommandHandler("trade", trade))
    app.add_handler(CommandHandler("tradespot", tradespot))
    app.add_handler(
        CallbackQueryHandler(callback, pattern=r"^(trade|tradespot):")
    )
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, text)
    )

    print("LocalDex starting...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
