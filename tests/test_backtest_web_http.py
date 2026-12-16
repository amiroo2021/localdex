import http.client
import os
import time

import pytest

from test_webtrade_http import (
    server,
    request,
    authenticate,
    csrf_from,
)


def form(csrf, **changes):
    values = {
        "csrf": csrf,
        "provider": "binance",
        "market": "spot",
        "price_side": "bid",
        "symbol": "BTCUSDT",
        "side": "BOTH",
        "percentage": "0.001",
        "start_date": "2025-01-01",
        "end_date": "2025-01-01",
        "aggressor_source": "aggtrade",
    }

    values.update(changes)
    return values


def get_csrf(server, cookie):
    status, headers, body = request(
        server, "GET", "/backtest",
        cookie=cookie,
    )

    assert status == 200
    assert "GoldenFib Backtest" in body

    return csrf_from(body)


def binary_get(server, path, cookie):
    connection = http.client.HTTPConnection(
        "127.0.0.1",
        server.server_address[1],
        timeout=5,
    )

    try:
        connection.request(
            "GET", path,
            headers={"Cookie": cookie},
        )

        response = connection.getresponse()

        return (
            response.status,
            {
                key.lower(): value
                for key, value in response.getheaders()
            },
            response.read(),
        )
    finally:
        connection.close()


@pytest.mark.parametrize("path", [
    "/backtest",
    "/backtest/job?id=" + "a" * 32,
    "/backtest/artifact?id=" + "a" * 32
    + "&file=buy.jpg",
])
def test_authentication_required(server, path):
    status, headers, _ = request(
        server, "GET", path
    )

    assert status == 303
    assert headers["location"] == "/login"


@pytest.mark.parametrize("path", [
    "/backtest/start",
    "/backtest/cancel",
])
def test_anonymous_post_denied(server, path):
    status, _, _ = request(
        server, "POST", path,
        form={"csrf": "invalid"},
    )

    assert status == 403
    assert not server.backtest_jobs.is_busy()


def test_csrf_and_invalid_input(server):
    cookie = authenticate(server)
    csrf = get_csrf(server, cookie)

    status, _, _ = request(
        server, "POST", "/backtest/start",
        cookie=cookie,
        form=form("wrong-csrf"),
    )

    assert status == 403

    status, _, _ = request(
        server, "POST", "/backtest/start",
        cookie=cookie,
        form=form(csrf, percentage="NaN"),
    )

    assert status == 400
    assert not server.backtest_jobs.is_busy()


def test_invalid_queries(server):
    cookie = authenticate(server)

    for path in (
        "/backtest/job",
        "/backtest/job?id=../secret",
        "/backtest/job?id=a&id=b",
        "/backtest/artifact?id=" + "a" * 32
        + "&file=../.env",
    ):
        status, _, _ = request(
            server, "GET", path,
            cookie=cookie,
        )

        assert status == 400


@pytest.mark.skipif(
    os.environ.get("LOCALDEX_AUTHENTIC_BACKTEST_TEST") != "1",
    reason="Requires explicitly provisioned authentic historical caches",
)
def test_authentic_cached_backtest(server):
    cookie = authenticate(server)
    csrf = get_csrf(server, cookie)

    other = authenticate(server)
    other_csrf = get_csrf(server, other)

    status, headers, _ = request(
        server, "POST", "/backtest/start",
        cookie=cookie,
        form=form(csrf),
    )

    assert status == 303

    location = headers["location"]

    assert location.startswith("/backtest/job?id=")

    job_id = location.split("=", 1)[1]
    assert len(job_id) == 32

    # Another authenticated session cannot access this job.
    status, _, _ = request(
        server, "GET", location,
        cookie=other,
    )
    assert status == 404

    status, _, _ = request(
        server, "POST", "/backtest/cancel",
        cookie=other,
        form={
            "csrf": other_csrf,
            "id": job_id,
        },
    )
    assert status == 404

    deadline = time.monotonic() + 30
    progress_seen = False

    while time.monotonic() < deadline:
        status, headers, body = request(
            server, "GET", location,
            cookie=cookie,
        )

        assert status == 200

        if "GoldenFib Backtest Results" in body:
            break

        assert "Backtest execution failed" not in body

        assert headers.get("refresh") == "3"
        progress_seen = True

        time.sleep(0.05)

    else:
        pytest.fail("Historical job did not complete")

    assert "BUY ladder" in body
    assert "SELL ladder" in body
    assert "BTCUSDT" in body
    assert "img-src 'self'" in headers[
        "content-security-policy"
    ]
    assert "refresh" not in headers

    print("Progress page observed:", progress_seen)

    for filename in (
        "buy.jpg", "sell.jpg", "report.txt"
    ):
        path = (
            "/backtest/artifact?id="
            + job_id + "&file=" + filename
        )

        status, headers, content = binary_get(
            server, path, cookie
        )

        assert status == 200
        assert content
        assert headers["cache-control"] == "no-store"
        assert headers["x-content-type-options"] == "nosniff"
        assert int(headers["content-length"]) == len(content)

        if filename.endswith(".jpg"):
            assert headers["content-type"] == "image/jpeg"
            assert content.startswith(b"\xff\xd8")
            assert content.endswith(b"\xff\xd9")
        else:
            assert "BTCUSDT" in content.decode("utf-8")

        status, headers, downloaded = binary_get(
            server, path + "&download=1", cookie
        )

        assert status == 200
        assert downloaded == content
        assert headers["content-disposition"] == (
            'attachment; filename="' + filename + '"'
        )

        status, _, _ = binary_get(
            server, path, other
        )

        assert status == 404

        print("Verified:", filename, len(content), "bytes")

    assert not server.desks["/futures"].mock_calls
    assert not server.desks["/spot"].mock_calls

    status, _, _ = request(
        server, "POST", "/logout",
        cookie=cookie,
        form={"csrf": csrf},
    )

    assert status == 303

    status, _, _ = request(
        server, "GET", location,
        cookie=cookie,
    )

    assert status == 303
