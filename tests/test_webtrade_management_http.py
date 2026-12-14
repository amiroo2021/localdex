"""HTTP qualification of WebTrade management workflows."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlencode
import re

import pytest
import webtrade as W


PASSWORD = "synthetic-management-password"


def hidden(body, name):
    match = re.search(
        r'name="' + re.escape(name) + r'"\s+value="([^"]*)"',
        body,
    )
    assert match, name
    return match.group(1)


def http(server, method, path, cookie=None, form=None):
    headers = {}

    if cookie:
        headers["Cookie"] = cookie

    body = None

    if form is not None:
        body = urlencode(form)
        headers["Content-Type"] = (
            "application/x-www-form-urlencoded"
        )

    conn = HTTPConnection(
        "127.0.0.1", server.server_address[1], timeout=10
    )

    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()

        return (
            response.status,
            {k.lower(): v for k, v in response.getheaders()},
            response.read().decode("utf-8"),
        )
    finally:
        conn.close()


def login(server):
    status, headers, body = http(server, "GET", "/login")
    assert status == 200

    cookie = headers["set-cookie"].split(";", 1)[0]

    status, headers, body = http(
        server, "POST", "/login", cookie,
        {
            "csrf": hidden(body, "csrf"),
            "password": PASSWORD,
        },
    )

    assert status == 303

    cookie = headers["set-cookie"].split(";", 1)[0]

    status, _, body = http(server, "GET", "/", cookie)
    assert status == 200

    return cookie, hidden(body, "csrf")


def position(symbol, side, tickets=None):
    return SimpleNamespace(
        symbol=symbol,
        side=side,
        size="0.2",
        entry_price="50000",
        mark="51000",
        pnl="200",
        tp=None,
        sl=None,
        tickets=tickets,
        count=len(tickets) if tickets else None,
    )


@pytest.fixture
def management_server():
    d = Mock()

    d.list_exchanges.return_value = ["example", "mt5"]
    d.list_accounts.return_value = ["account1"]

    d.capabilities.return_value = [
        "positions_orders",
        "cancel_orders",
        "cancel_order_group",
        "close_position",
        "set_tp",
        "set_sl",
    ]

    states = {}

    for exchange in ("example", "mt5"):
        is_mt5 = exchange == "mt5"

        states[exchange] = SimpleNamespace(
            success=True,
            operation="positions_orders",
            exchange=exchange,
            account="account1",
            positions=[
                position(
                    "BTCUSD", "long",
                    [101, 102] if is_mt5 else None,
                ),
                position(
                    "BTCUSD" if is_mt5 else "SOLUSD",
                    "short",
                    [103] if is_mt5 else None,
                ),
                position(
                    "ETHUSD", "long",
                    [104] if is_mt5 else None,
                ),
            ],
            open_order_count=2,
            order_groups=[
                SimpleNamespace(
                    symbol="BTCUSD",
                    side="buy",
                    display_type="LIMIT",
                    classification="entry_limit",
                    reduce_only=False,
                    order_count=2,
                    order_ids=["a", "b"],
                    total_size="0.2",
                    vwap="50000",
                    min_price="49000",
                    max_price="51000",
                ),
            ],
            data={
                "pending_orders": [
                    {
                        "symbol": "BTCUSD",
                        "side": "buy",
                        "ticket": 201,
                        "type": "BUY_LIMIT",
                    },
                    {
                        "symbol": "BTCUSD",
                        "side": "buy",
                        "ticket": 202,
                        "type": "BUY_STOP",
                    },
                ],
            },
        )

    writes = []
    failures = set()

    def execute(request):
        operation = request["operation"]
        exchange = request["exchange"]

        if operation == "positions_orders":
            return states[exchange]

        writes.append(dict(request))

        if operation in failures:
            raise TimeoutError("synthetic timeout")

        if operation == "cancel_order_group":
            return SimpleNamespace(
                success=True,
                operation=operation,
                exchange=exchange,
                account=request["account"],
                cancel_group=SimpleNamespace(
                    verified=True,
                    targeted_order_count=2,
                    cancelled_order_count=2,
                    confirmed_absent_count=2,
                    remaining_target_count=0,
                    status="success",
                ),
            )

        return SimpleNamespace(
            success=True,
            operation=operation,
            exchange=exchange,
            account=request["account"],
            position_action=SimpleNamespace(
                operation=operation,
                symbol=request["symbol"],
                verified=True,
                status="success",
            ),
            data={
                "targeted": 2,
                "succeeded": 2,
                "failed": [],
            },
        )

    d.execute.side_effect = execute

    config = W.WebConfig(
        password=PASSWORD,
        hint="",
        host="127.0.0.1",
    )

    server = W.WebTradeServer(
        ("127.0.0.1", 0), config
    )

    server.desk = Mock(return_value=d)

    thread = Thread(
        target=server.serve_forever,
        daemon=True,
    )
    thread.start()

    try:
        yield server, states, writes, failures
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def position_form(csrf, exchange="example",
                  action="close_position", price=""):
    return {
        "csrf": csrf,
        "exchange": exchange,
        "account": "account1",
        "chain": "",
        "symbol": "BTCUSD",
        "side": "buy",
        "action": action,
        "price": price,
    }


def cancel_form(csrf, exchange="example"):
    return {
        "csrf": csrf,
        "exchange": exchange,
        "account": "account1",
        "chain": "",
        "symbol": "BTCUSD",
        "side": "buy",
        "order_type": "" if exchange == "mt5" else "LIMIT",
    }


def preview(server, cookie, kind, form):
    status, _, body = http(
        server, "POST",
        "/futures/" + kind + "-preview",
        cookie, form,
    )

    assert status == 200, body

    return hidden(body, "confirmation")


def confirm(server, cookie, csrf, token, kind):
    return http(
        server, "POST",
        "/futures/" + kind + "-confirm",
        cookie,
        {
            "csrf": csrf,
            "confirmation": token,
        },
    )


@pytest.mark.parametrize("exchange", ["example", "mt5"])
@pytest.mark.parametrize("action,price", [
    ("close_position", ""),
    ("set_tp", "65000"),
    ("set_sl", "45000"),
])
def test_position_http_complete(
    management_server, exchange, action, price
):
    server, _, writes, _ = management_server
    cookie, csrf = login(server)

    token = preview(
        server, cookie, "position",
        position_form(csrf, exchange, action, price),
    )

    assert writes == []

    status, _, body = confirm(
        server, cookie, csrf, token, "position"
    )

    assert status == 200
    assert "Backend reports verified success" in body
    assert len(writes) == 1

    expected = {
        "operation": action,
        "exchange": exchange,
        "account": "account1",
        "symbol": "BTCUSD",
        "side": "buy",
        "dry_run": False,
    }

    if exchange == "mt5":
        expected["tickets"] = [101, 102]

    if price:
        expected["price"] = price

    assert writes[0] == expected

    status, _, _ = confirm(
        server, cookie, csrf, token, "position"
    )

    assert status == 409
    assert len(writes) == 1


@pytest.mark.parametrize("exchange", ["example", "mt5"])
def test_cancel_http_complete(management_server, exchange):
    server, _, writes, _ = management_server
    cookie, csrf = login(server)

    token = preview(
        server, cookie, "cancel",
        cancel_form(csrf, exchange),
    )

    assert writes == []

    status, _, body = confirm(
        server, cookie, csrf, token, "cancel"
    )

    assert status == 200
    assert "Cancellation verified" in body
    assert len(writes) == 1

    expected = {
        "operation": "cancel_order_group",
        "exchange": exchange,
        "account": "account1",
        "symbol": "BTCUSD",
        "side": "buy",
        "dry_run": False,
    }

    if exchange == "mt5":
        expected["tickets"] = ["201", "202"]
    else:
        expected["order_type"] = "LIMIT"

    assert writes[0] == expected

    status, _, _ = confirm(
        server, cookie, csrf, token, "cancel"
    )

    assert status == 409
    assert len(writes) == 1


@pytest.mark.parametrize("kind", ["position", "cancel"])
def test_unauthenticated_preview(management_server, kind):
    server, _, writes, _ = management_server

    form = (
        position_form("invalid")
        if kind == "position"
        else cancel_form("invalid")
    )

    status, _, _ = http(
        server, "POST",
        "/futures/" + kind + "-preview",
        form=form,
    )

    assert status == 403
    assert writes == []


@pytest.mark.parametrize("kind", ["position", "cancel"])
def test_wrong_csrf(management_server, kind):
    server, _, writes, _ = management_server
    cookie, csrf = login(server)

    form = (
        position_form(csrf)
        if kind == "position"
        else cancel_form(csrf)
    )

    token = preview(server, cookie, kind, form)

    status, _, _ = confirm(
        server, cookie, "wrong-csrf", token, kind
    )

    assert status == 403
    assert writes == []


@pytest.mark.parametrize("kind", ["position", "cancel"])
def test_cross_session_confirmation(management_server, kind):
    server, _, writes, _ = management_server

    cookie1, csrf1 = login(server)
    cookie2, csrf2 = login(server)

    form = (
        position_form(csrf1)
        if kind == "position"
        else cancel_form(csrf1)
    )

    token = preview(server, cookie1, kind, form)

    status, _, _ = confirm(
        server, cookie2, csrf2, token, kind
    )

    assert status == 409
    assert writes == []


@pytest.mark.parametrize("kind", ["position", "cancel"])
def test_confirmation_parameter_tampering(
    management_server, kind
):
    server, _, writes, _ = management_server
    cookie, csrf = login(server)

    form = (
        position_form(csrf)
        if kind == "position"
        else cancel_form(csrf)
    )

    token = preview(server, cookie, kind, form)

    status, _, _ = http(
        server, "POST",
        "/futures/" + kind + "-confirm",
        cookie,
        {
            "csrf": csrf,
            "confirmation": token,
            "symbol": "ETHUSD",
        },
    )

    assert status == 400
    assert writes == []


def test_changed_position_blocks_http_write(
    management_server
):
    server, states, writes, _ = management_server
    cookie, csrf = login(server)

    token = preview(
        server, cookie, "position", position_form(csrf)
    )

    states["example"].positions[0].size = "0.3"

    status, _, body = confirm(
        server, cookie, csrf, token, "position"
    )

    assert status == 200
    assert "changed" in body
    assert writes == []


def test_changed_mt5_tickets_block_http_write(
    management_server
):
    server, states, writes, _ = management_server
    cookie, csrf = login(server)

    token = preview(
        server, cookie, "position",
        position_form(csrf, "mt5"),
    )

    row = states["mt5"].positions[0]
    row.tickets.append(105)
    row.count += 1

    status, _, body = confirm(
        server, cookie, csrf, token, "position"
    )

    assert status == 200
    assert "changed" in body
    assert writes == []


def test_changed_cancel_scope_blocks_http_write(
    management_server
):
    server, states, writes, _ = management_server
    cookie, csrf = login(server)

    token = preview(
        server, cookie, "cancel", cancel_form(csrf)
    )

    states["example"].order_groups[0].order_ids = [
        "a", "c"
    ]

    status, _, body = confirm(
        server, cookie, csrf, token, "cancel"
    )

    assert status == 200
    assert "changed" in body
    assert writes == []


@pytest.mark.parametrize("kind", ["position", "cancel"])
def test_concurrent_confirmation_executes_once(
    management_server, kind
):
    server, _, writes, _ = management_server
    cookie, csrf = login(server)

    form = (
        position_form(csrf)
        if kind == "position"
        else cancel_form(csrf)
    )

    token = preview(server, cookie, kind, form)

    def submit(_):
        return confirm(
            server, cookie, csrf, token, kind
        )[0]

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(submit, range(8)))

    assert statuses.count(200) == 1
    assert statuses.count(409) == 7
    assert len(writes) == 1


@pytest.mark.parametrize("kind,operation", [
    ("position", "close_position"),
    ("cancel", "cancel_order_group"),
])
def test_timeout_never_resubmits(
    management_server, kind, operation
):
    server, _, writes, failures = management_server
    cookie, csrf = login(server)

    failures.add(operation)

    form = (
        position_form(csrf)
        if kind == "position"
        else cancel_form(csrf)
    )

    token = preview(server, cookie, kind, form)

    status, _, body = confirm(
        server, cookie, csrf, token, kind
    )

    assert status in (200, 502)
    assert "uncertain" in body.lower()
    assert len(writes) == 1

    status, _, _ = confirm(
        server, cookie, csrf, token, kind
    )

    assert status == 409
    assert len(writes) == 1


@pytest.mark.parametrize("source,target", [
    ("position", "cancel"),
    ("cancel", "position"),
])
def test_wrong_confirmation_route(
    management_server, source, target
):
    server, _, writes, _ = management_server
    cookie, csrf = login(server)

    form = (
        position_form(csrf)
        if source == "position"
        else cancel_form(csrf)
    )

    token = preview(server, cookie, source, form)

    status, _, _ = confirm(
        server, cookie, csrf, token, target
    )

    assert status == 409
    assert writes == []


@pytest.mark.parametrize("kind", ["position", "cancel"])
def test_get_cannot_execute_management(
    management_server, kind
):
    server, _, writes, _ = management_server
    cookie, _ = login(server)

    status, _, _ = http(
        server, "GET",
        "/futures/" + kind + "-confirm",
        cookie,
    )

    assert status == 404
    assert writes == []
