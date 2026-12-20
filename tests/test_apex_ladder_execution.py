from decimal import Decimal as D

import pytest
from confirmed_ladder_helper import confirmed_request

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

    response = apex._execute_ladder(confirmed_request(apex, request))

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


def test_apex_nested_batch_response():
    rows = [{"orderId": 123, "clientId": "test"}]
    assert apex._extract_batch_rows(
        {"data": {"orders": rows}}
    ) == rows


@pytest.mark.parametrize("failure_mode", [
    "rate_limit",
    "timeout",
    "unknown_response",
])
def test_apex_partial_batch_continues_unless_rate_limited(monkeypatch, failure_mode):
    meta = {
        "symbol": "ZEC-USDT",
        "tickSize": "0.01",
        "stepSize": "0.01",
        "minOrderSize": "0.01",
        "maxOrderSize": "200",
    }

    client = setup_exchange(monkeypatch, meta)
    original = client.create_batch_orders_v3

    def submit(models):
        if len(client.batches) == 6:
            client.batches.append(list(models))
            if failure_mode == "timeout":
                raise TimeoutError("timeout")
            if failure_mode == "rate_limit":
                return {"code": 429, "msg": "Too many requests"}
            return {"data": {"unknown": True}}

        return original(models)

    client.create_batch_orders_v3 = submit

    result = apex._execute_ladder(confirmed_request(apex, {
        "operation": "ladder",
        "account": "TEST",
        "symbol": "ZEC-USDT",
        "side": "sell",
        "distribution": "half_gaussian",
        "order_count": 100,
        "total_volume": "128",
        "start_price": "700",
        "end_price": "1250",
        "dry_run": False,
    }))

    ladder = result.ladder

    rate_limited = failure_mode == "rate_limit"

    assert len(client.batches) == (
        7 if rate_limited else 10
    )

    assert ladder.accepted_child_count == (
        60 if rate_limited else 90
    )

    assert ladder.uncertain_child_count == 10

    assert ladder.not_attempted_child_count == (
        30 if rate_limited else 0
    )

    ids = [
        model.clientId
        for batch in client.batches
        for model in batch
    ]

    assert len(ids) == len(set(ids))
    assert ladder.status == "partial"
    assert not ladder.verified
    assert bool(ladder.rate_limited) == (
        failure_mode == "rate_limit"
    )

    expected_volume = sum(
        D(model.size)
        for index, batch in enumerate(client.batches)
        if index != 6
        for model in batch
    )

    assert D(ladder.submitted_volume) == expected_volume


def test_apex_reconciles_nested_open_orders(monkeypatch):
    meta = {
        "symbol": "ZEC-USDT",
        "tickSize": "0.01",
        "stepSize": "0.01",
        "minOrderSize": "0.01",
        "maxOrderSize": "200",
    }

    client = setup_exchange(monkeypatch, meta)
    visible = []

    def submit(models):
        client.batches.append(list(models))
        for model in models:
            visible.append({
                "orderId": 10000 + len(visible),
                "clientId": model.clientId,
            })
        return {"data": {"accepted": True}}

    client.create_batch_orders_v3 = submit
    client.open_orders_v3 = lambda: {
        "data": {"orders": visible}
    }

    result = apex._execute_ladder(confirmed_request(apex, {
        "operation": "ladder",
        "account": "TEST",
        "symbol": "ZEC-USDT",
        "side": "sell",
        "distribution": "half_gaussian",
        "order_count": 20,
        "total_volume": "10",
        "start_price": "700",
        "end_price": "1250",
        "dry_run": False,
    }))

    assert result.ladder.accepted_child_count == 20
    assert result.ladder.uncertain_child_count == 0
    assert len(client.batches) == 2
    assert D(result.ladder.submitted_volume) == D("10")


def test_apex_native_create_order_result_success():
    response = {
        "data": {
            "createOrderResult": [
                {
                    "clientOrderId": "child-1",
                    "successOrderId": "123456",
                    "errorMsg": "",
                },
                {
                    "clientOrderId": "child-2",
                    "successOrderId": "123457",
                    "errorMsg": "",
                },
            ]
        },
        "timeCost": 10,
    }

    rows = apex._extract_batch_rows(response)

    assert len(rows) == 2
    assert rows[0]["orderId"] == "123456"
    assert rows[1]["orderId"] == "123457"
    assert not rows[0].get("error")


def test_apex_native_create_order_result_rejection():
    response = {
        "data": {
            "createOrderResult": [
                {
                    "clientOrderId": "child-1",
                    "successOrderId": "",
                    "errorMsg": "Insufficient margin",
                }
            ]
        }
    }

    rows = apex._extract_batch_rows(response)

    assert len(rows) == 1
    assert rows[0]["error"] == "Insufficient margin"
    assert not rows[0].get("orderId")


@pytest.mark.parametrize("reject", [False, True])
def test_apex_native_batch_execution(monkeypatch, reject):
    meta = {
        "symbol": "ZEC-USDT",
        "tickSize": "0.01",
        "stepSize": "0.01",
        "minOrderSize": "0.01",
        "maxOrderSize": "200",
    }

    client = setup_exchange(monkeypatch, meta)
    original = client.create_batch_orders_v3

    def submit(models):
        if len(client.batches) < 6:
            return original(models)

        client.batches.append(list(models))

        return {
            "data": {
                "createOrderResult": [
                    {
                        "clientOrderId": model.clientId,
                        "successOrderId": (
                            "" if reject else
                            str(100000 + len(client.batches)*10 + i)
                        ),
                        "errorMsg": (
                            "Insufficient margin" if reject else ""
                        ),
                    }
                    for i, model in enumerate(models)
                ]
            },
            "timeCost": 10,
        }

    client.create_batch_orders_v3 = submit

    result = apex._execute_ladder(confirmed_request(apex, {
        "operation": "ladder",
        "account": "TEST",
        "symbol": "ZEC-USDT",
        "side": "sell",
        "distribution": "half_gaussian",
        "order_count": 100,
        "total_volume": "128",
        "start_price": "700",
        "end_price": "1250",
        "dry_run": False,
    }))

    ladder = result.ladder

    if reject:
        assert len(client.batches) == 10
        assert ladder.accepted_child_count == 60
        assert ladder.rejected_child_count == 40
        assert ladder.uncertain_child_count == 0
        assert ladder.not_attempted_child_count == 0
        assert "Insufficient margin" in ladder.exchange_reason
    else:
        assert len(client.batches) == 10
        assert ladder.accepted_child_count == 100
        assert ladder.rejected_child_count == 0
        assert ladder.uncertain_child_count == 0
        assert ladder.not_attempted_child_count == 0
        assert D(ladder.submitted_volume) == D("128")
        assert ladder.verified


@pytest.mark.parametrize("empty_id", [
    None, "", 0, "0", "null",
])
def test_apex_open_order_limit_response(empty_id):
    message = (
        "INVALID_ARGUMENT: You have 208 open order "
        "and are unable to create new orders."
    )

    rows = apex._extract_batch_rows({
        "data": {
            "createOrderResult": [
                {
                    "clientOrderId": "child-1",
                    "successOrderId": empty_id,
                    "errorMsg": message,
                }
            ]
        },
        "timeCost": 10,
    })

    assert len(rows) == 1
    assert rows[0]["error"] == message
    assert not rows[0].get("orderId")


def test_apex_account_order_limit_reports_rejections(monkeypatch):
    meta = {
        "symbol": "ZEC-USDT",
        "tickSize": "0.01",
        "stepSize": "0.01",
        "minOrderSize": "0.01",
        "maxOrderSize": "200",
    }

    client = setup_exchange(monkeypatch, meta)
    original = client.create_batch_orders_v3

    message = (
        "INVALID_ARGUMENT: You have 208 open order "
        "and are unable to create new orders."
    )

    def submit(models):
        if len(client.batches) < 6:
            return original(models)

        client.batches.append(list(models))

        return {
            "data": {
                "createOrderResult": [
                    {
                        "clientOrderId": model.clientId,
                        "successOrderId": "0",
                        "errorMsg": message,
                    }
                    for model in models
                ]
            },
            "timeCost": 10,
        }

    client.create_batch_orders_v3 = submit

    result = apex._execute_ladder(confirmed_request(apex, {
        "operation": "ladder",
        "account": "TEST",
        "symbol": "ZEC-USDT",
        "side": "sell",
        "distribution": "half_gaussian",
        "order_count": 100,
        "total_volume": "128",
        "start_price": "700",
        "end_price": "1250",
        "dry_run": False,
    }))

    ladder = result.ladder

    assert len(client.batches) == 10
    assert ladder.accepted_child_count == 60
    assert ladder.rejected_child_count == 40
    assert ladder.uncertain_child_count == 0
    assert ladder.not_attempted_child_count == 0
    assert ladder.status == "partial"
    assert not ladder.verified
    assert ladder.exchange_reason == message

    expected_volume = sum(
        D(model.size)
        for batch in client.batches[:6]
        for model in batch
    )

    assert D(ladder.submitted_volume) == expected_volume
