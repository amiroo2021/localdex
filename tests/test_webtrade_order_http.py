"""Real HTTP requests with synthetic exchange responses."""

from http.client import HTTPConnection
import re
import threading

from concurrent.futures import ThreadPoolExecutor
from http.cookies import SimpleCookie
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlencode

import pytest
import webtrade as W


PASSWORD = "isolated-test-password"


@pytest.fixture
def environment():
    desk = Mock()

    desk.list_exchanges.return_value = ["example"]
    desk.list_accounts.return_value = ["account1"]
    desk.capabilities.return_value = [
        "resolve_instrument",
        "new_order",
        "market_order",
        "positions_orders",
    ]

    def execute(request):
        identity = {
            "operation": request["operation"],
            "exchange": request["exchange"],
            "account": request["account"],
        }

        if request["operation"] == "resolve_instrument":
            return SimpleNamespace(
                **identity,
                success=True,
                instrument={
                    "symbol": request["symbol"],
                    "native_symbol": request["symbol"],
                    "price_increment": "0.1",
                    "size_increment": "0.001",
                    "minimum_size": "0.001",
                },
                data={},
            )

        if request["operation"] == "new_order":
            return SimpleNamespace(
                **identity,
                success=True,
                order=SimpleNamespace(
                    status="success",
                    verified=True,
                    submitted_volume=request["volume"],
                    submitted_price=request.get("price"),
                    exchange_order_id="synthetic-order-123",
                ),
            )

        raise AssertionError("Unexpected operation")

    desk.execute.side_effect = execute

    config = W.WebConfig(
        password=PASSWORD,
        hint="",
        host="127.0.0.1",
    )

    server = W.WebTradeServer(
        ("127.0.0.1", 0),
        config,
    )

    # Inject the synthetic desk. Never load live agents.
    server.desk = Mock(return_value=desk)

    worker = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.02},
        daemon=True,
    )

    worker.start()

    try:
        yield server, desk
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)
        assert not worker.is_alive()


def http(server, method, path, cookie=None, form=None):
    headers = {}

    if cookie:
        headers["Cookie"] = cookie

    body = None

    if form is not None:
        headers["Content-Type"] = (
            "application/x-www-form-urlencoded"
        )
        body = urlencode(form)

    conn = HTTPConnection(
        "127.0.0.1",
        server.server_address[1],
        timeout=5,
    )

    try:
        conn.request(
            method, path,
            body=body,
            headers=headers,
        )

        response = conn.getresponse()

        return (
            response.status,
            dict(
                (k.lower(), v)
                for k, v in response.getheaders()
            ),
            response.read().decode("utf-8"),
        )
    finally:
        conn.close()


def hidden(body, name):
    match = re.search(
        r'name="' + re.escape(name)
        + r'" value="([^"]+)"',
        body,
    )

    assert match, name
    return match.group(1)


def cookie_from(headers):
    jar = SimpleCookie()
    jar.load(headers["set-cookie"])

    return (
        W.COOKIE_NAME + "="
        + jar[W.COOKIE_NAME].value
    )


def login(server):
    status, headers, body = http(
        server, "GET", "/login"
    )

    assert status == 200

    status, headers, _ = http(
        server, "POST", "/login",
        cookie_from(headers),
        {
            "csrf": hidden(body, "csrf"),
            "password": PASSWORD,
        },
    )

    assert status == 303

    cookie = cookie_from(headers)

    status, _, body = http(
        server, "GET", "/", cookie
    )

    assert status == 200

    return cookie, hidden(body, "csrf")


def order_form(csrf, **changes):
    return {
        "csrf": csrf,
        "exchange": "example",
        "account": "account1",
        "chain": "",
        "symbol": "BTC",
        "side": "buy",
        "order_type": "limit",
        "volume": "0.1",
        "price": "58000",
        **changes,
    }


def preview(server, cookie, csrf, **changes):
    status, _, body = http(
        server,
        "POST",
        "/futures/order-preview",
        cookie,
        order_form(csrf, **changes),
    )

    assert status == 200, body
    assert "Confirm Live Order" in body

    return hidden(body, "confirmation")


def confirm(server, cookie, csrf, token, **extra):
    return http(
        server,
        "POST",
        "/futures/order-confirm",
        cookie,
        {
            "csrf": csrf,
            "confirmation": token,
            **extra,
        },
    )


def writes(desk):
    return [
        call.args[0]
        for call in desk.execute.call_args_list
        if call.args[0]["operation"] == "new_order"
    ]


def test_complete_http_order_workflow(environment):
    server, desk = environment
    cookie, csrf = login(server)

    status, _, body = http(
        server,
        "POST",
        "/futures/resolve",
        cookie,
        {
            "csrf": csrf,
            "exchange": "example",
            "account": "account1",
            "chain": "",
            "symbol": "BTC",
        },
    )

    assert status == 200
    assert "Review order" in body
    assert writes(desk) == []

    token = preview(server, cookie, csrf)

    assert writes(desk) == []

    status, _, body = confirm(
        server, cookie, csrf, token
    )

    assert status == 200
    assert "Order submitted and verified" in body
    assert "synthetic-order-123" in body

    assert writes(desk) == [{
        "operation": "new_order",
        "exchange": "example",
        "account": "account1",
        "symbol": "BTC",
        "side": "buy",
        "order_type": "limit",
        "volume": "0.1",
        "price": "58000",
        "dry_run": False,
    }]

    assert confirm(
        server, cookie, csrf, token
    )[0] == 409

    assert len(writes(desk)) == 1


def test_market_sell(environment):
    server, desk = environment
    cookie, csrf = login(server)

    token = preview(
        server, cookie, csrf,
        side="sell",
        order_type="market",
        price="",
    )

    assert confirm(
        server, cookie, csrf, token
    )[0] == 200

    sent = writes(desk)[0]

    assert sent["side"] == "sell"
    assert sent["order_type"] == "market"
    assert "price" not in sent
    assert sent["dry_run"] is False


def test_unauthenticated_confirmation(environment):
    server, desk = environment

    assert confirm(
        server, None, "invalid", "invalid"
    )[0] in {401, 403}

    assert writes(desk) == []


def test_wrong_csrf(environment):
    server, desk = environment
    cookie, csrf = login(server)
    token = preview(server, cookie, csrf)

    assert confirm(
        server, cookie, "wrong", token
    )[0] == 403

    assert writes(desk) == []

    assert confirm(
        server, cookie, csrf, token
    )[0] == 200


def test_cross_session_confirmation(environment):
    server, desk = environment

    first, csrf1 = login(server)
    second, csrf2 = login(server)

    token = preview(server, first, csrf1)

    assert confirm(
        server, second, csrf2, token
    )[0] == 409

    assert writes(desk) == []


def test_parameter_tampering(environment):
    server, desk = environment
    cookie, csrf = login(server)
    token = preview(server, cookie, csrf)

    assert confirm(
        server, cookie, csrf, token,
        volume="1000",
    )[0] == 400

    assert writes(desk) == []


def test_duplicate_concurrent_requests(environment):
    server, desk = environment
    cookie, csrf = login(server)
    token = preview(server, cookie, csrf)

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(
            lambda _: confirm(
                server, cookie, csrf, token
            )[0],
            range(8),
        ))

    assert statuses.count(200) == 1
    assert statuses.count(409) == 7
    assert len(writes(desk)) == 1


def test_replacement_preview_invalidates_old(environment):
    server, desk = environment
    cookie, csrf = login(server)

    first = preview(server, cookie, csrf)

    second = preview(
        server, cookie, csrf,
        volume="0.2",
    )

    assert first != second

    assert confirm(
        server, cookie, csrf, first
    )[0] == 409

    assert writes(desk) == []

    assert confirm(
        server, cookie, csrf, second
    )[0] == 200

    assert writes(desk)[0]["volume"] == "0.2"


def test_invalid_replacement_invalidates_old(environment):
    server, desk = environment
    cookie, csrf = login(server)

    token = preview(server, cookie, csrf)

    status, _, _ = http(
        server,
        "POST",
        "/futures/order-preview",
        cookie,
        order_form(csrf, volume="-1"),
    )

    assert status == 422

    assert confirm(
        server, cookie, csrf, token
    )[0] == 409

    assert writes(desk) == []


def test_edit_invalidates_confirmation(environment):
    server, desk = environment
    cookie, csrf = login(server)

    token = preview(server, cookie, csrf)

    status, _, body = http(
        server,
        "POST",
        "/futures/order-edit",
        cookie,
        {
            "csrf": csrf,
            "confirmation": token,
        },
    )

    assert status == 200
    assert "Review order" in body

    assert confirm(
        server, cookie, csrf, token
    )[0] == 409

    assert writes(desk) == []


def test_resolve_invalidates_confirmation(environment):
    server, desk = environment
    cookie, csrf = login(server)

    token = preview(server, cookie, csrf)

    status, _, _ = http(
        server,
        "POST",
        "/futures/resolve",
        cookie,
        {
            "csrf": csrf,
            "exchange": "example",
            "account": "account1",
            "chain": "",
            "symbol": "ETH",
        },
    )

    assert status == 200

    assert confirm(
        server, cookie, csrf, token
    )[0] == 409

    assert writes(desk) == []


def test_timeout_is_not_retried(environment):
    server, desk = environment
    cookie, csrf = login(server)

    token = preview(server, cookie, csrf)

    desk.execute.side_effect = TimeoutError(
        "synthetic private error"
    )

    status, _, body = confirm(
        server, cookie, csrf, token
    )

    assert status == 502
    assert "Order outcome uncertain" in body
    assert "synthetic private error" not in body

    assert confirm(
        server, cookie, csrf, token
    )[0] == 409

    assert len(writes(desk)) == 1


def test_logout_invalidates_confirmation(environment):
    server, desk = environment
    cookie, csrf = login(server)

    token = preview(server, cookie, csrf)

    assert http(
        server,
        "POST",
        "/logout",
        cookie,
        {"csrf": csrf},
    )[0] == 303

    assert confirm(
        server, cookie, csrf, token
    )[0] == 403

    assert writes(desk) == []


def test_get_cannot_submit_order(environment):
    server, desk = environment
    cookie, csrf = login(server)

    token = preview(server, cookie, csrf)

    status, _, _ = http(
        server,
        "GET",
        "/futures/order-confirm?"
        + urlencode({
            "csrf": csrf,
            "confirmation": token,
        }),
        cookie,
    )

    assert status == 404
    assert writes(desk) == []
