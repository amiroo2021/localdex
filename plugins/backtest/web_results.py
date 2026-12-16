"""Server-rendered historical job progress and results."""

from __future__ import annotations

import html
import re

from urllib.parse import quote


TERMINAL_STATES = frozenset({
    "COMPLETE",
    "FAILED",
    "CANCELLED",
})

ARTIFACT_TYPES = {
    "report.txt": "text/plain; charset=utf-8",
    "buy.jpg": "image/jpeg",
    "sell.jpg": "image/jpeg",
}

STAGE_LABELS = {
    "queued": "Waiting to start",
    "starting": "Preparing backtest",
    "historical": "Loading historical candles",
    "historical_ready": "Historical data ready",
    "replay": "Running historical replay",
    "aggregate_acquisition": "Loading verified AggTrades",
    "analytics": "Calculating ladder analytics",
    "publishing": "Generating reports and charts",
    "complete": "Backtest complete",
    "cancelled": "Backtest cancelled",
    "failed": "Backtest failed",
}


def esc(value):
    return html.escape(str(value), quote=True)


def validate_job_id(job_id):
    if not isinstance(job_id, str):
        raise ValueError("Invalid job identifier")

    if not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise ValueError("Invalid job identifier")

    return job_id


def job_url(job_id):
    return "/backtest/job?id=" + validate_job_id(job_id)


def artifact_url(job_id, filename, *, download=False):
    validate_job_id(job_id)

    if filename not in ARTIFACT_TYPES:
        raise ValueError("Invalid artifact")

    url = (
        "/backtest/artifact?id="
        + job_id
        + "&file="
        + quote(filename, safe="")
    )

    if download:
        url += "&download=1"

    return url


def elapsed_text(seconds):
    seconds = max(0, int(seconds))

    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    if hours:
        return f"{hours}h {minutes:02d}m {seconds:02d}s"

    if minutes:
        return f"{minutes}m {seconds:02d}s"

    return f"{seconds}s"


def refresh_seconds(snapshot):
    if snapshot.status in TERMINAL_STATES:
        return None

    return 3


def _status_label(snapshot):
    labels = {
        "CANCELLING": "Cancellation requested",
        "PUBLISHING": "Saving reports and charts",
        "COMPLETE": "Backtest complete",
        "FAILED": "Backtest failed",
        "CANCELLED": "Backtest cancelled",
    }

    return labels.get(
        snapshot.status,
        STAGE_LABELS.get(
            snapshot.stage,
            "Processing historical data",
        ),
    )


from .replay_display import replay_display


def progress_content(snapshot, csrf):
    job_id = validate_job_id(snapshot.job_id)

    replay = replay_display(snapshot)
    stage = replay[0] if replay else _status_label(snapshot)

    parts = [
        '<h2>GoldenFib Backtest</h2>',
        '<section class="card">',
        '<h3>' + esc(stage) + '</h3>',
        '<p>Status: ' + esc(snapshot.status) + '</p>',
        '<p>Elapsed: '
        + esc(elapsed_text(snapshot.elapsed_seconds))
        + '</p>',
    ]

    if replay is not None:
        _, pct, lines = replay

        if pct is not None:
            parts.append(
                '<progress max="100" value="'
                + esc(f"{pct:.3f}")
                + '"></progress> '
                + esc(f"{pct:.1f}%")
            )

        for line in lines:
            parts.append('<p>' + esc(line) + '</p>')

    else:
        # Only display actual, recognized progress counters.
        # Do not invent percentages.
        for key, label in (
            ("completed", "Completed"),
            ("total", "Total"),
            ("candles", "Candles"),
            ("pages", "Pages"),
            ("requests", "Requests"),
        ):
            value = snapshot.progress.get(key)

            if type(value) is int and value >= 0:
                parts.append(
                    '<p>' + label + ': '
                    + esc(value) + '</p>'
                )

    if snapshot.status in {"QUEUED", "RUNNING"}:
        parts.extend([
            '<form method="post" action="/backtest/cancel">',
            '<input type="hidden" name="csrf" value="'
            + esc(csrf) + '">',
            '<input type="hidden" name="id" value="'
            + job_id + '">',
            '<button type="submit">Cancel backtest</button>',
            '</form>',
        ])

    elif snapshot.status == "CANCELLING":
        parts.append(
            '<p>Waiting for the historical worker '
            'to stop safely.</p>'
        )

    elif snapshot.status == "PUBLISHING":
        parts.append(
            '<p>Final result publication is in progress.</p>'
        )

    elif snapshot.status == "FAILED":
        parts.append(
            '<p class="error">Backtest execution failed. '
            'Please review the request and server logs.</p>'
        )

    if snapshot.status not in TERMINAL_STATES:
        parts.append(
            '<p class="muted">Automatically refreshes '
            'every three seconds.</p>'
        )

        parts.append(
            '<p><a href="' + esc(job_url(job_id))
            + '">Refresh now</a></p>'
        )

    else:
        parts.append(
            '<p><a href="/backtest">New backtest</a></p>'
        )

    parts.append('</section>')

    return "".join(parts)


def result_content(snapshot, report):
    if snapshot.status != "COMPLETE":
        raise ValueError("Backtest is not complete")

    if not snapshot.result_id:
        raise ValueError("Missing result identifier")

    job_id = validate_job_id(snapshot.job_id)

    filenames = tuple(snapshot.filenames)

    if (
        "report.txt" not in filenames
        or len(filenames) != len(set(filenames))
        or not set(filenames).issubset(ARTIFACT_TYPES)
    ):
        raise ValueError("Unexpected result artifacts")

    if not isinstance(report, str):
        raise ValueError("Invalid report")

    parts = [
        '<h2>GoldenFib Backtest Results</h2>',
        '<p>Completed in '
        + esc(elapsed_text(snapshot.elapsed_seconds))
        + '</p>',
        '<p><a href="/backtest">New backtest</a></p>',
    ]

    for filename in ("buy.jpg", "sell.jpg"):
        if filename not in filenames:
            continue

        side = filename.split(".")[0].upper()

        image_url = esc(
            artifact_url(job_id, filename)
        )

        download_url = esc(
            artifact_url(
                job_id, filename, download=True
            )
        )

        parts.extend([
            '<section class="card">',
            '<h3>' + side + ' ladder</h3>',
            '<a href="' + image_url + '">',
            '<img src="' + image_url
            + '" alt="GoldenFib ' + side
            + ' ladder chart" width="100%" loading="lazy">',
            '</a>',
            '<p><a href="' + download_url
            + '">Download original-resolution '
            + side + ' chart</a></p>',
            '</section>',
        ])

    parts.extend([
        '<section class="card">',
        '<h3>Complete report</h3>',
        '<p><a href="'
        + esc(artifact_url(
            job_id, "report.txt", download=True
        ))
        + '">Download text report</a></p>',
        '<pre>' + esc(report) + '</pre>',
        '</section>',
    ])

    return "".join(parts)


def read_job_artifact(
    jobs,
    owner,
    job_id,
    filename,
    *,
    reader=None,
):
    """Authorize through the owning job before reading bytes."""

    validate_job_id(job_id)

    if filename not in ARTIFACT_TYPES:
        raise ValueError("Invalid artifact")

    snapshot = jobs.snapshot(owner, job_id)

    if (
        snapshot.status != "COMPLETE"
        or not snapshot.result_id
        or filename not in snapshot.filenames
    ):
        raise KeyError("Artifact unavailable")

    if reader is None:
        from .outputs import read_output
        reader = read_output

    content = reader(
        snapshot.result_id,
        filename,
    )

    if not isinstance(content, bytes):
        raise ValueError("Invalid artifact content")

    return content, ARTIFACT_TYPES[filename]
