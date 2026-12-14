from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import webtrade as W


SELECTION = {
    "exchange": "example",
    "account": "account1",
    "chain": "",
}


@pytest.fixture
def session():
    return SimpleNamespace(
        authenticated=True,
        csrf="test-csrf",
        expires=999999,
    )


@pytest.fixture
def desk():
    desk = Mock()
    desk.list_exchanges.return_value = ["example"]
    desk.list_accounts.return_value = ["account1"]
    desk.capabilities.return_value = ["new_order"]

    desk.execute.return_value = SimpleNamespace(
        operation="resolve_instrument",
        exchange="example",
        account="account1",
        success=True,
        instrument={
            "symbol": "BTC_USDT",
            "price_tick": "0.1",
            "size_step": "0.001",
        },
    )

    return desk


def test_instrument_menu(session, desk):
    status, body = W.discovery_page(
        session, "/futures", desk,
        "exchange=example&account=account1"
        "&operation=new_order",
    )

    assert status == 200
    for symbol in ("BTC", "ETH", "SOL", "HYPE"):
        assert 'value="' + symbol + '"' in body

    assert "Other instrument" in body
    assert "/futures/resolve" in body
    desk.execute.assert_not_called()


def test_native_resolution(desk):
    status, response = W.resolve_futures_instrument(
        desk, SELECTION, "BTC"
    )

    assert status == 200
    assert response.instrument["symbol"] == "BTC_USDT"

    desk.execute.assert_called_once_with({
        "operation": "resolve_instrument",
        "exchange": "example",
        "account": "account1",
        "symbol": "BTC",
    })


def test_resolved_page(session, desk):
    status, body = W.instrument_resolution_page(
        session, desk, SELECTION, "BTC"
    )

    assert status == 200
    assert "BTC_USDT" in body
    assert "Instrument resolved" in body
    assert "0.001" in body


@pytest.mark.parametrize("symbol", [
    "", " ", "<script>", "BTC USDT",
    "BTC\\nETH", "x" * 81,
])
def test_invalid_symbol(desk, symbol):
    status, response = W.resolve_futures_instrument(
        desk, SELECTION, symbol
    )

    assert status == 400
    assert response is None
    desk.execute.assert_not_called()


@pytest.mark.parametrize("symbol", [
    "BTC", "ZEC", "BTCUSDm", "BTC_USDT",
    "BTC/USDT-P", "xyz:XYZ",
])
def test_native_symbol_preserved(desk, symbol):
    status, _ = W.resolve_futures_instrument(
        desk, SELECTION, symbol
    )

    assert status == 200
    assert desk.execute.call_args.args[0]["symbol"] == symbol


def test_unknown_account(desk):
    status, _ = W.resolve_futures_instrument(
        desk,
        {**SELECTION, "account": "unknown"},
        "BTC",
    )

    assert status == 404
    desk.execute.assert_not_called()


def test_unsupported_exchange(desk):
    desk.capabilities.return_value = ["balance"]

    status, _ = W.resolve_futures_instrument(
        desk, SELECTION, "BTC"
    )

    assert status == 404
    desk.execute.assert_not_called()


def test_candidates(session, desk):
    desk.execute.return_value.instrument = {
        "candidates": [
            {"symbol": "BTCUSD"},
            {"symbol": "BTCUSDm"},
        ]
    }

    status, body = W.instrument_resolution_page(
        session, desk, SELECTION, "BTC"
    )

    assert status == 200
    assert "Matching instruments" in body
    assert "BTCUSDm" in body
    assert "Instrument resolved" not in body


def test_unresolved(session, desk):
    desk.execute.return_value.success = False
    desk.execute.return_value.instrument = None

    status, body = W.instrument_resolution_page(
        session, desk, SELECTION, "BTC"
    )

    assert status == 422
    assert "Instrument could not be resolved" in body


def test_exception_sanitized(session, desk):
    desk.execute.side_effect = RuntimeError(
        "synthetic-private-key"
    )

    status, body = W.instrument_resolution_page(
        session, desk, SELECTION, "BTC"
    )

    assert status == 502
    assert "synthetic-private-key" not in body


def test_response_identity(desk):
    desk.execute.return_value.account = "different"

    status, response = W.resolve_futures_instrument(
        desk, SELECTION, "BTC"
    )

    assert status == 502
    assert response is None
