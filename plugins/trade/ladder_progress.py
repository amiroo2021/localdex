"""Transport-independent, observational ladder progress events."""

from typing import Any
import logging

logger = logging.getLogger(__name__)


def emit_progress(callback: Any, **payload: Any) -> None:
    """Emit a progress frame without affecting order execution."""
    if not callable(callback):
        return

    try:
        callback(dict(payload))
    except Exception:
        logger.debug(
            "Ladder progress callback failed",
            exc_info=True,
        )


def render_progress(frame: dict) -> str:
    """Render acknowledged orders, not assumed successful orders."""
    total = max(0, int(frame.get("total") or 0))
    placed = max(0, int(frame.get("placed") or 0))
    pct = min(100.0, placed * 100.0 / total) if total else 0.0
    filled = min(10, int(pct / 10))
    bar = "[" + "█" * filled + "░" * (10 - filled) + "]"

    status = str(frame.get("status") or "submitting")
    label = (
        "Verifying ladder"
        if status == "verifying"
        else "Submitting ladder"
    )

    lines = [
        f"⏳ {label}…",
        f"{bar} {pct:.1f}%",
        f"Acknowledged: {placed}/{total} orders",
    ]

    omitted = int(frame.get("omitted") or 0)
    if omitted:
        lines.append(f"Omitted: {omitted}")

    if frame.get("confirmed_volume") is not None:
        lines.append(
            f"Acknowledged volume: {frame['confirmed_volume']}"
        )

    if status == "verifying":
        lines.append("Exchange verification in progress.")

    return "\n".join(lines)


async def observe_telegram_ladder(
    query, execute, attach, detach, *,
    renderer=render_progress,
):
    """Observe a synchronous ladder without changing its execution."""
    import asyncio
    from threading import Lock

    lock = Lock()
    latest = None
    last_text = None
    stopped = asyncio.Event()

    def observer(frame):
        nonlocal latest
        try:
            if not lock.acquire(blocking=False):
                return
            try:
                latest = dict(frame)
            finally:
                lock.release()
        except Exception:
            pass

    async def pump():
        nonlocal last_text

        while not stopped.is_set():
            try:
                await asyncio.wait_for(
                    stopped.wait(), timeout=1.5
                )
                break
            except asyncio.TimeoutError:
                pass

            with lock:
                frame = (
                    dict(latest)
                    if latest is not None
                    else None
                )

            if frame is None:
                continue

            try:
                text = renderer(frame)

                if text == last_text:
                    continue

                await asyncio.wait_for(
                    query.edit_message_text(
                        text=text,
                        reply_markup=None,
                    ),
                    timeout=5,
                )

                last_text = text
            except Exception:
                pass

    pump_task = None

    try:
        attach(observer)
        pump_task = asyncio.create_task(pump())
    except Exception:
        # Observer setup must not prevent execution.
        pass

    worker = asyncio.create_task(
        asyncio.to_thread(execute)
    )

    try:
        return await asyncio.shield(worker)

    except asyncio.CancelledError:
        await asyncio.shield(worker)
        raise

    finally:
        stopped.set()

        try:
            if pump_task is not None:
                pump_task.cancel()
                try:
                    await pump_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
        finally:
            try:
                detach(observer)
            except Exception:
                pass
