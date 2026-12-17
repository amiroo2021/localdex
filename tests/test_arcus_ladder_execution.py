import json
from decimal import Decimal as D
from unittest.mock import Mock, patch

import pytest
from confirmed_ladder_helper import confirmed_request

from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
)

from plugins.trade.agents import x_arcus_agent as agent
from plugins.trade.ladder_math import (
    build_ladder_prices,
    allocate_constrained_ladder_sizes,
)

BASE = D("0.001")
STEP = D("0.000001")

TIERS = (
    ("500", "0.001"),
    ("1000", "0.002"),
    ("2000", "0.005"),
    ("5000", "0.01"),
    ("10000", "0.02"),
    (None, "0.05"),
)

# Synthetic test credentials only.
PRIVATE_KEY = bytes.fromhex("11" * 32)
PUBLIC_KEY = Ed25519PrivateKey.from_private_bytes(
    PRIVATE_KEY
).public_key()

CREDENTIALS = {
    "account": "TEST",
    "wallet": "0x" + "22" * 20,
    "account_index": 0,
    "private_key_hex": PRIVATE_KEY.hex(),
    "api_signing_key": "test-key",
    "base_url": "https://arcus.invalid",
}

MARKET = {
    "market_id": 123,
    "display_symbol": "SOL-USD.P",
    "base_asset": "SOL",
    "tick_size": BASE,
    "step_size": STEP,
    "price_precision": 3,
    "size_precision": 6,
    "min_notional": D("5"),
    "min_order_size": D("0.01"),
    "max_order_size": D("1000000"),
    "price_tick_tiers": TIERS,
}


def request_for(distribution, side, volume="1000"):
    start, end = (
        ("500.020", "499.990")
        if side == "buy"
        else ("499.990", "500.020")
    )

    return {
        "operation": "ladder",
        "account": "TEST",
        "symbol": "SOL",
        "side": side,
        "distribution": distribution,
        "order_count": 500,
        "total_volume": volume,
        "start_price": start,
        "end_price": end,
        "dry_run": False,
    }


@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_complete_signed_ladder(distribution, side):
    request = request_for(distribution, side)

    expected_prices = build_ladder_prices(
        D(request["start_price"]),
        D(request["end_price"]),
        500,
        BASE,
        price_tick_tiers=TIERS,
    )

    expected_sizes = allocate_constrained_ladder_sizes(
        expected_prices,
        D("1000"),
        STEP,
        distribution,
        min_qty=D("0.01"),
        max_qty=D("1000000"),
        min_notional=D("5"),
    )

    batches = []
    signed_messages = []
    original_sign = agent._sign_arcus_ladder_child

    def capture_sign(**kwargs):
        signature, message = original_sign(**kwargs)

        PUBLIC_KEY.verify(
            bytes.fromhex(signature),
            message.encode("utf-8"),
        )

        signed_messages.append(
            (signature, json.loads(message))
        )

        return signature, message

    def fake_post(url, **kwargs):
        assert url == (
            "https://arcus.invalid/v1/batchPlaceOrders"
        )

        assert kwargs["params"]["address"] == (
            CREDENTIALS["wallet"]
        )

        orders = json.loads(kwargs["data"])["orders"]
        headers = kwargs["headers"]

        assert len(orders) == 100
        assert headers["X-Signature"] == (
            orders[0]["signature"]
        )

        batches.append((headers, orders))

        offset = (len(batches) - 1) * 100

        response = Mock()
        response.status_code = 200
        response.headers = {}
        response.json.return_value = {
            "responses": [
                {"orderId": format(offset + i + 1, "x")}
                for i in range(len(orders))
            ]
        }

        return response

    with (
        patch.object(
            agent, "_lookup_credentials",
            return_value=CREDENTIALS
        ),
        patch.object(
            agent, "_resolve_market",
            return_value=MARKET
        ),
        patch.object(
            agent, "_api_key_for_signing",
            return_value="test-key"
        ),
        patch.object(
            agent._ARCUS_WRITE_GATE,
            "wait_for_slot",
            return_value=0
        ),
        patch.object(
            agent, "_sign_arcus_ladder_child",
            side_effect=capture_sign
        ),
        patch.object(
            agent.requests, "post",
            side_effect=fake_post
        ),
    ):
        result = agent._execute_ladder(confirmed_request(agent, request))

    assert len(batches) == 5
    assert len(signed_messages) == 500

    timestamps = [
        headers["X-Timestamp"]
        for headers, _ in batches
    ]

    assert len(set(timestamps)) == 5

    orders = [
        order
        for _, batch in batches
        for order in batch
    ]

    assert len({
        order["clientId"] for order in orders
    }) == 500

    assert len({
        order["signature"] for order in orders
    }) == 500

    assert len({
        order["price"] for order in orders
    }) == 21

    for i, order in enumerate(orders):
        signature, typed = signed_messages[i]

        price = expected_prices[i]
        size = expected_sizes[i]

        assert D(order["price"]) == price
        assert D(order["quantity"]) == size

        # Signing must use the BASE tick, not tier tick.
        assert typed["p"] == int(price / BASE)
        assert typed["q"] == int(size / STEP)

        assert typed["c"] == order["clientId"]
        assert typed["m"] == MARKET["market_id"]
        assert typed["r"] == 0

        assert typed["ct"] == int(
            timestamps[i // 100]
        )

        assert typed["ct"] == int(order["clientTime"])

        assert typed["g"] == (
            int(order["goodTilTime"]) * 1000
        )

        assert order["signature"] == signature
        assert order["orderSide"] == side.upper()
        assert order["orderType"] == "LIMIT"
        assert order["reduceOnly"] is False

    assert sum(
        D(order["quantity"]) for order in orders
    ) == sum(expected_sizes)

    print(
        f"{distribution} {side}: "
        "500 children, 5 batches, "
        "500 verified signatures"
    )

    assert result.success is True
    assert result.error is None
    assert result.operation == "ladder"
    assert result.exchange == "arcus"
    assert result.account == "TEST"

    ladder = result.ladder

    assert ladder is not None
    assert ladder.symbol == "SOL"
    assert ladder.side == side
    assert ladder.distribution == distribution
    assert ladder.requested_order_count == 500
    assert ladder.submitted_order_count == 500
    assert ladder.accepted_child_count == 500
    assert ladder.omitted_order_count == 0
    assert ladder.omitted_below_minimum == 0
    assert ladder.batch_count == 5
    assert ladder.verified is True
    assert ladder.partial is False
    assert ladder.status == "success"

    assert D(ladder.requested_volume) == D("1000")
    assert D(ladder.submitted_volume) == sum(expected_sizes)

    assert len(ladder.child_order_ids) == 500
    assert len(set(ladder.child_order_ids)) == 500

    assert len(ladder.batches) == 5

    for batch in ladder.batches:
        assert batch["submitted"] == 100
        assert batch["accepted"] == 100
        assert batch["response_count"] == 100
        assert batch["ok"] is True

    serialized = result.to_dict()
    assert serialized["success"] is True
    assert serialized["ladder"]["status"] == "success"
    assert serialized["ladder"]["accepted_child_count"] == 500

    print("Canonical success result verified.")


@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
def test_impossible_ladder_never_submitted(distribution):
    request = request_for(
        distribution, "buy", volume="0.1"
    )

    with (
        patch.object(
            agent, "_lookup_credentials",
            return_value=CREDENTIALS
        ),
        patch.object(
            agent, "_resolve_market",
            return_value=MARKET
        ),
        patch.object(
            agent, "_submit_arcus_ladder_batch",
            side_effect=AssertionError(
                "Impossible ladder reached submission"
            )
        ) as submit,
        patch.object(
            agent.requests, "post",
            side_effect=AssertionError(
                "Unexpected HTTP request"
            )
        ) as post,
    ):
        result = agent._execute_ladder(request)

    submit.assert_not_called()
    post.assert_not_called()

    assert result.success is False
    assert result.error is not None
    assert result.error.code == "INVALID_LADDER_PLAN"
    assert result.ladder is None

    print("Canonical rejection result verified.")


@pytest.mark.parametrize(
    "scenario,accepted,rejected,uncertain,not_attempted,calls",
    [
        ("rejection", 9, 1, 0, 40, 1),
        ("missing", 9, 0, 1, 40, 1),
        ("second_batch", 19, 1, 0, 30, 2),
        ("timeout", 0, 0, 10, 40, 1),
    ],
)
def test_partial_ladder_accounting(
    scenario, accepted, rejected,
    uncertain, not_attempted, calls
):
    request = request_for("uniform", "sell", volume="100")
    request["order_count"] = 50

    attempted = []
    acknowledged_volume = D("0")

    def fake_submit(credentials, children):
        nonlocal acknowledged_volume

        attempted.append(list(children))
        batch_number = len(attempted)

        assert len(children) == 10

        if scenario == "timeout":
            raise agent.requests.exceptions.Timeout(
                "Synthetic timeout"
            )

        complete = (
            scenario == "second_batch"
            and batch_number == 1
        )

        count = 10 if complete else 9

        rows = [
            {"orderId": format(
                batch_number * 100 + i + 1, "x"
            )}
            for i in range(count)
        ]

        if scenario != "missing":
            acknowledged_volume += sum(
                child["size"]
                for child in children[:count]
            )

        if not complete and scenario != "missing":
            rows.append({
                "error": "Synthetic order rejection"
            })

        return {"responses": rows}

    with (
        patch.object(
            agent, "_ARCUS_BATCH_SIZE", 10
        ),
        patch.object(
            agent, "_lookup_credentials",
            return_value=CREDENTIALS
        ),
        patch.object(
            agent, "_resolve_market",
            return_value=MARKET
        ),
        patch.object(
            agent, "_submit_arcus_ladder_batch",
            side_effect=fake_submit
        ),
        patch.object(
            agent.requests, "post",
            side_effect=AssertionError(
                "Live HTTP forbidden"
            )
        ),
    ):
        result = agent._execute_ladder(confirmed_request(agent, request))

    ladder = result.ladder

    assert ladder is not None
    assert ladder.requested_order_count == 50
    assert ladder.submitted_order_count == accepted
    assert ladder.accepted_child_count == accepted
    assert ladder.rejected_child_count == rejected
    assert ladder.uncertain_child_count == uncertain
    assert ladder.not_attempted_child_count == not_attempted

    assert (
        accepted + rejected + uncertain + not_attempted
    ) == 50

    assert ladder.verified is False
    assert ladder.partial is (accepted > 0)
    assert ladder.batch_count == calls
    assert len(attempted) == calls
    assert len(ladder.batches) == calls

    assert D(ladder.submitted_volume) == acknowledged_volume

    if scenario == "missing":
        assert ladder.batches[0]["accepted_volume"] is None

    if scenario == "timeout":
        assert ladder.status == "uncertain"
        assert result.success is False
    else:
        assert ladder.status == "partial"
        assert result.success is True
