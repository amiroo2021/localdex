"""Standalone Telegram message transport for LocalDex."""

from telegram import InlineKeyboardButton, InlineKeyboardMarkup


class LocalDexAdapter:
    def __init__(self, bot):
        self.bot = bot

    async def send_inline_keyboard(
        self,
        chat_id,
        text,
        buttons,
        callback_prefix="trade",
        metadata=None,
    ):
        rows = []

        for row in buttons:
            keyboard_row = []

            for button in row:
                label = str(button.get("text", ""))
                data = str(button.get("callback_data", ""))

                if not label or not data:
                    continue

                keyboard_row.append(
                    InlineKeyboardButton(
                        label,
                        callback_data=f"{callback_prefix}:{data}",
                    )
                )

            if keyboard_row:
                rows.append(keyboard_row)

        return await self.bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=InlineKeyboardMarkup(rows) if rows else None,
            message_thread_id=(metadata or {}).get("thread_id"),
        )

    async def send(self, chat_id, text, metadata=None):
        return await self.bot.send_message(
            chat_id=chat_id,
            text=text,
            message_thread_id=(metadata or {}).get("thread_id"),
        )
