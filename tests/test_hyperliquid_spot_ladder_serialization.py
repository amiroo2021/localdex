from decimal import Decimal as D

import pytest

from hyperliquid.utils.signing import order_request_to_order_wire

from plugins.trade.agents import x_hyperliquid_spot_agent as ladder

from test_hyperliquid_spot_ladder_integration import make_plan


class FakeClient:
    def __init__(self):
        self.orders = []

    def bulk_orders(self, orders):
        self.orders.extend(orders)

        return {
            "response": {
                "data": {
                    "statuses": [
                        {"resting": {"oid": i + 1}}
                        for i in range(len(orders))
                    ]
                }
            }
        }


@pytest.mark.parametrize("distribution", [
    "uniform",
    "half_gaussian",
    "gaussian",
])
@pytest.mark.parametrize("side,allocation", [
    ("BUY", "coin"),
    ("BUY", "quote"),
    ("SELL", "coin"),
])
@pytest.mark.parametrize("count,start,end", [
    (100, "60", "30"),
    (500, "50", "49.90"),
])
def test_exact_spot_wire_serialization(
    distribution, side, allocation, count, start, end
):
    plan, market = make_plan(
        distribution,
        side,
        allocation,
        count=count,
        start=start,
        end=end,
        precision=3,
    )

    execution_id = ladder._ladder_new_execution_id()

    children = [
        {
            "symbol": "SOLUSDC",
            "side": side,
            "type": "LIMIT",
            "quantity": str(child["size"]),
            "price": str(child["price"]),
            "client_order_id": (
                ladder._ladder_new_client_order_id(
                    execution_id, index
                )
            ),
        }
        for index, child in enumerate(plan["children"])
    ]

    batches = ladder._ladder_plan_batches(children)

    assert len(batches) == (count + 19) // 20
    assert all(len(batch) <= 20 for batch in batches)

    client = FakeClient()

    for batch in batches:
        result = ladder._submit_batch(
            client, batch, market
        )

        assert result["kind"] == "OK"
        assert len(result["statuses"]) == len(batch)

    assert len(client.orders) == count

    client_ids = []

    for child, order in zip(children, client.orders):
        wire = order_request_to_order_wire(
            order, market["asset_id"]
        )

        assert D(wire["p"]) == D(child["price"])
        assert D(wire["s"]) == D(child["quantity"])

        assert wire["a"] == market["asset_id"]
        assert wire["b"] == (side == "BUY")
        assert wire["r"] is False
        assert order["coin"] == market["coin"]

        assert wire["c"] == child["client_order_id"]

        client_ids.append(wire["c"])

    assert len(set(client_ids)) == count

    if count == 500:
        assert len({
            D(str(order["limit_px"]))
            for order in client.orders
        }) == 101
