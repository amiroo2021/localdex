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
        "balance", "orders", "new_order", "ladder"
    ]

    d.execute.return_value = SimpleNamespace(
        success=True,
        operation="balance",
        exchange="example",
        account="account1",
        balance=SimpleNamespace(
            value="12345.67",
            unit="USDC",
        ),
    )

    return d


@pytest.fixture
def session():
    return SimpleNamespace(
        authenticated=True,
        csrf="synthetic-csrf",
        expires=9999999999,
    )


def read(desk, **changes):
    params = {
        "exchange": "example",
        "account": "account1",
        "chain": "",
        "operation": "balance",
    }

    params.update(changes)

    return W.spot_read_page(desk, **params)


def test_spot_balance(desk):
    status, body = read(desk)

    assert status == 200
    assert "Spot Balance" in body
    assert "12,345.67 USDC" in body

    desk.execute.assert_called_once_with({
        "operation": "balance",
        "exchange": "example",
        "account": "account1",
    })


def test_spot_balance_zero(desk):
    desk.execute.return_value.balance.value = "0.00"

    status, body = read(desk)

    assert status == 200
    assert "0.00 USDC" in body


def test_spot_native_currency(desk):
    desk.execute.return_value.balance.unit = "USDT"

    status, body = read(desk)

    assert status == 200
    assert "12,345.67 USDT" in body


def test_spot_chain_preserved(desk):
    desk.list_accounts.return_value = [{
        "account": "account1",
        "label": "Account 1",
        "chain": "ethereum",
    }]

    status, body = read(
        desk, chain="ethereum"
    )

    assert status == 200

    assert desk.execute.call_args.args[0]["chain"] == (
        "ethereum"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"exchange": "unknown"},
        {"account": "unknown"},
        {"chain": "unknown"},
        {"operation": "new_order"},
        {"operation": "ladder"},
        {"operation": "cancel_orders"},
    ],
)
def test_invalid_spot_selection(desk, changes):
    status, body = read(desk, **changes)

    assert status == 404
    desk.execute.assert_not_called()


def test_spot_missing_capability(desk):
    desk.capabilities.return_value = ["orders"]

    status, body = read(desk)

    assert status == 404
    desk.execute.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [
        ("operation", "orders"),
        ("exchange", "other"),
        ("account", "other"),
        ("success", False),
        ("balance", None),
    ],
)
def test_invalid_spot_response(desk, field, value):
    setattr(desk.execute.return_value, field, value)

    status, body = read(desk)

    assert status == 502
    assert "12,345.67" not in body


@pytest.mark.parametrize(
    "value",
    ["NaN", "Infinity", "-Infinity", "invalid"],
)
def test_invalid_spot_balance_value(desk, value):
    desk.execute.return_value.balance.value = value

    status, body = read(desk)

    assert status == 502


def test_spot_balance_html_escaping(desk):
    desk.execute.return_value.balance.unit = (
        "<script>alert(1)</script>"
    )

    status, body = read(desk)

    assert status == 200
    assert "<script>" not in body
    assert "&lt;script&gt;" in body


def test_spot_backend_exception_sanitized(desk):
    desk.execute.side_effect = RuntimeError(
        "synthetic-secret-token"
    )

    status, body = read(desk)

    assert status == 502
    assert "synthetic-secret-token" not in body


def test_spot_menu_balance_enabled(session, desk):
    status, body = W.discovery_page(
        session,
        "/spot",
        desk,
        "exchange=example&account=account1",
    )

    assert status == 200
    assert "operation=balance" in body

    desk.execute.assert_not_called()


def test_spot_balance_discovery_route(session, desk):
    status, body = W.discovery_page(
        session,
        "/spot",
        desk,
        "exchange=example&account=account1&operation=balance",
    )

    assert status == 200
    assert "12,345.67 USDC" in body
    assert "Refresh" in body

    desk.execute.assert_called_once()


def test_spot_ladder_missing_resolution_capability(session, desk):
    status, body = W.discovery_page(
        session,
        "/spot",
        desk,
        "exchange=example&account=account1&operation=ladder",
    )

    assert status == 404

    desk.execute.assert_not_called()


def configure_holdings(desk):
    desk.execute.return_value.data = {
        "assets": [
            {
                "asset": "USDC",
                "free": "10000.123456",
                "locked": "2345.55",
                "total": "12345.673456",
            },
            {
                "asset": "USOL",
                "display_asset": "SOL",
                "free": "10.125",
                "locked": "2.5",
                "total": "12.625",
            },
        ],
        "nonzero_asset_count": 2,
    }


def configure_orders(desk):
    configure_holdings(desk)

    balance = desk.execute.return_value

    orders = SimpleNamespace(
        success=True,
        operation="orders",
        exchange="example",
        account="account1",
        open_order_count=5,
        order_groups=[
            SimpleNamespace(
                symbol="SOLUSDC",
                side="BUY",
                display_type="LIMIT",
                order_count=3,
                total_size="15",
                vwap="125.5",
                min_price="120",
                max_price="130",
            ),
            SimpleNamespace(
                symbol="SOLUSDC",
                side="SELL",
                display_type="LIMIT",
                order_count=2,
                total_size="5",
                vwap="150",
                min_price="145",
                max_price="155",
            ),
        ],
        data={
            "orders": [
                {
                    "display_symbol": "SOL/USDC",
                    "base_asset": "SOL",
                    "quote_asset": "USDC",
                },
            ],
        },
    )

    def execute(request):
        if request["operation"] == "balance":
            return balance

        if request["operation"] in {
            "orders", "open_orders"
        }:
            orders.operation = request["operation"]
            return orders

        raise AssertionError("Unexpected operation")

    desk.execute.side_effect = execute

    return balance, orders


def holdings(desk):
    return read(desk, operation="holdings_orders")


def test_spot_combined_holdings_orders(desk):
    configure_orders(desk)

    status, body = holdings(desk)

    assert status == 200
    assert "Asset Holdings" in body
    assert "SOL (USOL)" in body
    assert "10,000.123456" in body
    assert "12.625" in body
    assert "Open orders: 5" in body
    assert "🔵 BUY" in body
    assert "🔴 SELL" in body
    assert "15 SOL" in body
    assert "125.5 USDC" in body

    assert [
        call.args[0]["operation"]
        for call in desk.execute.call_args_list
    ] == ["balance", "orders"]


def test_spot_balance_full_precision_assets(desk):
    configure_holdings(desk)

    status, body = read(desk)

    assert status == 200
    assert "10,000.123456" in body
    assert "12,345.673456" in body


def test_spot_balance_only_agent(desk):
    configure_holdings(desk)

    desk.capabilities.return_value = ["balance"]

    status, body = holdings(desk)

    assert status == 200
    assert "Asset Holdings" in body
    assert "not supported" in body
    assert "Open orders: 0" not in body

    desk.execute.assert_called_once()


def test_spot_open_orders_alias(desk):
    configure_orders(desk)

    desk.capabilities.return_value = [
        "balance", "open_orders"
    ]

    status, body = holdings(desk)

    assert status == 200
    assert "Open orders: 5" in body

    assert desk.execute.call_args.args[0][
        "operation"
    ] == "open_orders"


def test_spot_empty_holdings(desk):
    balance, orders = configure_orders(desk)

    balance.data = {
        "assets": [],
        "nonzero_asset_count": 0,
    }

    status, body = holdings(desk)

    assert status == 200
    assert "No nonzero assets reported" in body


def test_spot_empty_orders(desk):
    balance, orders = configure_orders(desk)

    orders.open_order_count = 0
    orders.order_groups = []
    orders.data = {"orders": []}

    status, body = holdings(desk)

    assert status == 200
    assert "No open orders reported" in body


def test_spot_missing_orders_not_zero(desk):
    balance, orders = configure_orders(desk)

    orders.open_order_count = None
    orders.order_groups = None
    orders.data = None

    status, body = holdings(desk)

    assert status == 200
    assert "Open orders unavailable" in body
    assert "Open orders: 0" not in body


def test_spot_partial_read_failure(desk):
    balance, orders = configure_orders(desk)

    orders.success = False

    status, body = holdings(desk)

    assert status == 200
    assert "Asset Holdings" in body
    assert "Open orders unavailable" in body


def test_spot_holdings_failure_orders_available(desk):
    balance, orders = configure_orders(desk)

    balance.success = False

    status, body = holdings(desk)

    assert status == 200
    assert "Holdings unavailable" in body
    assert "Open orders: 5" in body


def test_spot_both_reads_failed(desk):
    balance, orders = configure_orders(desk)

    balance.success = False
    orders.success = False

    status, body = holdings(desk)

    assert status == 502


def test_spot_truncated_assets_notice(desk):
    balance, orders = configure_orders(desk)

    balance.data["nonzero_asset_count"] = 55

    status, body = holdings(desk)

    assert status == 200
    assert "Showing 2 of 55" in body


def test_spot_order_count_derived_from_groups(desk):
    balance, orders = configure_orders(desk)

    orders.open_order_count = None

    status, body = holdings(desk)

    assert status == 200
    assert "Open orders: 5" in body


def test_spot_inconsistent_order_count(desk):
    balance, orders = configure_orders(desk)

    orders.open_order_count = 1

    status, body = holdings(desk)

    assert status == 200
    assert "Open orders unavailable" in body


def test_spot_raw_order_fallback(desk):
    balance, orders = configure_orders(desk)

    orders.order_groups = []
    orders.open_order_count = 1

    orders.data = {
        "orders": [
            {
                "symbol": "BTCUSDC",
                "side": "BUY",
                "origQty": "0.125",
                "price": "45000",
                "status": "NEW",
            }
        ]
    }

    status, body = holdings(desk)

    assert status == 200
    assert "BTCUSDC" in body
    assert "0.125" in body
    assert "45,000" in body
    assert "🔵 BUY" in body


@pytest.mark.parametrize(
    "value",
    ["NaN", "Infinity", "-1", None, "invalid"],
)
def test_spot_invalid_asset_quantity(desk, value):
    balance, orders = configure_orders(desk)

    balance.data["assets"][0]["free"] = value

    status, body = holdings(desk)

    assert status == 200
    assert "Holdings unavailable" in body


def test_spot_holdings_html_escaping(desk):
    balance, orders = configure_orders(desk)

    balance.data["assets"][0]["asset"] = (
        "<script>alert(1)</script>"
    )

    status, body = holdings(desk)

    assert status == 200
    assert "<script>" not in body
    assert "&lt;script&gt;" in body


def test_spot_holdings_unknown_account(desk):
    status, body = read(
        desk,
        operation="holdings_orders",
        account="unknown",
    )

    assert status == 404
    desk.execute.assert_not_called()


def test_spot_holdings_menu(session, desk):
    status, body = W.discovery_page(
        session,
        "/spot",
        desk,
        "exchange=example&account=account1",
    )

    assert status == 200
    assert "operation=holdings_orders" in body

    desk.execute.assert_not_called()


def test_spot_holdings_discovery(session, desk):
    configure_orders(desk)

    status, body = W.discovery_page(
        session,
        "/spot",
        desk,
        "exchange=example&account=account1"
        "&operation=holdings_orders",
    )

    assert status == 200
    assert "Asset Holdings" in body
    assert "Open orders: 5" in body
    assert "Refresh" in body


def test_spot_balance_only_menu(session, desk):
    desk.capabilities.return_value = ["balance"]

    status, body = W.discovery_page(
        session,
        "/spot",
        desk,
        "exchange=example&account=account1",
    )

    assert status == 200
    assert "operation=holdings_orders" in body
