import re
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from http.client import HTTPConnection
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlencode

import pytest
import webtrade as W


PASSWORD = "synthetic-webtrade-password"

SELECTION = {
    "exchange": "example",
    "account": "account1",
    "chain": "",
}


class HiddenFields(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)

        if (
            tag == "input"
            and attrs.get("type") == "hidden"
            and attrs.get("name")
        ):
            self.fields[attrs["name"]] = attrs.get(
                "value", ""
            )


def hidden(body, name):
    parser = HiddenFields()
    parser.feed(body)
    return parser.fields[name]


def raw_http(server, method, path, form=None, cookie=None):
    conn = HTTPConnection(
        "127.0.0.1",
        server.server_address[1],
        timeout=10,
    )

    headers = {}

    if cookie:
        headers["Cookie"] = cookie

    body = None

    if form is not None:
        body = urlencode(form)
        headers["Content-Type"] = (
            "application/x-www-form-urlencoded"
        )

    try:
        conn.request(
            method, path,
            body=body, headers=headers,
        )

        response = conn.getresponse()

        return (
            response.status,
            dict(response.getheaders()),
            response.read().decode("utf-8"),
        )

    finally:
        conn.close()

def http(server, method, path, form=None, cookie=None):
    import time

    response = raw_http(
        server, method, path,
        cookie=cookie, form=form,
    )

    status, headers, body = response

    if (
        method != "POST"
        or path not in {
            "/futures/ladder-confirm",
            "/spot/ladder-confirm",
        }
        or status != 303
    ):
        return response

    headers = {
        key.lower(): value
        for key, value in headers.items()
    }

    location = headers.get("location", "")

    assert re.fullmatch(
        r"/ladder-progress/[0-9a-f]{32}",
        location,
    ), location

    deadline = time.monotonic() + 10

    while time.monotonic() < deadline:
        response = raw_http(
            server, "GET", location,
            cookie=cookie,
        )

        status, headers, body = response

        normalized = {
            key.lower(): value
            for key, value in headers.items()
        }

        if "refresh" not in normalized:
            return response

        assert status == 200
        assert "<progress" in body
        assert normalized["refresh"] == "2"

        time.sleep(0.02)

    raise AssertionError(
        "Ladder progress did not finish within 10 seconds"
    )



def cookie_from(headers):
    return headers["Set-Cookie"].split(";", 1)[0]


def login(server):
    status, headers, body = http(
        server, "GET", "/"
    )

    if status in {301, 302, 303, 307, 308}:
        status, headers, body = http(
            server, "GET", headers["Location"]
        )

    assert status == 200

    cookie = cookie_from(headers)
    csrf = hidden(body, "csrf")

    status, headers, body = http(
        server, "POST", "/login",
        {
            "password": PASSWORD,
            "csrf": csrf,
        },
        cookie,
    )

    assert status in {200, 302, 303}

    cookie = cookie_from(headers)

    status, _, body = http(
        server, "GET", "/", cookie=cookie
    )

    assert status == 200

    return cookie, hidden(body, "csrf")


def group(symbol, side, ids):
    return SimpleNamespace(
        symbol=symbol,
        side=side,
        count=len(ids),
        order_ids=list(ids),
        total_size="0.02",
        vwap="45000",
        min_price="40000",
        max_price="50000",
    )


@pytest.fixture
def environment(monkeypatch):
    import traceback

    original_prepare = W.prepare_spot_ladder

    def diagnostic_prepare(*args, **kwargs):
        try:
            return original_prepare(*args, **kwargs)
        except Exception:
            traceback.print_exc()
            raise

    monkeypatch.setattr(
        W, "prepare_spot_ladder", diagnostic_prepare
    )

    original_review = W.spot_ladder_review

    def diagnostic_review(*args, **kwargs):
        try:
            return original_review(*args, **kwargs)
        except Exception:
            traceback.print_exc()
            raise

    monkeypatch.setattr(
        W, "spot_ladder_review", diagnostic_review
    )

    desk = Mock()

    desk.list_exchanges.return_value = ["example"]
    desk.list_accounts.return_value = ["account1"]

    desk.capabilities.return_value = [
        "balance",
        "orders",
        "open_orders",
        "resolve_instrument",
        "market_price",
        "new_order",
        "plan_ladder",
        "ladder",
        "cancel_orders",
    ]

    state = {
        "writes": [],
        "free_quote": "100000",
        "price_tick": "0.1",
        "timeout": False,
        "groups": [
            group("BTCUSDT", "BUY", ["a", "b"]),
            group("BTCUSDT", "SELL", ["c"]),
            group("ETHUSDT", "BUY", ["d"]),
        ],
    }

    def response(request, **fields):
        return SimpleNamespace(
            success=True,
            operation=request["operation"],
            exchange=request["exchange"],
            account=request["account"],
            **fields,
        )

    def instrument():
        return {
            "symbol": "BTCUSDT",
            "native_symbol": "BTCUSDT",
            "base": "BTC",
            "quote": "USDT",
            "market_type": "spot",
            "size_step": "0.001",
            "price_tick": state["price_tick"],
            "size_increment": "0.001",
            "price_increment": state["price_tick"],
            "minimum_size": "0.001",
            "minimum_notional": "5",
            "min_qty": "0.001",
            "min_notional": "5",
        }

    def plan(request):
        request = dict(request)
        request["operation"] = "plan_ladder"
        return response(
            request,
            data={
                "plan": {
                    "distribution": request["distribution"],
                    "children": [
                        {
                            "price": price,
                            "size": "0.01",
                        }
                        for price in (
                            "50000", "45000", "40000"
                        )
                    ],
                    "total_size": "0.03",
                    "total_notional": "1350",
                    "vwap": "45000",
                }
            },
        )

    def execute(request):
        op = request["operation"]

        if op == "resolve_instrument":
            return response(
                request,
                instrument=instrument(),
                data={"instrument": instrument()},
            )

        if op == "market_price":
            return response(
                request,
                market_price="45000",
                data={},
            )

        if op == "balance":
            return response(
                request,
                balance=SimpleNamespace(
                    value=state["free_quote"],
                    unit="USDT",
                ),
                data={
                    "assets": [
                        {
                            "asset": "BTC",
                            "free": "10",
                            "locked": "0",
                            "total": "10",
                        },
                        {
                            "asset": "USDT",
                            "free": state["free_quote"],
                            "locked": "0",
                            "total": state["free_quote"],
                        },
                    ],
                    "nonzero_asset_count": 2,
                },
            )

        if op in {"orders", "open_orders"}:
            return response(
                request,
                order_groups=state["groups"],
                open_order_count=sum(
                    item.count
                    for item in state["groups"]
                ),
                data={},
            )

        if op == "plan_ladder":
            return plan(request)

        if op not in {
            "new_order", "ladder", "cancel_orders"
        }:
            raise AssertionError(op)

        state["writes"].append(dict(request))

        if state["timeout"]:
            raise TimeoutError("synthetic timeout")

        if op == "new_order":
            return response(
                request,
                order=SimpleNamespace(
                    symbol=request["symbol"],
                    side=request["side"],
                    order_type=request["order_type"],
                    submitted_volume=request["quantity"],
                    submitted_price=request["price"],
                    requested_volume=request["quantity"],
                    requested_price=request["price"],
                    verified=True,
                    status="NEW",
                    exchange_order_id="synthetic-order",
                ),
            )

        if op == "ladder":
            children = request["children"]
            count = len(children)

            return response(
                request,
                ladder=SimpleNamespace(
                    symbol=children[0]["symbol"],
                    side=children[0]["side"],
                    distribution=request["distribution"],
                    requested_order_count=count,
                    submitted_order_count=count,
                    accepted_child_count=count,
                    rejected_child_count=0,
                    uncertain_child_count=0,
                    not_attempted_child_count=0,
                    omitted_order_count=0,
                    submitted_volume="0.03",
                    partial=False,
                    verified=True,
                    status="success",
                ),
            )

        ids = set(request["order_ids"])

        for item in list(state["groups"]):
            if (
                item.symbol == request["symbol"]
                and item.side == request["side"]
            ):
                item.order_ids = [
                    oid for oid in item.order_ids
                    if oid not in ids
                ]

                item.count = len(item.order_ids)

                if not item.count:
                    state["groups"].remove(item)

        count = len(ids)

        return response(
            request,
            cancel_group=SimpleNamespace(
                symbol=request["symbol"],
                side=request["side"],
                targeted_order_count=count,
                cancelled_order_count=count,
                confirmed_absent_count=count,
                remaining_target_count=0,
                verified=True,
                partial=False,
                status="success",
            ),
        )

    desk.execute.side_effect = execute
    desk.plan_ladder.side_effect = plan

    config = W.WebConfig(
        password=PASSWORD,
        hint="",
        host="127.0.0.1",
    )

    server = W.WebTradeServer(
        ("127.0.0.1", 0), config
    )

    server.desk = Mock(return_value=desk)

    thread = Thread(
        target=server.serve_forever,
        daemon=True,
    )

    thread.start()

    try:
        yield server, desk, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def order_form(csrf):
    return {
        **SELECTION,
        "csrf": csrf,
        "symbol": "BTCUSDT",
        "side": "BUY",
        "quantity": "0.01",
        "price": "45000",
    }


def ladder_form(csrf):
    return {
        **SELECTION,
        "csrf": csrf,
        "symbol": "BTCUSDT",
        "side": "BUY",
        "distribution": "uniform",
        "start_price": "50000",
        "end_price": "40000",
        "total_amount": "2000",
        "order_count": "3",
    }


def cancel_form(csrf):
    return {
        **SELECTION,
        "csrf": csrf,
        "symbol": "BTCUSDT",
        "side": "BUY",
    }


FORMS = {
    "order": order_form,
    "ladder": ladder_form,
    "cancel": cancel_form,
}


def preview(server, cookie, csrf, kind):
    status, _, body = http(
        server,
        "POST",
        f"/spot/{kind}-preview",
        FORMS[kind](csrf),
        cookie,
    )

    assert status == 200, body

    return {
        "csrf": csrf,
        "confirmation": hidden(
            body, "confirmation"
        ),
    }


def confirm(server, cookie, kind, fields):
    return http(
        server,
        "POST",
        f"/spot/{kind}-confirm",
        fields,
        cookie,
    )


@pytest.mark.parametrize("kind,operation", [
    ("order", "new_order"),
    ("ladder", "ladder"),
    ("cancel", "cancel_orders"),
])
def test_complete_spot_workflow(
    environment, kind, operation
):
    server, desk, state = environment
    cookie, csrf = login(server)

    fields = preview(
        server, cookie, csrf, kind
    )

    assert state["writes"] == []

    status, _, body = confirm(
        server, cookie, kind, fields
    )

    assert status == 200, body
    assert len(state["writes"]) == 1

    request = state["writes"][0]

    assert request["operation"] == operation
    assert request["dry_run"] is False

    if kind == "order":
        assert request["quantity"] == "0.01"
        assert request["side"] == "BUY"

    elif kind == "ladder":
        assert len(request["children"]) == 3

    else:
        assert request["order_ids"] == ["a", "b"]

        assert {
            (item.symbol, item.side)
            for item in state["groups"]
        } == {
            ("BTCUSDT", "SELL"),
            ("ETHUSDT", "BUY"),
        }


@pytest.mark.parametrize("kind", FORMS)
def test_spot_confirmation_replay(
    environment, kind
):
    server, desk, state = environment
    cookie, csrf = login(server)

    fields = preview(
        server, cookie, csrf, kind
    )

    status, _, _ = confirm(
        server, cookie, kind, fields
    )

    assert status == 200

    status, _, _ = confirm(
        server, cookie, kind, fields
    )

    assert status == 409
    assert len(state["writes"]) == 1


@pytest.mark.parametrize("kind", FORMS)
def test_spot_invalid_csrf(
    environment, kind
):
    server, desk, state = environment
    cookie, csrf = login(server)

    fields = preview(
        server, cookie, csrf, kind
    )

    fields["csrf"] = "invalid"

    status, _, _ = confirm(
        server, cookie, kind, fields
    )

    assert status == 403
    assert state["writes"] == []


@pytest.mark.parametrize("kind", FORMS)
def test_spot_unauthenticated_confirmation(
    environment, kind
):
    server, desk, state = environment

    status, _, _ = confirm(
        server, None, kind,
        {
            "csrf": "invalid",
            "confirmation": "invalid",
        },
    )

    assert status in {302, 303, 401, 403}
    assert state["writes"] == []


@pytest.mark.parametrize("kind", FORMS)
def test_spot_cross_session_confirmation(
    environment, kind
):
    server, desk, state = environment

    cookie1, csrf1 = login(server)
    cookie2, csrf2 = login(server)

    fields = preview(
        server, cookie1, csrf1, kind
    )

    fields["csrf"] = csrf2

    status, _, _ = confirm(
        server, cookie2, kind, fields
    )

    assert status == 409
    assert state["writes"] == []


@pytest.mark.parametrize("kind", FORMS)
def test_spot_confirmation_tampering(
    environment, kind
):
    server, desk, state = environment
    cookie, csrf = login(server)

    fields = preview(
        server, cookie, csrf, kind
    )

    fields["symbol"] = "ETHUSDT"

    status, _, _ = confirm(
        server, cookie, kind, fields
    )

    assert status == 400
    assert state["writes"] == []


@pytest.mark.parametrize("source,target", [
    ("order", "ladder"),
    ("order", "cancel"),
    ("ladder", "order"),
    ("ladder", "cancel"),
    ("cancel", "order"),
    ("cancel", "ladder"),
])
def test_spot_wrong_confirmation_route(
    environment, source, target
):
    server, desk, state = environment
    cookie, csrf = login(server)

    fields = preview(
        server, cookie, csrf, source
    )

    status, _, _ = confirm(
        server, cookie, target, fields
    )

    assert status == 409
    assert state["writes"] == []


@pytest.mark.parametrize("kind", FORMS)
def test_spot_get_cannot_confirm(
    environment, kind
):
    server, desk, state = environment
    cookie, csrf = login(server)

    fields = preview(
        server, cookie, csrf, kind
    )

    status, _, _ = http(
        server,
        "GET",
        f"/spot/{kind}-confirm?"
        + urlencode(fields),
        cookie=cookie,
    )

    assert status in {400, 404, 405}
    assert state["writes"] == []


@pytest.mark.parametrize("kind", FORMS)
def test_spot_concurrent_confirmation(
    environment, kind
):
    server, desk, state = environment
    cookie, csrf = login(server)

    fields = preview(
        server, cookie, csrf, kind
    )

    def submit(_):
        return confirm(
            server, cookie, kind, fields
        )[0]

    with ThreadPoolExecutor(
        max_workers=8
    ) as pool:
        statuses = list(
            pool.map(submit, range(8))
        )

    assert statuses.count(200) == 1
    assert statuses.count(409) == 7
    assert len(state["writes"]) == 1


@pytest.mark.parametrize("kind", [
    "order", "ladder"
])
def test_spot_balance_changed(
    environment, kind
):
    server, desk, state = environment
    cookie, csrf = login(server)

    fields = preview(
        server, cookie, csrf, kind
    )

    state["free_quote"] = "1"

    status, _, _ = confirm(
        server, cookie, kind, fields
    )

    assert status in {409, 422}
    assert state["writes"] == []


def test_spot_ladder_constraints_changed(
    environment
):
    server, desk, state = environment
    cookie, csrf = login(server)

    fields = preview(
        server, cookie, csrf, "ladder"
    )

    state["price_tick"] = "0.2"

    status, _, _ = confirm(
        server, cookie, "ladder", fields
    )

    assert status in {409, 422}
    assert state["writes"] == []


def test_spot_cancel_scope_changed(
    environment
):
    server, desk, state = environment
    cookie, csrf = login(server)

    fields = preview(
        server, cookie, csrf, "cancel"
    )

    state["groups"][0].order_ids = [
        "a", "replacement"
    ]

    status, _, _ = confirm(
        server, cookie, "cancel", fields
    )

    assert status == 409
    assert state["writes"] == []


@pytest.mark.parametrize("kind", FORMS)
def test_spot_timeout_no_retry(
    environment, kind
):
    server, desk, state = environment
    cookie, csrf = login(server)

    fields = preview(
        server, cookie, csrf, kind
    )

    state["timeout"] = True

    status, _, body = confirm(
        server, cookie, kind, fields
    )

    assert status in {200, 502}
    assert len(state["writes"]) == 1

    status, _, _ = confirm(
        server, cookie, kind, fields
    )

    assert status == 409
    assert len(state["writes"]) == 1


def test_spot_preview_replacement(
    environment
):
    server, desk, state = environment
    cookie, csrf = login(server)

    old = preview(
        server, cookie, csrf, "order"
    )

    new = preview(
        server, cookie, csrf, "ladder"
    )

    assert old["confirmation"] != new["confirmation"]

    status, _, _ = confirm(
        server, cookie, "order", old
    )

    assert status == 409
    assert state["writes"] == []

    status, _, _ = confirm(
        server, cookie, "ladder", new
    )

    assert status == 200
    assert len(state["writes"]) == 1
    assert state["writes"][0]["operation"] == "ladder"


@pytest.mark.parametrize("kind,capability", [
    ("order", "new_order"),
    ("ladder", "ladder"),
    ("cancel", "cancel_orders"),
])
def test_spot_capability_removed(
    environment, kind, capability
):
    server, desk, state = environment
    cookie, csrf = login(server)

    fields = preview(
        server, cookie, csrf, kind
    )

    desk.capabilities.return_value.remove(
        capability
    )

    status, _, _ = confirm(
        server, cookie, kind, fields
    )

    assert status in {409, 422}
    assert state["writes"] == []
