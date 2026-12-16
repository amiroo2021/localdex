"""Authenticated WebTrade historical backtest endpoints."""

from __future__ import annotations

import hashlib
import hmac
import logging

from urllib.parse import parse_qs, urlsplit

from .jobs import JobBusy
from .limits import BacktestLimitError
from .web import form_content, parse_request
from .web_results import (
    job_url,
    progress_content,
    read_job_artifact,
    refresh_seconds,
    result_content,
    validate_job_id,
)


LOG = logging.getLogger(__name__)

GET_PATHS = frozenset({
    "/backtest",
    "/backtest/job",
    "/backtest/artifact",
})

POST_PATHS = frozenset({
    "/backtest/start",
    "/backtest/cancel",
})


def _owner(token):
    return hashlib.sha256(
        token.encode("utf-8")
    ).hexdigest()


def _query(handler):
    query = urlsplit(handler.path).query

    if len(query) > 512:
        raise ValueError("Invalid query")

    values = parse_qs(
        query,
        keep_blank_values=True,
        strict_parsing=True,
        max_num_fields=3,
        errors="strict",
    )

    if any(len(items) != 1 for items in values.values()):
        raise ValueError("Duplicate query fields")

    return {
        key: items[0]
        for key, items in values.items()
    }


def _session(handler):
    token = handler._token()
    session = handler.server.auth.get(token)

    if session is None or not session.authenticated:
        return None, None

    return _owner(token), session


def _page(handler, status, session, content, *,
          page, header, refresh=None, images=False):

    body = page(
        '<section class="panel">'
        + header(session)
        + '<p><a href="/">Home</a> | '
          '<a href="/backtest">Backtest</a></p>'
        + content
        + '</section>'
    )

    handler._respond(
        status,
        body,
        refresh=refresh,
        allow_images=images,
    )


def handle_get(handler, *, page, header):
    path = urlsplit(handler.path).path

    if path not in GET_PATHS:
        return False

    owner, session = _session(handler)

    if session is None:
        handler._redirect("/login")
        return True

    def render(status, content, **kwargs):
        _page(
            handler, status, session, content,
            page=page, header=header, **kwargs,
        )

    try:
        query = _query(handler)

        if path == "/backtest":
            if query:
                raise ValueError("Unexpected query")

            render(200, form_content(session.csrf))
            return True

        jobs = handler.server.backtest_jobs

        if path == "/backtest/job":
            if set(query) != {"id"}:
                raise ValueError("Invalid job query")

            job_id = validate_job_id(query["id"])
            snapshot = jobs.snapshot(owner, job_id)

            if snapshot.status == "COMPLETE":
                report, _ = read_job_artifact(
                    jobs, owner, job_id, "report.txt"
                )

                render(
                    200,
                    result_content(
                        snapshot, report.decode("utf-8")
                    ),
                    images=True,
                )
            else:
                render(
                    200,
                    progress_content(
                        snapshot, session.csrf
                    ),
                    refresh=refresh_seconds(snapshot),
                )

            return True

        if set(query) not in (
            {"id", "file"},
            {"id", "file", "download"},
        ):
            raise ValueError("Invalid artifact query")

        if query.get("download", "0") not in {"0", "1"}:
            raise ValueError("Invalid download option")

        filename = query["file"]

        content, mime = read_job_artifact(
            jobs,
            owner,
            query["id"],
            filename,
        )

        handler._respond(
            200,
            content,
            content_type=mime,
            download_name=(
                filename
                if query.get("download") == "1"
                else None
            ),
        )

    except (KeyError, FileNotFoundError):
        render(404, "<h2>Backtest result unavailable</h2>")

    except ValueError:
        render(400, "<h2>Invalid backtest request</h2>")

    except Exception:
        LOG.exception("Web backtest GET failed")
        render(503, "<h2>Backtest service unavailable</h2>")

    return True


def handle_post(handler, *, page, header):
    path = urlsplit(handler.path).path

    if path not in POST_PATHS:
        return False

    owner, session = _session(handler)

    if session is None:
        handler._respond(
            403, page("<h2>Access denied</h2>")
        )
        return True

    def render(status, content):
        _page(
            handler, status, session, content,
            page=page, header=header,
        )

    try:
        if _query(handler):
            raise ValueError("Unexpected query")

        form = handler._form()

    except (ValueError, UnicodeError, OSError):
        render(400, "<h2>Invalid request</h2>")
        return True

    if not hmac.compare_digest(
        form.get("csrf", "").encode("utf-8"),
        session.csrf.encode("utf-8"),
    ):
        handler._respond(
            403, page("<h2>Access denied</h2>")
        )
        return True

    jobs = handler.server.backtest_jobs

    if path == "/backtest/start":
        try:
            request = parse_request(form)

        except BacktestLimitError as exc:
            render(
                400,
                form_content(
                    session.csrf,
                    values=form,
                    error=str(exc),
                ),
            )
            return True

        except ValueError:
            render(
                400,
                form_content(
                    session.csrf,
                    values=form,
                    error="Invalid backtest parameters.",
                ),
            )
            return True

        try:
            job_id = jobs.start(owner, request)

        except JobBusy:
            render(
                409,
                form_content(
                    session.csrf,
                    values=form,
                    error="A backtest is already running.",
                ),
            )
            return True

        except Exception:
            LOG.exception("Web backtest startup failed")
            render(
                503,
                "<h2>Backtest service unavailable</h2>",
            )
            return True

        handler._redirect(job_url(job_id))
        return True

    try:
        if set(form) != {"csrf", "id"}:
            raise ValueError("Invalid cancellation")

        job_id = validate_job_id(form["id"])
        jobs.cancel(owner, job_id)

        handler._redirect(job_url(job_id))

    except KeyError:
        render(404, "<h2>Backtest unavailable</h2>")

    except ValueError:
        render(400, "<h2>Invalid cancellation</h2>")

    except Exception:
        LOG.exception("Web backtest cancellation failed")
        render(503, "<h2>Backtest service unavailable</h2>")

    return True
