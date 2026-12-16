"""Telegram presentation for portable historical backtest jobs."""

from __future__ import annotations

import asyncio
import io
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError

from .outputs import read_output

logger = logging.getLogger(__name__)

PROGRESS_INTERVAL = 3.0

TERMINAL_STATES = {
    "COMPLETE",
    "FAILED",
    "CANCELLED",
}

STAGE_LABELS = {
    "queued": "Waiting to start",
    "starting": "Preparing backtest",
    "historical": "Loading historical candles",
    "historical_ready": "Historical data ready",
    "replay": "Running historical replay",
    "aggregate_acquisition": "Loading verified AggTrades",
    "analytics": "Calculating analytics",
    "publishing": "Generating reports and charts",
    "complete": "Backtest complete",
    "cancelled": "Backtest cancelled",
    "failed": "Backtest failed",
}


def format_elapsed(seconds):
    seconds = max(0, int(seconds))

    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    if hours:
        return f"{hours}h {minutes:02d}m {seconds:02d}s"

    if minutes:
        return f"{minutes}m {seconds:02d}s"

    return f"{seconds}s"


from .replay_display import replay_display, telegram_bar


def progress_text(request, snapshot):
    provider = request.provider.upper()

    market = (
        request.market.upper()
        if request.provider == "binance"
        else request.price_side.upper()
    )

    stage = STAGE_LABELS.get(
        snapshot.stage,
        "Processing historical data",
    )

    if snapshot.status == "CANCELLING":
        stage = "Cancellation requested — waiting for worker"

    elif snapshot.status == "PUBLISHING":
        stage = "Generating and saving results"

    elif snapshot.status == "COMPLETE":
        stage = "Backtest complete"

    elif snapshot.status == "FAILED":
        stage = "Backtest failed"

    elif snapshot.status == "CANCELLED":
        stage = "Backtest cancelled"

    replay = replay_display(snapshot)
    details = []

    if replay is not None:
        stage, pct, lines = replay

        if pct is not None:
            details.extend(["", telegram_bar(pct)])

        details.extend(lines)

    return "\n".join([
        "📊 GoldenFib Backtest",
        "",
        f"{request.symbol} · {provider} {market}",
        f"Direction: {request.side.upper()}",
        f"Percentage: {request.percentage}",
        "",
        f"Status: {stage}",
        *details,
        f"Elapsed: {format_elapsed(snapshot.elapsed_seconds)}",
    ])


def progress_keyboard(snapshot):
    if snapshot.status not in {"QUEUED", "RUNNING"}:
        return None

    callback = f"backtest:cancel:{snapshot.job_id}"

    if len(callback.encode("utf-8")) > 64:
        raise ValueError("Invalid backtest callback length")

    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "Cancel backtest",
                callback_data=callback,
            )
        ]
    ])


def split_report(text, limit=3500):
    """Split plain text conservatively for Telegram messages."""

    if type(limit) is not int or not 1 <= limit <= 3500:
        raise ValueError("Invalid message limit")

    # Count UTF-16 code units conservatively, including emoji.
    def units(value):
        return len(value.encode("utf-16-le")) // 2

    chunks = []
    current = ""

    for line in text.splitlines(keepends=True):
        if current and units(current + line) > limit:
            chunks.append(current)
            current = ""

        if units(line) <= limit:
            current += line
            continue

        for character in line:
            if current and units(current + character) > limit:
                chunks.append(current)
                current = ""

            current += character

    if current:
        chunks.append(current)

    return chunks


async def _edit_progress(
    bot,
    chat_id,
    message_id,
    request,
    snapshot,
):
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=progress_text(request, snapshot),
            reply_markup=progress_keyboard(snapshot),
            parse_mode=None,
        )

        return True

    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return True

        logger.warning("Backtest progress edit rejected")

    except TelegramError:
        logger.warning("Backtest progress edit failed")

    return False


async def deliver_result(
    bot,
    chat_id,
    snapshot,
    *,
    reader=None,
):
    """Deliver only a completed, owner-validated job snapshot."""

    if snapshot.status != "COMPLETE":
        raise ValueError("Backtest is not complete")

    if not snapshot.result_id:
        raise ValueError("Missing result identifier")

    if reader is None:
        reader = read_output

    filenames = tuple(snapshot.filenames)

    allowed = {
        "report.txt",
        "buy.jpg",
        "sell.jpg",
    }

    if (
        "report.txt" not in filenames
        or len(filenames) != len(set(filenames))
        or not set(filenames).issubset(allowed)
    ):
        raise ValueError("Unexpected result artifacts")

    failures = []

    async def send(label, method, **kwargs):
        try:
            await method(chat_id=chat_id, **kwargs)
            return True

        except TelegramError:
            failures.append(label)
            logger.warning(
                "Backtest artifact delivery failed: %s",
                label,
            )
            return False

    report = await asyncio.to_thread(
        reader,
        snapshot.result_id,
        "report.txt",
    )

    for chunk in split_report(report.decode("utf-8")):
        await send(
            "report message",
            bot.send_message,
            text=chunk,
            parse_mode=None,
        )

    for filename in ("buy.jpg", "sell.jpg"):
        if filename not in filenames:
            continue

        content = await asyncio.to_thread(
            reader,
            snapshot.result_id,
            filename,
        )

        side = filename.split(".")[0].upper()

        photo = io.BytesIO(content)
        photo.name = filename

        await send(
            f"{side} chart preview",
            bot.send_photo,
            photo=photo,
            caption=f"GoldenFib · {side}",
            parse_mode=None,
        )

        document = io.BytesIO(content)
        document.name = filename

        await send(
            f"{side} original chart",
            bot.send_document,
            document=document,
            filename=filename,
            caption=f"{side} · Original resolution",
            parse_mode=None,
        )

    document = io.BytesIO(report)
    document.name = "report.txt"

    await send(
        "complete report",
        bot.send_document,
        document=document,
        filename="report.txt",
        caption="Complete GoldenFib report",
        parse_mode=None,
    )

    return tuple(failures)


async def monitor_job(
    bot,
    chat_id,
    message_id,
    jobs,
    owner,
    job_id,
    request,
    *,
    interval=PROGRESS_INTERVAL,
):
    """Monitor an existing job without blocking bot routing."""

    if interval <= 0:
        raise ValueError("Invalid progress interval")

    last_display = None

    while True:
        snapshot = jobs.snapshot(owner, job_id)

        display = (
            progress_text(request, snapshot),
            snapshot.status,
        )

        if display != last_display:
            if await _edit_progress(
                bot,
                chat_id,
                message_id,
                request,
                snapshot,
            ):
                last_display = display

        if snapshot.status in TERMINAL_STATES:
            break

        await asyncio.sleep(interval)

    # Wait for actual worker termination, not merely terminal status.
    snapshot = await jobs.wait(owner, job_id)

    if snapshot.status == "COMPLETE":
        try:
            failures = await deliver_result(
                bot,
                chat_id,
                snapshot,
            )

        except Exception:
            logger.exception(
                "Backtest result delivery failed"
            )
            failures = ("result delivery",)

        if failures:
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=(
                        "Backtest completed and results were saved, "
                        "but some Telegram attachments could not "
                        "be delivered."
                    ),
                    parse_mode=None,
                )

            except TelegramError:
                logger.warning(
                    "Backtest delivery warning failed"
                )

    return snapshot
