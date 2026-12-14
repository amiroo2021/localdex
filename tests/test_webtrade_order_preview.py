from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import webtrade as W


@pytest.fixture
def desk():
    d = Mock()
    d.list_exchanges.return_value = ["example"]
    d.list_accounts.return_value = ["account1"]
    d.capabilities.return_value = [
        "new_order", "market_order"
    ]
    d.execute.return_value = SimpleNamespace(
        operation="resolve_instrument",
        exchange="example",
        account="account1",
        success=True,
        instrument={"symbol": "BTC"},
    )
    return d


@pytest.fixture
def form():
    return {
        "csrf": "test",
        "exchange": "example",
        "account": "account1",
        "chain": "",
        "symbol": "BTC",
        "side": "buy",
        "order_type": "limit",
        "volume": "0.1",
        "price": "58000",
    }


@pytest.fixture
def session():
    return W.Session(
        authenticated=True,
        csrf="test",
        expires=999999,
    )


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_limit_order(desk, form, side):
    form["side"] = side

    request = W.prepare_futures_order(desk, form)

    assert request == {
        "operation": "new_order",
        "exchange": "example",
        "account": "account1",
        "symbol": "BTC",
        "side": side,
        "order_type": "limit",
        "volume": "0.1",
        "price": "58000",
    }

    assert desk.execute.call_count == 1
    assert desk.execute.call_args.args[0][
        "operation"
    ] == "resolve_instrument"


def test_market_order(desk, form):
    form["order_type"] = "market"
    form["price"] = ""

    request = W.prepare_futures_order(desk, form)

    assert request["order_type"] == "market"
    assert "price" not in request


def test_market_not_supported(desk, form):
    desk.capabilities.return_value = ["new_order"]
    form["order_type"] = "market"
    form["price"] = ""

    with pytest.raises(ValueError):
        W.prepare_futures_order(desk, form)


@pytest.mark.parametrize("field,value", [
    ("side", "invalid"),
    ("order_type", "stop"),
    ("volume", "0"),
    ("volume", "-1"),
    ("volume", "NaN"),
    ("volume", "Infinity"),
    ("volume", "1e99999"),
    ("volume", ""),
    ("price", "0"),
    ("price", "-10"),
    ("price", "NaN"),
    ("price", ""),
])
def test_invalid_order(desk, form, field, value):
    form[field] = value

    with pytest.raises(ValueError):
        W.prepare_futures_order(desk, form)

    desk.execute.assert_not_called()


def test_market_with_price_rejected(desk, form):
    form["order_type"] = "market"

    with pytest.raises(ValueError):
        W.prepare_futures_order(desk, form)

    desk.execute.assert_not_called()


def test_changed_instrument_rejected(desk, form):
    desk.execute.return_value.instrument = {
        "symbol": "ETH"
    }

    with pytest.raises(ValueError):
        W.prepare_futures_order(desk, form)


def test_ambiguous_instrument_rejected(desk, form):
    desk.execute.return_value.instrument = {
        "symbol": "BTC",
        "candidates": ["BTC", "BTC_USDT"],
    }

    with pytest.raises(ValueError):
        W.prepare_futures_order(desk, form)


def test_order_form(desk, form, session):
    selection = {
        key: form[key]
        for key in ("exchange", "account", "chain")
    }

    body = W.order_entry_form(
        session, desk, selection, {"symbol": "BTC"}
    )

    assert "BUY / LONG" in body
    assert "SELL / SHORT" in body
    assert "Review order" in body
    assert 'value="market"' in body

    desk.execute.assert_not_called()


def test_limit_only_form(desk, form, session):
    desk.capabilities.return_value = ["new_order"]

    selection = {
        key: form[key]
        for key in ("exchange", "account", "chain")
    }

    body = W.order_entry_form(
        session, desk, selection, {"symbol": "BTC"}
    )

    assert 'value="market"' not in body


def test_preview_is_not_submission(desk, form, session):
    request = W.prepare_futures_order(desk, form)
    body = W.order_preview_page(session, request)

    assert "Confirm New Order" in body
    assert "58000" in body
    assert "not yet enabled" in body
    assert "disabled" in body

    assert desk.execute.call_count == 1


def test_preview_revoked_on_logout():
    auth = W.AuthStore()
    token, session = auth.create(authenticated=True)

    auth.order_previews[token] = (
        "confirmation-token",
        auth.clock() + 300,
        {"symbol": "BTC"},
    )

    assert auth.logout(token, session.csrf)
    assert token not in auth.order_previews


def test_preview_expiration():
    now = [1000]
    auth = W.AuthStore(clock=lambda: now[0])
    token, _ = auth.create(authenticated=True)

    auth.order_previews[token] = (
        "confirmation-token",
        now[0] + 300,
        {"symbol": "BTC"},
    )

    now[0] += 301
    auth.get(token)

    assert token not in auth.order_previews


def test_preview_is_session_local():
    auth = W.AuthStore()
    first, _ = auth.create(authenticated=True)
    second, _ = auth.create(authenticated=True)

    auth.order_previews[first] = (
        "confirmation-token",
        auth.clock() + 300,
        {"symbol": "BTC"},
    )

    assert second not in auth.order_previews


def test_canonical_metadata():
    from dataclasses import dataclass

    @dataclass
    class Instrument:
        symbol: str
        price_increment: str
        size_increment: str

    response = SimpleNamespace(
        instrument=Instrument(
            "BTC", "0.1", "0.001"
        ),
        data={"bid": "58000", "ask": "58001"},
    )

    info = W.instrument_info(response)

    assert info["symbol"] == "BTC"
    assert info["price_increment"] == "0.1"
    assert info["size_increment"] == "0.001"
    assert info["bid"] == "58000"
    assert info["ask"] == "58001"
