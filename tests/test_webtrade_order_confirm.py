from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import webtrade as W


@pytest.fixture
def request_data():
    return {
        "operation": "new_order",
        "exchange": "example",
        "account": "account1",
        "symbol": "BTC",
        "side": "buy",
        "order_type": "limit",
        "volume": "0.1",
        "price": "58000",
    }


@pytest.fixture
def pending(request_data):
    now = [1000]
    auth = W.AuthStore(clock=lambda: now[0])

    token, session = auth.create(authenticated=True)

    auth.order_previews[token] = (
        "confirmation",
        now[0] + 300,
        dict(request_data),
    )

    return auth, token, session, now


def consume(pending, confirmation="confirmation", csrf=None):
    auth, token, session, _ = pending

    return W.consume_order_preview(
        auth,
        token,
        session.csrf if csrf is None else csrf,
        confirmation,
    )


def test_confirmation_consumed_once(pending, request_data):
    status, _, request = consume(pending)

    assert status == 200
    assert request == request_data

    assert consume(pending)[0] == 409


def test_wrong_confirmation(pending):
    assert consume(pending, "wrong")[0] == 409
    assert consume(pending)[0] == 200


def test_wrong_csrf(pending):
    assert consume(pending, csrf="wrong")[0] == 403
    assert consume(pending)[0] == 200


def test_expired_confirmation(pending):
    pending[3][0] += 301

    assert consume(pending)[0] == 409


def test_logout_invalidates_confirmation(pending):
    auth, token, session, _ = pending

    assert auth.logout(token, session.csrf)
    assert consume(pending)[0] == 403


def test_other_session_cannot_confirm(pending):
    auth, _, _, _ = pending

    other, session = auth.create(authenticated=True)

    status, _, request = W.consume_order_preview(
        auth, other, session.csrf, "confirmation"
    )

    assert status == 409
    assert request is None
    assert consume(pending)[0] == 200


def test_concurrent_confirmation(pending):
    with ThreadPoolExecutor(max_workers=12) as pool:
        statuses = list(
            pool.map(
                lambda _: consume(pending)[0],
                range(30),
            )
        )

    assert statuses.count(200) == 1
    assert statuses.count(409) == 29


@pytest.fixture
def desk():
    d = Mock()

    d.execute.return_value = SimpleNamespace(
        operation="new_order",
        exchange="example",
        account="account1",
        success=True,
        order=SimpleNamespace(
            status="success",
            verified=True,
            submitted_volume="0.1",
            submitted_price="58000",
            exchange_order_id="test-order",
        ),
    )

    return d


def test_live_execution_exact_request(desk, request_data):
    outcome, order = W.execute_confirmed_futures_order(
        desk, request_data
    )

    assert outcome == "verified"
    assert order.exchange_order_id == "test-order"

    desk.execute.assert_called_once_with({
        **request_data,
        "dry_run": False,
    })

    assert "dry_run" not in request_data


@pytest.mark.parametrize("verified", [False, None])
def test_unverified_submission(desk, request_data, verified):
    desk.execute.return_value.order.verified = verified

    outcome, order = W.execute_confirmed_futures_order(
        desk, request_data
    )

    assert outcome == "unverified"
    assert order is not None
    assert desk.execute.call_count == 1


@pytest.mark.parametrize("status", [
    "dry_run", "preview", "built",
    "simulated", "failed", "error", "rejected",
])
def test_invalid_execution_status(desk, request_data, status):
    desk.execute.return_value.order.status = status

    assert W.execute_confirmed_futures_order(
        desk, request_data
    ) == ("uncertain", None)

    assert desk.execute.call_count == 1


@pytest.mark.parametrize("field,value", [
    ("operation", "balance"),
    ("exchange", "other"),
    ("account", "other"),
    ("success", False),
    ("order", None),
])
def test_invalid_response(desk, request_data, field, value):
    setattr(desk.execute.return_value, field, value)

    assert W.execute_confirmed_futures_order(
        desk, request_data
    ) == ("uncertain", None)

    assert desk.execute.call_count == 1


def test_timeout_never_retries(desk, request_data):
    desk.execute.side_effect = TimeoutError("private detail")

    assert W.execute_confirmed_futures_order(
        desk, request_data
    ) == ("uncertain", None)

    assert desk.execute.call_count == 1


def test_market_order_no_price(desk, request_data):
    request_data["order_type"] = "market"
    request_data.pop("price")

    W.execute_confirmed_futures_order(
        desk, request_data
    )

    sent = desk.execute.call_args.args[0]

    assert sent["order_type"] == "market"
    assert "price" not in sent
    assert sent["dry_run"] is False


def test_confirmation_form(pending, request_data):
    session = pending[2]

    body = W.order_preview_page(
        session, request_data, "confirmation"
    )

    assert "Confirm Live Order" in body
    assert 'action="/futures/order-confirm"' in body
    assert 'name="confirmation"' in body
    assert 'name="csrf"' in body
    assert 'name="volume"' not in body
    assert 'name="price"' not in body


@pytest.mark.parametrize("outcome,heading", [
    ("verified", "Order submitted and verified"),
    ("unverified", "verification pending"),
    ("uncertain", "Order outcome uncertain"),
])
def test_result_screen(
    pending, request_data, desk, outcome, heading
):
    order = (
        None if outcome == "uncertain"
        else desk.execute.return_value.order
    )

    body = W.futures_order_result_page(
        pending[2], request_data, outcome, order
    )

    assert heading in body
    assert "Check positions and orders" in body
    assert "/futures/order-confirm" not in body


def test_uncertain_confirmation_cannot_be_replayed(
    pending, desk
):
    status, _, request = consume(pending)
    assert status == 200

    desk.execute.side_effect = TimeoutError()

    assert W.execute_confirmed_futures_order(
        desk, request
    ) == ("uncertain", None)

    assert consume(pending)[0] == 409
    assert desk.execute.call_count == 1
