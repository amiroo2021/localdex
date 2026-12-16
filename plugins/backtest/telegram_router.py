"""Standalone Telegram routing for historical backtests."""

from __future__ import annotations

import asyncio
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

from .jobs import BacktestJobs, JobBusy
from .wizard import BacktestWizard
from .telegram_delivery import monitor_job

logger = logging.getLogger(__name__)


class BacktestTelegram:
    def __init__(self, *, wizard=None, jobs=None):
        self.wizard = (
            BacktestWizard() if wizard is None else wizard
        )
        self.jobs = (
            BacktestJobs() if jobs is None else jobs
        )
        self._screens = {}
        self._monitors = set()
        self._job_messages = {}

    @staticmethod
    def owner(update):
        return (
            f"{update.effective_chat.id}:"
            f"{update.effective_user.id}"
        )

    def reset(self, key):
        self.wizard.reset(key)
        self._screens.pop(key, None)

    def is_busy(self):
        return self.jobs.is_busy() or any(
            not task.done()
            for task in self._monitors
        )

    async def _send_screen(
        self, bot, chat_id, key, screen
    ):
        self._screens.pop(key, None)

        rows = []
        allowed = set()

        for row in screen.buttons:
            buttons = []

            for button in row:
                suffix = button["callback_data"]
                callback = f"backtest:{suffix}"

                if len(callback.encode("utf-8")) > 64:
                    raise ValueError(
                        "Backtest callback too long"
                    )

                allowed.add(suffix)

                buttons.append(
                    InlineKeyboardButton(
                        button["text"],
                        callback_data=callback,
                    )
                )

            if buttons:
                rows.append(buttons)

        message = await bot.send_message(
            chat_id=chat_id,
            text=screen.text,
            reply_markup=(
                InlineKeyboardMarkup(rows)
                if rows else None
            ),
            parse_mode=None,
        )

        if screen.state != "closed":
            self._screens[key] = (
                message.message_id,
                frozenset(allowed),
            )

        return message

    async def open(self, update, context, key):
        if self.is_busy():
            await update.message.reply_text(
                "A backtest is already running "
                "or delivering results."
            )
            return

        screen = self.wizard.open(key)

        await self._send_screen(
            context.bot,
            update.effective_chat.id,
            key,
            screen,
        )

    async def callback(self, update, context, key):
        query = update.callback_query
        suffix = query.data.removeprefix("backtest:")

        if suffix.startswith("cancel:"):
            await self.cancel(update)
            return

        current = self._screens.get(key)

        if (
            current is None
            or query.message is None
            or query.message.message_id != current[0]
            or suffix not in current[1]
        ):
            await query.answer(
                "Outdated backtest screen.",
                show_alert=True,
            )
            return

        if self.is_busy():
            await query.answer(
                "A backtest is already active.",
                show_alert=True,
            )
            return

        await query.answer()

        # Invalidate the previous keyboard before advancing.
        self._screens.pop(key, None)

        try:
            await query.edit_message_reply_markup(
                reply_markup=None
            )
        except TelegramError:
            pass

        # Instrument resolution may perform public HTTP.
        screen = await asyncio.to_thread(
            self.wizard.handle_callback,
            key,
            suffix,
        )

        if screen.state == "ready":
            request = self.wizard.take_ready_request(key)

            if request is None:
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text="Request expired. Open /backtest.",
                )
                return

            self.reset(key)

            await self._start(
                update,
                context,
                request,
            )
            return

        await self._send_screen(
            context.bot,
            update.effective_chat.id,
            key,
            screen,
        )

    async def text(self, update, context, key):
        if self.is_busy():
            return

        screen = await asyncio.to_thread(
            self.wizard.handle_text,
            key,
            update.message.text,
        )

        if screen is not None:
            await self._send_screen(
                context.bot,
                update.effective_chat.id,
                key,
                screen,
            )

    async def _start(self, update, context, request):
        if self.is_busy():
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="A backtest is already active.",
            )
            return

        chat_id = update.effective_chat.id
        owner = self.owner(update)

        message = await context.bot.send_message(
            chat_id=chat_id,
            text="📊 Preparing GoldenFib backtest...",
        )

        try:
            job_id = self.jobs.start(owner, request)

        except JobBusy:
            await message.edit_text(
                "A backtest is already active."
            )
            return

        self._job_messages[job_id] = (
            owner,
            chat_id,
            message.message_id,
        )

        coroutine = self._monitor(
            context.bot,
            chat_id,
            message.message_id,
            owner,
            job_id,
            request,
        )

        try:
            task = context.application.create_task(
                coroutine,
                name=f"localdex-backtest-monitor:{job_id}",
            )

        except Exception:
            coroutine.close()
            self.jobs.cancel(owner, job_id)
            self._job_messages.pop(job_id, None)
            raise

        self._monitors.add(task)
        task.add_done_callback(self._monitors.discard)

    async def _monitor(
        self, bot, chat_id, message_id,
        owner, job_id, request,
    ):
        try:
            return await monitor_job(
                bot,
                chat_id,
                message_id,
                self.jobs,
                owner,
                job_id,
                request,
            )

        except asyncio.CancelledError:
            self.jobs.cancel(owner, job_id)
            raise

        except Exception:
            logger.exception(
                "Backtest Telegram monitor failed"
            )
            self.jobs.cancel(owner, job_id)

        finally:
            self._job_messages.pop(job_id, None)

    async def cancel(self, update):
        query = update.callback_query
        job_id = query.data.removeprefix(
            "backtest:cancel:"
        )

        owner = self.owner(update)

        expected = (
            owner,
            update.effective_chat.id,
            getattr(query.message, "message_id", None),
        )

        if self._job_messages.get(job_id) != expected:
            await query.answer(
                "Inactive backtest.",
                show_alert=True,
            )
            return

        try:
            accepted = self.jobs.cancel(owner, job_id)
        except KeyError:
            accepted = False

        await query.answer(
            "Cancellation requested."
            if accepted else
            "Backtest already finishing or completed.",
            show_alert=not accepted,
        )
