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


async def trade(update, context):
    if not authorized(update):
        return

    await handle_trade_command(
        LocalDexAdapter(context.bot),
        update.message,
    )


async def callback(update, context):
    query = update.callback_query

    if not authorized(update):
        await query.answer("Unauthorized", show_alert=True)
        return

    await handle_trade_callback(
        LocalDexAdapter(context.bot),
        query,
        query.data,
    )


async def text(update, context):
    if not authorized(update):
        return

    await handle_trade_text(
        LocalDexAdapter(context.bot),
        update.message,
    )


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
    app.add_handler(
        CallbackQueryHandler(callback, pattern=r"^trade:")
    )
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, text)
    )

    print("LocalDex starting...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
