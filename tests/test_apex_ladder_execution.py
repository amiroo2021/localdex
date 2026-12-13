from decimal import Decimal as D

import pytest

from plugins.trade.agents import x_apex_agent as apex
from plugins.trade.ladder_math import (
    build_ladder_prices,
    allocate_constrained_ladder_sizes,
)


class FakeClient:
    def __init__(self):
        self.accountV3 = {
            "id": "123",
            "spotAccount": {
                "defaultSubAccountId": "0",
            },
            "contractAccount": {
                "takerFeeRate": "0.0005",
                "makerFeeRate": "0.0002",
            },
        }
        self.batches = []
        self.serial_orders = []
        self.next_oid = 10000

    def set_default_account_type(self, account_type):
        pass

    def configs_v3(self):
        return {}

    def get_account_v3(self):
        return self.accountV3

    def create_batch_orders_v3(self, models):
        self.batches.append(list(models))

        rows = []

        for model in models:
            self.next_oid += 1
            rows.append({"orderId": self.next_oid})

        return {"data": rows}

    def create_order_v3(self, **kwargs):
        self.serial_orders.append(dict(kwargs))
        self.next_oid += 1

        return {
            "data": {"orderId": self.next_oid}
        }


def setup_exchange(monkeypatch, meta, stock=False):
    client = FakeClient()

    monkeypatch.setattr(
        apex,
        "_resolve_credentials",
        lambda account: (
            {"account": "TEST"}, None
        ),
    )

    monkeypatch.setattr(
        apex,
        "_client_for_credentials",
        lambda credentials: client,
    )

    monkeypatch.setattr(
        apex,
        "_apex_fetch_supported_markets",
        lambda client: [meta],
    )

    monkeypatch.setattr(
        apex,
        "_apex_resolve_symbol",
        lambda symbol, markets: meta,
    )

    monkeypatch.setattr(
        apex,
        "_apex_prepare_trading_context",
        lambda client, symbol: (
            "stock" if stock else "primary"
        ),
    )

    monkeypatch.setattr(
        apex,
        "_apex_is_stock_symbol",
        lambda client, symbol: stock,
    )

    return client


@pytest.mark.parametrize("distribution", [
    "uniform",
    "half_gaussian",
    "gaussian",
])
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("stock", [False, True])
def test_complete_apex_execution(
    monkeypatch, distribution, side, stock
):
    if stock:
        meta = {
            "symbol": "XAU-USDT",
            "tickSize": "0.01",
            "stepSize": "0.001",
            "minOrderSize": "0.001",
            "maxOrderSize": "30",
        }
        low, high, total = "3000", "3001", "10"
    else:
        meta = {
            "symbol": "SOL-USDT",
            "tickSize": "0.01",
            "stepSize": "0.1",
            "minOrderSize": "0.1",
            "maxOrderSize": "5000",
        }
        low, high, total = "50", "51", "1000"

    client = setup_exchange(
        monkeypatch, meta, stock=stock
    )

    start, end = (
        (high, low)
        if side == "buy"
        else (low, high)
    )

    count = 500

    request = {
        "operation": "ladder",
        "account": "TEST",
        "symbol": meta["symbol"],
        "side": side,
        "distribution": distribution,
        "order_count": count,
        "total_volume": total,
        "start_price": start,
        "end_price": end,
        "dry_run": False,
    }

    response = apex._execute_ladder(request)

    assert response.success, response

    expected_prices = build_ladder_prices(
        start_price=D(start),
        end_price=D(end),
        order_count=count,
        price_increment=D(meta["tickSize"]),
    )

    expected_sizes = allocate_constrained_ladder_sizes(
        prices=expected_prices,
        total_volume=D(total),
        size_increment=D(meta["stepSize"]),
        distribution=distribution,
        min_qty=D(meta["minOrderSize"]),
        max_qty=D(meta["maxOrderSize"]),
        min_notional=D("10"),
    )

    if stock:
        assert not client.batches
        assert len(client.serial_orders) == count

        orders = client.serial_orders

        assert all(
            order["account_type"] == "stock"
            for order in orders
        )

    else:
        assert not client.serial_orders
        assert len(client.batches) == 50
        assert all(
            len(batch) == 10
            for batch in client.batches
        )

        orders = [
            {
                "symbol": model.symbol,
                "side": model.side,
                "price": model.price,
                "size": model.size,
                "clientId": model.clientId,
                "type": model.type,
                "timeInForce": model.timeInForce,
                "reduceOnly": model.reduceOnly,
            }
            for batch in client.batches
            for model in batch
        ]

    prices = [D(order["price"]) for order in orders]
    sizes = [D(order["size"]) for order in orders]

    assert prices == expected_prices
    assert sizes == expected_sizes

    assert len(orders) == count
    assert len(set(prices)) == 101

    assert len({
        order["clientId"] for order in orders
    }) == count

    assert all(
        order["symbol"] == meta["symbol"]
        and order["side"] == side.upper()
        and order["type"] == "LIMIT"
        and order["timeInForce"] == "GOOD_TIL_CANCEL"
        and order["reduceOnly"] is False
        for order in orders
    )

    assert sum(sizes) <= D(total)
    assert sum(sizes) >= D(total) * D("0.999")


@pytest.mark.parametrize("stock", [False, True])
def test_impossible_ladder_never_submitted(
    monkeypatch, stock
):
    meta = {
        "symbol": "XAU-USDT" if stock else "SOL-USDT",
        "tickSize": "0.01",
        "stepSize": "0.1",
        "minOrderSize": "0.1",
        "maxOrderSize": "5000",
    }

    client = setup_exchange(
        monkeypatch, meta, stock=stock
    )

    response = apex._execute_ladder({
        "operation": "ladder",
        "account": "TEST",
        "symbol": meta["symbol"],
        "side": "buy",
        "distribution": "half_gaussian",
        "order_count": 100,
        "total_volume": "0.1",
        "start_price": "60",
        "end_price": "30",
        "dry_run": False,
    })

    assert not response.success
    assert not client.batches
    assert not client.serial_orders
