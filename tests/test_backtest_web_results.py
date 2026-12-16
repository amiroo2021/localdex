from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from plugins.backtest.web_results import (
    artifact_url,
    elapsed_text,
    job_url,
    progress_content,
    read_job_artifact,
    refresh_seconds,
    result_content,
    validate_job_id,
)


JOB = "a" * 32
RESULT = "b" * 32


def snapshot(status="RUNNING", **changes):
    values = {
        "job_id": JOB,
        "status": status,
        "stage": "replay",
        "elapsed_seconds": 65,
        "progress": {
            "completed": 100,
            "total": 200,
        },
        "result_id": (
            RESULT if status == "COMPLETE" else None
        ),
        "filenames": (
            "report.txt", "buy.jpg", "sell.jpg"
        ),
        "error": None,
    }

    values.update(changes)
    return SimpleNamespace(**values)


def test_progress():
    body = progress_content(
        snapshot(), "synthetic-csrf"
    )

    assert "Running historical replay" in body
    assert "1m 05s" in body
    assert "Completed: 100" in body
    assert "Total: 200" in body
    assert 'action="/backtest/cancel"' in body
    assert JOB in body
    assert "synthetic-csrf" in body
    assert refresh_seconds(snapshot()) == 3


@pytest.mark.parametrize("status", [
    "CANCELLING",
    "PUBLISHING",
    "COMPLETE",
    "FAILED",
    "CANCELLED",
])
def test_no_cancel_after_boundary(status):
    body = progress_content(
        snapshot(status), "csrf"
    )

    assert 'action="/backtest/cancel"' not in body


@pytest.mark.parametrize("status", [
    "COMPLETE", "FAILED", "CANCELLED",
])
def test_terminal_refresh_stops(status):
    assert refresh_seconds(snapshot(status)) is None


@pytest.mark.parametrize("status", [
    "QUEUED", "RUNNING",
    "CANCELLING", "PUBLISHING",
])
def test_active_refresh(status):
    assert refresh_seconds(snapshot(status)) == 3


def test_progress_escaping():
    body = progress_content(
        snapshot(
            progress={
                "completed": "<script>",
                "total": -1,
                "requests": 5,
            },
        ),
        '"><script>',
    )

    assert "<script>" not in body
    assert "&lt;script&gt;" in body
    assert "Completed:" not in body
    assert "Total:" not in body
    assert "Requests: 5" in body


def test_complete_results():
    body = result_content(
        snapshot("COMPLETE"),
        "BTCUSDT BUY SELL",
    )

    assert "GoldenFib Backtest Results" in body
    assert "BUY ladder" in body
    assert "SELL ladder" in body
    assert "BTCUSDT BUY SELL" in body
    assert body.count("<img ") == 2
    assert body.count("download=1") == 3
    assert RESULT not in body


def test_single_side():
    body = result_content(
        snapshot(
            "COMPLETE",
            filenames=("report.txt", "buy.jpg"),
        ),
        "BUY only",
    )

    assert "BUY ladder" in body
    assert "SELL ladder" not in body


def test_report_escaping():
    body = result_content(
        snapshot("COMPLETE"),
        "<script>alert(1)</script>",
    )

    assert "<script>" not in body
    assert "&lt;script&gt;" in body


def test_incomplete_results_rejected():
    with pytest.raises(ValueError):
        result_content(snapshot(), "report")


@pytest.mark.parametrize("filenames", [
    ("buy.jpg",),
    ("report.txt", "../.env"),
    ("report.txt", "report.txt"),
])
def test_invalid_artifacts(filenames):
    with pytest.raises(ValueError):
        result_content(
            snapshot("COMPLETE", filenames=filenames),
            "report",
        )


@pytest.mark.parametrize("value", [
    "",
    "../secret",
    "A" * 32,
    "a" * 31,
    "a" * 33,
    None,
    "<script>",
])
def test_invalid_job_id(value):
    with pytest.raises(ValueError):
        validate_job_id(value)


def test_job_urls():
    assert job_url(JOB) == (
        "/backtest/job?id=" + JOB
    )

    assert artifact_url(
        JOB, "buy.jpg", download=True
    ).endswith("&file=buy.jpg&download=1")


def test_artifact_ownership():
    jobs = Mock()
    jobs.snapshot.side_effect = KeyError("Unknown job")

    reader = Mock()

    with pytest.raises(KeyError):
        read_job_artifact(
            jobs,
            "other-owner",
            JOB,
            "buy.jpg",
            reader=reader,
        )

    reader.assert_not_called()


def test_authorized_artifact():
    jobs = Mock()
    jobs.snapshot.return_value = snapshot("COMPLETE")

    reader = Mock(return_value=b"chart")

    content, mime = read_job_artifact(
        jobs,
        "owner",
        JOB,
        "buy.jpg",
        reader=reader,
    )

    assert content == b"chart"
    assert mime == "image/jpeg"

    jobs.snapshot.assert_called_once_with(
        "owner", JOB
    )

    reader.assert_called_once_with(
        RESULT, "buy.jpg"
    )


def test_unfinished_artifact_rejected():
    jobs = Mock()
    jobs.snapshot.return_value = snapshot()

    reader = Mock()

    with pytest.raises(KeyError):
        read_job_artifact(
            jobs,
            "owner",
            JOB,
            "buy.jpg",
            reader=reader,
        )

    reader.assert_not_called()


def test_unknown_artifact_rejected():
    jobs = Mock()
    reader = Mock()

    with pytest.raises(ValueError):
        read_job_artifact(
            jobs,
            "owner",
            JOB,
            "../.env",
            reader=reader,
        )

    jobs.snapshot.assert_not_called()
    reader.assert_not_called()


def test_missing_artifact_rejected():
    jobs = Mock()

    jobs.snapshot.return_value = snapshot(
        "COMPLETE",
        filenames=("report.txt", "buy.jpg"),
    )

    reader = Mock()

    with pytest.raises(KeyError):
        read_job_artifact(
            jobs,
            "owner",
            JOB,
            "sell.jpg",
            reader=reader,
        )

    reader.assert_not_called()


def test_elapsed():
    assert elapsed_text(0) == "0s"
    assert elapsed_text(65) == "1m 05s"
    assert elapsed_text(3661) == "1h 01m 01s"
