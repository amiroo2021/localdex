from confirmed_ladder_helper import (
    install_mt5_test_planner,
    mt5_test_execution_rejection,
)
import re
import threading

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlencode

import pytest
import webtrade as W


@pytest.fixture
def server():
    desk = Mock()

    desk.list_exchanges.return_value = ["example"]
    desk.list_accounts.return_value = ["account1"]

    desk.capabilities.return_value = [
        "resolve_instrument",
        "ladder",
        "new_order",
        "market_order",
        "positions_orders",
    ]

    desk.ladder_max_orders_per_instrument.return_value = 200

    resolution = SimpleNamespace(
        operation="resolve_instrument",
        exchange="example",
        account="account1",
        success=True,
        instrument={
            "symbol": "BTCUSD",
            "native_symbol": "BTCUSD",
            "price_increment": "0.1",
            "size_increment": "0.001",
            "minimum_size": "0.001",
        },
        data={},
    )

    result = SimpleNamespace(
        operation="ladder",
        exchange="example",
        account="account1",
        success=True,
        ladder=SimpleNamespace(
            status="success",
            verified=True,
            requested_order_count=10,
            submitted_order_count=10,
            accepted_child_count=10,
            rejected_child_count=0,
            uncertain_child_count=0,
            not_attempted_child_count=0,
            submitted_volume="10",
            partial=False,
        ),
    )

    state = SimpleNamespace(
        resolution=resolution,
        result=result,
        failure=None,
    )

    def execute(request):
        operation = request["operation"]

        if operation == "resolve_instrument":
            return state.resolution

        if operation == "ladder":
            if state.failure:
                raise state.failure

            return state.result

        raise AssertionError(
            "Unexpected backend operation: " + operation
        )

    desk.execute.side_effect = execute

    config = W.WebConfig(
        password="synthetic-ladder-password",
        hint="",
        host="127.0.0.1",
    )

    srv = W.WebTradeServer(
        ("127.0.0.1", 0), config
    )

    srv.desk = Mock(return_value=desk)
    srv.test_desk = desk
    srv.test_state = state

    thread = threading.Thread(
        target=srv.serve_forever,
        daemon=True,
    )

    thread.start()

    try:
        yield srv

    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def raw_http(server, method, path, cookie=None, form=None):
    conn = HTTPConnection(
        "127.0.0.1",
        server.server_address[1],
        timeout=10,
    )

    headers = {}
    body = None

    if cookie:
        headers["Cookie"] = cookie

    if form is not None:
        body = urlencode(form)

        headers["Content-Type"] = (
            "application/x-www-form-urlencoded"
        )

    try:
        conn.request(
            method, path, body=body, headers=headers
        )

        response = conn.getresponse()

        return (
            response.status,
            {
                k.lower(): v
                for k, v in response.getheaders()
            },
            response.read().decode("utf-8"),
        )

    finally:
        conn.close()

def http(server, method, path, cookie=None, form=None):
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



def hidden(body, name):
    match = re.search(
        r'name="' + re.escape(name) + r'" value="([^"]*)"',
        body,
    )

    assert match is not None, name

    return match.group(1)


def cookie_from(headers):
    return headers["set-cookie"].split(";", 1)[0]


def login(server):
    status, headers, body = http(
        server, "GET", "/login"
    )

    assert status == 200

    cookie = cookie_from(headers)

    status, headers, body = http(
        server,
        "POST",
        "/login",
        cookie,
        {
            "password": "synthetic-ladder-password",
            "csrf": hidden(body, "csrf"),
        },
    )

    assert status == 303

    cookie = cookie_from(headers)

    status, headers, body = http(
        server, "GET", "/", cookie
    )

    assert status == 200

    return cookie, hidden(body, "csrf")


def ladder_form(csrf, **changes):
    form = {
        "csrf": csrf,
        "exchange": "example",
        "account": "account1",
        "chain": "",
        "symbol": "BTCUSD",
        "side": "buy",
        "start_price": "46500",
        "end_price": "38000",
        "total_volume": "10",
        "order_count": "10",
        "distribution": "uniform",
    }

    form.update(changes)

    return form


def preview(server, cookie, csrf, **changes):
    return http(
        server,
        "POST",
        "/futures/ladder-preview",
        cookie,
        ladder_form(csrf, **changes),
    )


def reviewed(server):
    cookie, csrf = login(server)

    status, headers, body = preview(
        server, cookie, csrf
    )

    assert status == 200
    assert "/futures/ladder-confirm" in body

    return cookie, csrf, hidden(body, "confirmation")


def confirm(server, cookie, csrf, confirmation, **changes):
    form = {
        "csrf": csrf,
        "confirmation": confirmation,
    }

    form.update(changes)

    return http(
        server,
        "POST",
        "/futures/ladder-confirm",
        cookie,
        form,
    )


def writes(server):
    return [
        call.args[0]
        for call in server.test_desk.execute.call_args_list
        if call.args[0]["operation"] == "ladder"
    ]


def test_complete_ladder_flow(server):
    cookie, csrf, confirmation = reviewed(server)

    assert writes(server) == []

    status, headers, body = confirm(
        server, cookie, csrf, confirmation
    )

    assert status == 200
    assert "Backend reports verified ladder submission" in body

    submitted = writes(server)

    assert len(submitted) == 1
    assert submitted[0]["dry_run"] is False
    assert submitted[0]["symbol"] == "BTCUSD"
    assert submitted[0]["total_volume"] == "10"
    assert submitted[0]["order_count"] == "10"
    assert submitted[0]["distribution"] == "uniform"
    assert "_web_ladder_preview" not in submitted[0]


def test_confirmation_replay(server):
    cookie, csrf, confirmation = reviewed(server)

    assert confirm(
        server, cookie, csrf, confirmation
    )[0] == 200

    assert confirm(
        server, cookie, csrf, confirmation
    )[0] == 409

    assert len(writes(server)) == 1


def test_unauthenticated_preview(server):
    status, _, _ = preview(
        server, None, "invalid"
    )

    assert status == 403
    assert writes(server) == []


def test_unauthenticated_confirmation(server):
    cookie, csrf, confirmation = reviewed(server)

    status, _, _ = confirm(
        server, None, csrf, confirmation
    )

    assert status == 403
    assert writes(server) == []


def test_wrong_preview_csrf(server):
    cookie, csrf = login(server)

    status, _, _ = preview(
        server, cookie, "wrong-csrf"
    )

    assert status == 403
    assert writes(server) == []


def test_wrong_confirmation_csrf(server):
    cookie, csrf, confirmation = reviewed(server)

    status, _, _ = confirm(
        server, cookie, "wrong-csrf", confirmation
    )

    assert status == 403
    assert writes(server) == []


def test_cross_session_confirmation(server):
    cookie, csrf, confirmation = reviewed(server)

    other_cookie, other_csrf = login(server)

    status, _, _ = confirm(
        server,
        other_cookie,
        other_csrf,
        confirmation,
    )

    assert status == 409
    assert writes(server) == []


@pytest.mark.parametrize(
    "changes",
    [
        {"total_volume": "1000000"},
        {"symbol": "ETHUSD"},
        {"side": "sell"},
        {"dry_run": "true"},
        {"account": "other-account"},
    ],
)
def test_confirmation_tampering(server, changes):
    cookie, csrf, confirmation = reviewed(server)

    status, _, _ = confirm(
        server,
        cookie,
        csrf,
        confirmation,
        **changes,
    )

    assert status == 400
    assert writes(server) == []


def test_changed_preview(server):
    cookie, csrf, confirmation = reviewed(server)

    server.test_state.resolution.instrument[
        "price_increment"
    ] = "100"

    status, _, body = confirm(
        server, cookie, csrf, confirmation
    )

    assert status == 409
    assert "review again" in body
    assert writes(server) == []


def test_capability_removed(server):
    cookie, csrf, confirmation = reviewed(server)

    server.test_desk.capabilities.return_value = [
        "balance"
    ]

    status, _, _ = confirm(
        server, cookie, csrf, confirmation
    )

    assert status == 422
    assert writes(server) == []


def test_concurrent_confirmation(server):
    cookie, csrf, confirmation = reviewed(server)

    def submit(_):
        return confirm(
            server, cookie, csrf, confirmation
        )[0]

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(submit, range(8)))

    assert statuses.count(200) == 1
    assert statuses.count(409) == 7
    assert len(writes(server)) == 1


def test_timeout_no_resubmission(server):
    cookie, csrf, confirmation = reviewed(server)

    server.test_state.failure = TimeoutError(
        "synthetic exchange timeout"
    )

    status, _, body = confirm(
        server, cookie, csrf, confirmation
    )

    assert status == 502
    assert "uncertain" in body.lower()
    assert len(writes(server)) == 1

    assert confirm(
        server, cookie, csrf, confirmation
    )[0] == 409

    assert len(writes(server)) == 1


@pytest.mark.parametrize(
    "path",
    [
        "/futures/order-confirm",
        "/futures/order-edit",
        "/futures/cancel-confirm",
        "/futures/position-confirm",
    ],
)
def test_wrong_confirmation_route(server, path):
    cookie, csrf, confirmation = reviewed(server)

    status, _, _ = http(
        server,
        "POST",
        path,
        cookie,
        {
            "csrf": csrf,
            "confirmation": confirmation,
        },
    )

    assert status == 409
    assert writes(server) == []


def test_get_cannot_submit_ladder(server):
    cookie, csrf, confirmation = reviewed(server)

    status, _, _ = http(
        server,
        "GET",
        "/futures/ladder-confirm?"
        + urlencode({
            "csrf": csrf,
            "confirmation": confirmation,
        }),
        cookie,
    )

    assert status in {400, 404, 405}
    assert writes(server) == []


def test_new_preview_invalidates_previous(server):
    cookie, csrf, old_confirmation = reviewed(server)

    status, _, body = preview(
        server,
        cookie,
        csrf,
        distribution="half_gaussian",
    )

    assert status == 200

    new_confirmation = hidden(body, "confirmation")

    assert new_confirmation != old_confirmation

    assert confirm(
        server, cookie, csrf, old_confirmation
    )[0] == 409

    assert writes(server) == []

    assert confirm(
        server, cookie, csrf, new_confirmation
    )[0] == 200

    assert len(writes(server)) == 1

    assert writes(server)[0]["distribution"] == (
        "half_gaussian"
    )


def test_expired_confirmation(server):
    cookie, csrf, confirmation = reviewed(server)

    auth = server.auth

    with auth.lock:
        assert len(auth.order_previews) == 1

        key = next(iter(auth.order_previews))

        expected, expires, request = (
            auth.order_previews[key]
        )

        auth.order_previews[key] = (
            expected,
            auth.clock() - 1,
            request,
        )

    assert confirm(
        server, cookie, csrf, confirmation
    )[0] == 409

    assert writes(server) == []


def test_exceeds_order_cap(server):
    cookie, csrf = login(server)

    server.test_desk.ladder_max_orders_per_instrument.return_value = 5

    status, _, body = preview(
        server, cookie, csrf
    )

    assert status == 200
    assert "exceeds the advertised" in body
    assert "/futures/ladder-confirm" not in body
    assert writes(server) == []


def test_invalid_distribution(server):
    cookie, csrf = login(server)

    status, _, _ = preview(
        server,
        cookie,
        csrf,
        distribution="unsupported",
    )

    assert status == 422
    assert writes(server) == []


def test_invalid_order_count(server):
    cookie, csrf = login(server)

    status, _, _ = preview(
        server,
        cookie,
        csrf,
        order_count="1001",
    )

    assert status == 422
    assert writes(server) == []


def test_invalid_account(server):
    cookie, csrf = login(server)

    status, _, _ = preview(
        server,
        cookie,
        csrf,
        account="unknown",
    )

    assert status == 422
    assert writes(server) == []


def configure_mt5_http(server):
    desk = server.test_desk
    state = server.test_state

    desk.list_exchanges.return_value = ["mt5"]

    state.resolution.exchange = "mt5"
    state.result.exchange = "mt5"

    state.resolution.instrument.update({
        "contract_size": "100",
        "volume_step": "0.01",
        "volume_min": "0.01",
        "volume_max": "100",
        "base_asset": "BTC",
    })

    state.result.ladder.submitted_volume = "100"

    install_mt5_test_planner(
        desk, state.resolution.instrument
    )

    original_execute = desk.execute.side_effect

    def execute(request):
        if request["operation"] == "ladder":
            rejected = mt5_test_execution_rejection(
                request, state.resolution.instrument
            )

            if rejected is not None:
                return rejected

        return original_execute(request)

    desk.execute.side_effect = execute


def test_mt5_complete_http_ladder(server):
    from decimal import Decimal

    configure_mt5_http(server)

    cookie, csrf = login(server)

    status, _, body = preview(
        server,
        cookie,
        csrf,
        exchange="mt5",
        total_volume="100",
    )

    assert status == 200
    assert "Allocated lots" in body
    assert writes(server) == []

    confirmation = hidden(body, "confirmation")

    status, _, body = confirm(
        server, cookie, csrf, confirmation
    )

    assert status == 200
    assert "Backend reports verified ladder submission" in body
    assert "Submitted volume (underlying units)" in body

    submitted = writes(server)

    assert len(submitted) == 1

    live = submitted[0]

    assert live["exchange"] == "mt5"
    assert live["dry_run"] is False


    assert Decimal(live["total_volume"]) == Decimal("100")

    assert Decimal(
        live["confirmed_plan"]["instrument"]["contract_size"]
    ) == Decimal("100")

    server.test_desk.plan_ladder.assert_called_once()

    assert confirm(
        server, cookie, csrf, confirmation
    )[0] == 409

    assert len(writes(server)) == 1


def test_mt5_http_changed_contract(server):
    configure_mt5_http(server)

    cookie, csrf = login(server)

    status, _, body = preview(
        server,
        cookie,
        csrf,
        exchange="mt5",
        total_volume="100",
    )

    assert status == 200

    confirmation = hidden(body, "confirmation")

    server.test_state.resolution.instrument[
        "contract_size"
    ] = "10"

    status, _, _ = confirm(
        server, cookie, csrf, confirmation
    )

    assert status == 409
    # The agent receives the confirmed request and
    # rejects changed constraints before broker submission.
    assert len(writes(server)) == 1
    server.test_desk.plan_ladder.assert_called_once()


def test_mt5_http_rounded_volume_requires_confirmation(server):
    configure_mt5_http(server)

    cookie, csrf = login(server)

    status, _, body = preview(
        server,
        cookie,
        csrf,
        exchange="mt5",
        total_volume="100.5",
    )

    assert status == 200
    assert "/futures/ladder-confirm" in body
    assert "Allocated volume" in body
    assert "Unallocated volume" in body
    assert "100.5" in body
    assert "0.5" in body
    assert writes(server) == []



def test_ladder_progress_http_lifecycle(server):
    import time

    cookie, csrf, confirmation = reviewed(server)
    other_cookie, _ = login(server)

    entered = threading.Event()
    release = threading.Event()

    original = server.test_desk.execute.side_effect

    def execute(request):
        if request["operation"] != "ladder":
            return original(request)

        observer = request.get("on_progress")
        assert callable(observer)

        observer({
            "status": "submitting",
            "placed": 4,
            "total": 10,
            "confirmed_volume": "4",
        })

        entered.set()

        if not release.wait(timeout=10):
            raise TimeoutError("Synthetic test timeout")

        observer({
            "status": "verifying",
            "placed": 10,
            "total": 10,
        })

        return original(request)

    server.test_desk.execute.side_effect = execute

    try:
        status, headers, body = raw_http(
            server,
            "POST",
            "/futures/ladder-confirm",
            cookie=cookie,
            form={
                "csrf": csrf,
                "confirmation": confirmation,
            },
        )

        assert status == 303

        location = headers["location"]

        assert re.fullmatch(
            r"/ladder-progress/[0-9a-f]{32}",
            location,
        )

        assert entered.wait(timeout=5)

        for _ in range(3):
            status, headers, body = raw_http(
                server, "GET", location,
                cookie=cookie,
            )

            assert status == 200
            assert headers["refresh"] == "2"
            assert "<progress" in body
            assert "40.0%" in body
            assert "4/10" in body
            assert len(writes(server)) == 1

        # A different authenticated session cannot
        # inspect the owner's ladder.
        assert raw_http(
            server, "GET", location,
            cookie=other_cookie,
        )[0] == 404

        # An unauthenticated request is rejected.
        assert raw_http(
            server, "GET", location,
        )[0] == 403

        # The confirmation token is already consumed.
        assert raw_http(
            server,
            "POST",
            "/futures/ladder-confirm",
            cookie=cookie,
            form={
                "csrf": csrf,
                "confirmation": confirmation,
            },
        )[0] == 409

        assert len(writes(server)) == 1

    finally:
        release.set()

    deadline = time.monotonic() + 10

    while time.monotonic() < deadline:
        status, headers, body = raw_http(
            server, "GET", location,
            cookie=cookie,
        )

        if "refresh" not in headers:
            break

        time.sleep(0.02)
    else:
        pytest.fail("Ladder worker did not finish")

    assert status == 200
    assert "Backend reports verified ladder submission" in body
    assert len(writes(server)) == 1

    # Reloading the final result must not place orders.
    assert raw_http(
        server, "GET", location,
        cookie=cookie,
    )[0] == 200

    assert len(writes(server)) == 1
