from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import webtrade as W

from plugins.trade.canonical import (
    CanonicalBalance,
    CanonicalPortfolioSummary,
    CanonicalPosition,
    CanonicalOrderGroup,
    make_success,
    make_failure,
)


def desk_response(response):
    desk = Mock()
    desk.execute.return_value = response
    return desk


def position(**changes):
    values = dict(
        symbol="BTC",
        side="LONG",
        size="0.25",
        entry_price="60000",
        pnl="125.50",
        tp="65000",
        sl=None,
        mark="60502",
    )
    values.update(changes)
    return CanonicalPosition(**values)


def group(**changes):
    values = dict(
        symbol="BTC",
        side="BUY",
        order_count=20,
        total_size="0.5",
        vwap="58000",
        min_price="56000",
        max_price="60000",
    )
    values.update(changes)
    return CanonicalOrderGroup(**values)


def response(operation, **kwargs):
    return make_success(
        operation, "example", "account1", **kwargs
    )


def read(desk, operation):
    return W.futures_read_page(
        desk, "example", "account1", "", operation
    )


@pytest.fixture
def discovery_desk():
    desk = Mock()
    desk.list_exchanges.return_value = ["example"]
    desk.list_accounts.return_value = ["account1"]
    desk.capabilities.return_value = [
        "balance", "positions_orders", "new_order", "ladder"
    ]
    desk.execute.return_value = response(
        "balance",
        balance=CanonicalBalance("123.45", "USDC"),
    )
    return desk


@pytest.fixture
def session():
    return SimpleNamespace(
        authenticated=True,
        csrf="synthetic-csrf",
        expires=999999,
    )


def test_balance():
    desk = desk_response(response(
        "balance",
        balance=CanonicalBalance("1234.56", "USDC"),
    ))
    status, body = read(desk, "balance")

    assert status == 200
    assert "1234.56 USDC" in body
    desk.execute.assert_called_once_with({
        "operation": "balance",
        "exchange": "example",
        "account": "account1",
    })


@pytest.mark.parametrize("unit", [
    "USDC", "USDT", "RUSD", "USD", "USDG"
])
def test_preserve_currency(unit):
    desk = desk_response(response(
        "balance",
        balance=CanonicalBalance("99.01", unit),
    ))
    status, body = read(desk, "balance")
    assert status == 200
    assert "99.01 " + unit in body


def test_portfolio_summary():
    desk = desk_response(response(
        "balance",
        balance=CanonicalBalance("1000", "USDC"),
        portfolio_summary=CanonicalPortfolioSummary(
            account_value="1200",
            withdrawable="800",
            margin_used="400",
            total_position_value="5000",
        ),
    ))
    status, body = read(desk, "balance")
    assert status == 200
    for value in ("1200", "800", "400", "5000"):
        assert value in body


def test_positions_and_groups():
    desk = desk_response(response(
        "positions_orders",
        positions=[position()],
        open_order_count=20,
        order_groups=[group()],
    ))
    status, body = read(desk, "positions_orders")
    assert status == 200

    for value in (
        "🔵 LONG", "🔵 BUY", "BTC",
        "0.25", "60000", "60502",
        "🟢 +125.50", "65000",
        "20", "0.5", "58000", "56000",
    ):
        assert value in body

    desk.execute.assert_called_once_with({
        "operation": "positions_orders",
        "exchange": "example",
        "account": "account1",
    })


def test_short_and_negative_pnl():
    body = W.futures_positions([
        position(side="SHORT", pnl="-12.50")
    ])
    assert "🔴 SHORT" in body
    assert "🔴 -12.50" in body


def test_sell_group():
    body = W.futures_order_groups(response(
        "positions_orders",
        open_order_count=20,
        order_groups=[group(side="SELL")],
    ))
    assert "🔴 SELL" in body


def test_protection_group_not_merged():
    body = W.futures_order_groups(response(
        "positions_orders",
        open_order_count=2,
        order_groups=[
            group(side="SELL", display_type="TP",
                  reduce_only=True),
            group(side="SELL", display_type="SL",
                  reduce_only=True),
        ],
    ))
    assert "SELL BTC TP" in body
    assert "SELL BTC SL" in body
    assert body.count("Reduce only") == 2


def test_missing_mark_not_fabricated():
    body = W.futures_positions([position(mark=None)])
    assert "Mark:</strong> —" in body


def test_missing_ticket_count_not_fabricated():
    body = W.futures_positions([position(count=None)])
    assert "Tickets:" not in body


def test_ticket_count_preserved():
    body = W.futures_positions([position(count=12)])
    assert "Tickets:</strong> 12" in body


def test_empty_account():
    desk = desk_response(response(
        "positions_orders",
        positions=[],
        open_order_count=0,
        order_groups=[],
    ))
    status, body = read(desk, "positions_orders")
    assert status == 200
    assert "No open positions." in body
    assert "No open orders." in body


def test_missing_data_not_zero():
    desk = desk_response(response("positions_orders"))
    status, body = read(desk, "positions_orders")
    assert status == 200
    assert "Position data unavailable." in body
    assert "Order details unavailable." in body
    assert "Open orders:</strong> —" in body


@pytest.mark.parametrize("value", [
    None, "", "NaN", "Infinity", "-Infinity", "unknown"
])
def test_invalid_pnl(value):
    assert W.read_pnl(value) == "—"


def test_html_escaping():
    body = W.futures_positions([
        position(symbol="<script>alert(1)</script>")
    ])
    assert "<script>" not in body
    assert "&lt;script&gt;" in body


def test_backend_exception_not_exposed():
    desk = Mock()
    desk.execute.side_effect = RuntimeError(
        "private_key=synthetic-secret"
    )
    status, body = read(desk, "balance")
    assert status == 502
    assert "synthetic-secret" not in body


def test_failure_response_not_exposed():
    desk = desk_response(make_failure(
        "balance", "example", "account1",
        "FAILED", "synthetic-secret",
    ))
    status, body = read(desk, "balance")
    assert status == 502
    assert "synthetic-secret" not in body


def test_missing_balance():
    desk = desk_response(response("balance"))
    status, body = read(desk, "balance")
    assert status == 502
    assert "Balance unavailable" in body


@pytest.mark.parametrize("operation", [
    "new_order", "ladder", "cancel_orders",
    "close_position", "set_tp", "set_sl",
])
def test_write_operation_rejected(operation):
    desk = Mock()
    status, body = read(desk, operation)
    assert status == 400
    desk.execute.assert_not_called()


def test_wrong_account_response():
    desk = desk_response(make_success(
        "balance", "example", "another-account",
        balance=CanonicalBalance("100", "USDC"),
    ))
    status, body = read(desk, "balance")
    assert status == 502
    assert "100 USDC" not in body


def test_discovery_menu(discovery_desk, session):
    status, body = W.discovery_page(
        session, "/futures", discovery_desk,
        "exchange=example&account=account1",
    )
    assert status == 200
    assert "operation=balance" in body
    assert "operation=positions_orders" in body
    assert "operation=new_order" not in body
    assert "operation=ladder" not in body
    discovery_desk.execute.assert_not_called()


def test_discovery_balance(discovery_desk, session):
    status, body = W.discovery_page(
        session, "/futures", discovery_desk,
        "exchange=example&account=account1&operation=balance",
    )
    assert status == 200
    assert "123.45 USDC" in body
    assert "Refresh" in body
    assert "Back to operations" in body
    discovery_desk.execute.assert_called_once()


def test_unsupported_capability(discovery_desk, session):
    discovery_desk.capabilities.return_value = ["ladder"]

    status, body = W.discovery_page(
        session, "/futures", discovery_desk,
        "exchange=example&account=account1&operation=balance",
    )
    assert status == 404
    discovery_desk.execute.assert_not_called()


@pytest.mark.parametrize("query", [
    "operation=balance",
    "exchange=example&operation=balance",
    "exchange=example&account=account1&operation=new_order",
    "exchange=example&account=account1&operation=ladder",
    "exchange=example&account=account1&operation=balance&operation=balance",
])
def test_invalid_operation_query(
    discovery_desk, session, query
):
    status, body = W.discovery_page(
        session, "/futures", discovery_desk, query
    )
    assert status == 400
    discovery_desk.execute.assert_not_called()


def test_unknown_account(discovery_desk, session):
    status, body = W.discovery_page(
        session, "/futures", discovery_desk,
        "exchange=example&account=unknown&operation=balance",
    )
    assert status == 404
    discovery_desk.execute.assert_not_called()


def test_spot_unchanged(discovery_desk, session):
    status, body = W.discovery_page(
        session, "/spot", discovery_desk,
        "exchange=example&account=account1",
    )
    assert status == 200
    assert "operation=balance" not in body
    discovery_desk.execute.assert_not_called()


def test_spot_operation_rejected(discovery_desk, session):
    status, body = W.discovery_page(
        session, "/spot", discovery_desk,
        "exchange=example&account=account1&operation=balance",
    )
    assert status == 400
    discovery_desk.execute.assert_not_called()
