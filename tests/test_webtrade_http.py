"""Real HTTP integration tests using isolated loopback sockets."""

import http.client
import re
import threading

from http.cookies import SimpleCookie
from urllib.parse import urlencode

import pytest

import webtrade as W


PASSWORD = "synthetic-test-password"
HINT = "Synthetic <hint> & example"


@pytest.fixture
def server():
    config = W.WebConfig(
        password=PASSWORD,
        hint=HINT,
        host="127.0.0.1",
    )

    instance = W.WebTradeServer(
        ("127.0.0.1", 0), config
    )

    worker = threading.Thread(
        target=instance.serve_forever,
        kwargs={"poll_interval": 0.02},
        daemon=True,
    )
    worker.start()

    try:
        yield instance
    finally:
        instance.shutdown()
        instance.server_close()
        worker.join(timeout=3)
        assert not worker.is_alive()


def request(
    server, method, path,
    *, cookie=None, form=None,
    body=None, headers=None,
):
    request_headers = dict(headers or {})

    if cookie:
        request_headers["Cookie"] = cookie

    if form is not None:
        body = urlencode(form)
        request_headers["Content-Type"] = (
            "application/x-www-form-urlencoded"
        )

    connection = http.client.HTTPConnection(
        "127.0.0.1",
        server.server_address[1],
        timeout=3,
    )

    try:
        connection.request(
            method, path,
            body=body,
            headers=request_headers,
        )

        response = connection.getresponse()

        return (
            response.status,
            {
                key.lower(): value
                for key, value in response.getheaders()
            },
            response.read().decode("utf-8"),
        )
    finally:
        connection.close()


def cookie_from(headers):
    cookies = SimpleCookie()
    cookies.load(headers["set-cookie"])

    return (
        W.COOKIE_NAME + "="
        + cookies[W.COOKIE_NAME].value
    )


def token_from(cookie):
    return cookie.split("=", 1)[1]


def csrf_from(body):
    match = re.search(
        r'name="csrf" value="([^"]+)"',
        body,
    )
    assert match is not None
    return match.group(1)


def login_form(server):
    status, headers, body = request(
        server, "GET", "/login"
    )

    assert status == 200

    return cookie_from(headers), csrf_from(body)


def authenticate(server):
    anonymous, csrf = login_form(server)

    status, headers, body = request(
        server, "POST", "/login",
        cookie=anonymous,
        form={
            "password": PASSWORD,
            "csrf": csrf,
        },
    )

    assert status == 303
    assert headers["location"] == "/"

    authenticated = cookie_from(headers)

    assert authenticated != anonymous

    return authenticated


@pytest.mark.parametrize(
    "path",
    ["/", "/futures", "/spot", "/backtest"],
)
def test_protected_routes(server, path):
    status, headers, body = request(
        server, "GET", path
    )

    assert status == 303
    assert headers["location"] == "/login"
    assert PASSWORD not in body


def test_login_page(server):
    status, headers, body = request(
        server, "GET", "/login"
    )

    assert status == 200
    assert "<title>WebTrade</title>" in body
    assert 'type="password"' in body
    assert "Password hint" in body
    assert "Synthetic &lt;hint&gt; &amp; example" in body
    assert PASSWORD not in body
    assert "LocalDex WebTrade" not in body

    assert "httponly" in headers["set-cookie"].lower()
    assert "samesite=strict" in headers["set-cookie"].lower()


def test_successful_login_and_home(server):
    cookie = authenticate(server)

    status, headers, body = request(
        server, "GET", "/",
        cookie=cookie,
    )

    assert status == 200
    assert "Trade Futures" in body
    assert "Trade Spot" in body
    assert "Backtest" in body
    assert "Logout" in body
    assert PASSWORD not in body
    assert HINT not in body


@pytest.mark.parametrize(
    "path,title",
    [
        ("/futures", "Trade Futures"),
        ("/spot", "Trade Spot"),
        ("/backtest", "Backtest"),
    ],
)
def test_authenticated_navigation(server, path, title):
    cookie = authenticate(server)

    status, headers, body = request(
        server, "GET", path,
        cookie=cookie,
    )

    assert status == 200
    assert title in body
    assert "Home" in body
    assert "not yet available" in body
    assert PASSWORD not in body


def test_authenticated_login_redirect(server):
    cookie = authenticate(server)

    status, headers, _ = request(
        server, "GET", "/login",
        cookie=cookie,
    )

    assert status == 303
    assert headers["location"] == "/"


def test_anonymous_cookie_cannot_access_home(server):
    cookie, _ = login_form(server)

    status, headers, _ = request(
        server, "GET", "/",
        cookie=cookie,
    )

    assert status == 303
    assert headers["location"] == "/login"


def test_session_fixation_prevented(server):
    anonymous, csrf = login_form(server)

    status, headers, _ = request(
        server, "POST", "/login",
        cookie=anonymous,
        form={
            "password": PASSWORD,
            "csrf": csrf,
        },
    )

    assert status == 303

    authenticated = cookie_from(headers)
    assert authenticated != anonymous

    status, headers, _ = request(
        server, "GET", "/",
        cookie=anonymous,
    )

    assert status == 303
    assert headers["location"] == "/login"


def test_wrong_password(server):
    cookie, csrf = login_form(server)

    status, headers, body = request(
        server, "POST", "/login",
        cookie=cookie,
        form={
            "password": "wrong",
            "csrf": csrf,
        },
    )

    assert status == 401
    assert "Incorrect password" in body
    assert PASSWORD not in body

    status, _, _ = request(
        server, "GET", "/",
        cookie=cookie,
    )

    assert status == 303


@pytest.mark.parametrize("csrf", ["", "wrong"])
def test_login_csrf_rejected(server, csrf):
    cookie, _ = login_form(server)

    status, _, _ = request(
        server, "POST", "/login",
        cookie=cookie,
        form={
            "password": PASSWORD,
            "csrf": csrf,
        },
    )

    assert status == 403


def test_login_without_session(server):
    status, _, _ = request(
        server, "POST", "/login",
        form={
            "password": PASSWORD,
            "csrf": "forged",
        },
    )

    assert status == 403


def test_login_rate_limiting(server):
    cookie, csrf = login_form(server)

    for _ in range(W.LOGIN_LIMIT):
        status, _, _ = request(
            server, "POST", "/login",
            cookie=cookie,
            form={
                "password": "wrong",
                "csrf": csrf,
            },
        )
        assert status == 401

    status, headers, body = request(
        server, "POST", "/login",
        cookie=cookie,
        form={
            "password": PASSWORD,
            "csrf": csrf,
        },
    )

    assert status == 429
    assert "retry-after" in headers
    assert "Too many login attempts" in body


def test_rate_limit_survives_new_cookie(server):
    cookie, csrf = login_form(server)

    for _ in range(W.LOGIN_LIMIT):
        status, _, _ = request(
            server, "POST", "/login",
            cookie=cookie,
            form={
                "password": "wrong",
                "csrf": csrf,
            },
        )
        assert status == 401

    new_cookie, new_csrf = login_form(server)

    status, _, _ = request(
        server, "POST", "/login",
        cookie=new_cookie,
        form={
            "password": PASSWORD,
            "csrf": new_csrf,
        },
    )

    assert status == 429


def test_logout(server):
    cookie = authenticate(server)

    status, _, body = request(
        server, "GET", "/",
        cookie=cookie,
    )

    assert status == 200

    status, headers, _ = request(
        server, "POST", "/logout",
        cookie=cookie,
        form={"csrf": csrf_from(body)},
    )

    assert status == 303
    assert headers["location"] == "/login"
    assert "max-age=0" in headers["set-cookie"].lower()

    status, _, _ = request(
        server, "GET", "/",
        cookie=cookie,
    )

    assert status == 303


def test_logout_invalid_csrf(server):
    cookie = authenticate(server)

    status, _, _ = request(
        server, "POST", "/logout",
        cookie=cookie,
        form={"csrf": "wrong"},
    )

    assert status == 403

    status, _, _ = request(
        server, "GET", "/",
        cookie=cookie,
    )

    assert status == 200


def test_logout_get_does_not_revoke(server):
    cookie = authenticate(server)

    status, _, _ = request(
        server, "GET", "/logout",
        cookie=cookie,
    )

    assert status == 404

    status, _, _ = request(
        server, "GET", "/",
        cookie=cookie,
    )

    assert status == 200


def test_expired_session(server):
    cookie = authenticate(server)

    with server.auth.lock:
        token = token_from(cookie)
        old = server.auth.sessions[token]

        server.auth.sessions[token] = W.Session(
            authenticated=True,
            csrf=old.csrf,
            expires=server.auth.clock() - 1,
        )

    status, headers, _ = request(
        server, "GET", "/",
        cookie=cookie,
    )

    assert status == 303
    assert headers["location"] == "/login"


def test_forged_cookie(server):
    status, headers, _ = request(
        server, "GET", "/",
        cookie=W.COOKIE_NAME + "=forged",
    )

    assert status == 303
    assert headers["location"] == "/login"


@pytest.mark.parametrize(
    "path",
    ["/login", "/", "/futures", "/spot", "/backtest"],
)
def test_security_headers(server, path):
    cookie = authenticate(server)

    status, headers, _ = request(
        server, "GET", path,
        cookie=cookie,
    )

    assert status in (200, 303)
    assert headers["cache-control"] == "no-store"
    assert headers["x-frame-options"] == "DENY"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "no-referrer"
    assert "default-src 'none'" in (
        headers["content-security-policy"]
    )


def test_stylesheet(server):
    status, headers, body = request(
        server, "GET", "/style.css"
    )

    assert status == 200
    assert headers["content-type"].startswith("text/css")
    assert PASSWORD not in body


@pytest.mark.parametrize(
    "path",
    [
        "/.env",
        "/paths.py",
        "/webtrade.py",
        "/journals/",
        "/data/",
        "/logs/",
        "/api/credentials",
        "/../.env",
        "/%2e%2e/.env",
    ],
)
def test_private_files_not_served(server, path):
    cookie = authenticate(server)

    status, _, body = request(
        server, "GET", path,
        cookie=cookie,
    )

    assert status == 404
    assert PASSWORD not in body
    assert "WEB_PASSWORD=" not in body


@pytest.mark.parametrize(
    "path",
    [
        "/api/order",
        "/api/ladder",
        "/api/cancel",
        "/api/close",
        "/api/set_tp",
        "/api/set_sl",
        "/api/backtest",
    ],
)
def test_execution_routes_not_enabled(server, path):
    cookie = authenticate(server)

    status, _, _ = request(
        server, "POST", path,
        cookie=cookie,
        form={"confirm": "true"},
    )

    assert status == 404


@pytest.mark.parametrize(
    "body",
    [
        "password=x&password=y&csrf=z",
        "password=x&csrf=y&csrf=z",
        "invalid-form",
        "password=%FF&csrf=x",
        "password=" + "x" * W.MAX_BODY,
    ],
)
def test_malformed_forms_rejected(server, body):
    cookie, _ = login_form(server)

    status, _, _ = request(
        server, "POST", "/login",
        cookie=cookie,
        body=body,
        headers={
            "Content-Type":
                "application/x-www-form-urlencoded"
        },
    )

    assert status == 400


def test_json_login_rejected(server):
    status, _, _ = request(
        server, "POST", "/login",
        body='{"password":"test"}',
        headers={"Content-Type": "application/json"},
    )

    assert status == 400


def test_concurrent_login_token_single_use(server):
    cookie, csrf = login_form(server)

    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def submit():
        barrier.wait(timeout=3)

        status, _, _ = request(
            server, "POST", "/login",
            cookie=cookie,
            form={
                "password": PASSWORD,
                "csrf": csrf,
            },
        )

        with lock:
            results.append(status)

    workers = [
        threading.Thread(target=submit)
        for _ in range(2)
    ]

    for worker in workers:
        worker.start()

    for worker in workers:
        worker.join(timeout=5)
        assert not worker.is_alive()

    assert sorted(results) == [303, 403]
