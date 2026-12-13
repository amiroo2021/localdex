
import paths
from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_hyperliquid_spot_agent as ladder

from test_hyperliquid_spot_ladder_integration import make_plan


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
def test_complete_execution(
    monkeypatch, tmp_path, distribution, side, allocation
):
    monkeypatch.setattr(paths, "installation_root", lambda: tmp_path)

    plan, market = make_plan(
        distribution,
        side,
        allocation,
        count=500,
        start="50",
        end="49.90",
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

    monkeypatch.setattr(
        ladder, "_lookup_credentials",
        Mock(return_value=("test-wallet", "test-secret"))
    )

    monkeypatch.setattr(
        ladder, "_market",
        Mock(return_value=market)
    )

    monkeypatch.setattr(
        ladder, "_fetch_spot_balances",
        Mock(return_value=[])
    )

    monkeypatch.setattr(
        ladder, "_available",
        Mock(return_value=D("1000000000"))
    )

    submitted = []
    batch_sizes = []

    def bulk_orders(orders):
        # Verify durable record exists BEFORE submission.
        record = ladder._ladder_load_record(
            "TEST", execution_id
        )

        assert record is not None
        assert len(record["children"]) == 500

        offset = len(submitted)
        submitted.extend(orders)
        batch_sizes.append(len(orders))

        return {
            "response": {
                "data": {
                    "statuses": [
                        {"resting": {"oid": offset + i + 1}}
                        for i in range(len(orders))
                    ]
                }
            }
        }

    client = Mock()
    client.bulk_orders.side_effect = bulk_orders

    monkeypatch.setattr(
        ladder, "_build_exchange_client",
        Mock(return_value=(
            client, "test-wallet", "test-secret"
        ))
    )

    response = ladder._ladder("TEST", {
        "children": children,
        "distribution": distribution,
        "execution_id": execution_id,
        "instrument": market,
    })

    assert response.success, response
    assert response.data["accepted_count"] == 500
    assert response.data["rejected_count"] == 0
    assert response.data["unknown_count"] == 0
    assert response.data["not_attempted_count"] == 0

    assert batch_sizes == [20] * 25
    assert len(submitted) == 500

    record = ladder._ladder_load_record(
        "TEST", execution_id
    )

    assert record["submission_state"] == "ACCEPTED"
    assert len(record["children"]) == 500
    assert len(record["batches"]) == 25

    ids = set()
    cloids = set()

    for original, stored, order in zip(
        children, record["children"], submitted
    ):
        assert stored["submission_classification"] == "ACCEPTED"

        assert D(stored["price"]) == D(original["price"])
        assert D(stored["quantity"]) == D(original["quantity"])

        assert D(str(order["limit_px"])) == D(original["price"])
        assert D(str(order["sz"])) == D(original["quantity"])

        assert stored["exchange_order_id"] is not None

        ids.add(stored["exchange_order_id"])
        cloids.add(stored["client_order_id"])

    assert len(ids) == 500
    assert len(cloids) == 500

    assert len({
        D(child["price"])
        for child in record["children"]
    }) == 101

    expected_volume = sum(
        D(child["quantity"]) for child in children
    )

    stored_volume = sum(
        D(child["quantity"])
        for child in record["children"]
    )

    assert stored_volume == expected_volume


@pytest.mark.parametrize(
    "scenario,accepted,rejected,unknown,not_attempted",
    [
        ("rejected", 39, 1, 0, 60),
        ("timeout", 20, 0, 20, 60),
        ("insufficient_balance", 0, 0, 0, 100),
        ("persistence_failure", 0, 0, 0, 100),
    ],
)
def test_execution_failure(
    monkeypatch, tmp_path, scenario,
    accepted, rejected, unknown, not_attempted
):
    monkeypatch.setattr(paths, "installation_root", lambda: tmp_path)

    plan, market = make_plan(
        "half_gaussian",
        "BUY",
        "coin",
        count=100,
        start="60",
        end="30",
        precision=3,
    )

    execution_id = ladder._ladder_new_execution_id()

    children = [
        {
            "symbol": "SOLUSDC",
            "side": "BUY",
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

    monkeypatch.setattr(
        ladder, "_lookup_credentials",
        Mock(return_value=("test-wallet", "test-secret"))
    )

    monkeypatch.setattr(
        ladder, "_market",
        Mock(return_value=market)
    )

    monkeypatch.setattr(
        ladder, "_fetch_spot_balances",
        Mock(return_value=[])
    )

    monkeypatch.setattr(
        ladder, "_available",
        Mock(return_value=(
            D("0") if scenario == "insufficient_balance"
            else D("1000000000")
        ))
    )

    calls = []

    def bulk_orders(orders):
        calls.append(orders)

        batch_number = len(calls)

        assert batch_number <= 2, (
            "Execution continued after failure"
        )

        if batch_number == 2 and scenario == "timeout":
            raise TimeoutError("Simulated network timeout")

        statuses = [
            {
                "resting": {
                    "oid": (batch_number - 1) * 20 + i + 1
                }
            }
            for i in range(len(orders))
        ]

        if batch_number == 2 and scenario == "rejected":
            statuses[5] = {
                "error": "Simulated order rejection"
            }

        return {
            "response": {
                "data": {
                    "statuses": statuses
                }
            }
        }

    client = Mock()
    client.bulk_orders.side_effect = bulk_orders

    monkeypatch.setattr(
        ladder, "_build_exchange_client",
        Mock(return_value=(
            client, "test-wallet", "test-secret"
        ))
    )

    if scenario == "persistence_failure":
        monkeypatch.setattr(
            ladder, "_ladder_persist_atomic",
            Mock(side_effect=OSError("Simulated disk failure"))
        )

    response = ladder._ladder("TEST", {
        "children": children,
        "distribution": "half_gaussian",
        "execution_id": execution_id,
        "instrument": market,
    })

    if scenario in (
        "insufficient_balance",
        "persistence_failure",
    ):
        assert not response.success
        assert len(calls) == 0
        client.bulk_orders.assert_not_called()
        return

    assert len(calls) == 2
    assert client.bulk_orders.call_count == 2

    assert response.data["accepted_count"] == accepted
    assert response.data["rejected_count"] == rejected
    assert response.data["unknown_count"] == unknown
    assert response.data["not_attempted_count"] == not_attempted

    record = ladder._ladder_load_record(
        "TEST", execution_id
    )

    assert record["submission_state"] == "STOPPED_EARLY"
    assert len(record["batches"]) == 2
    assert len(record["children"]) == 100

    classifications = [
        child["submission_classification"]
        for child in record["children"]
    ]

    assert classifications.count("ACCEPTED") == accepted
    assert classifications.count("REJECTED") == rejected
    assert classifications.count("UNKNOWN") == unknown
    assert classifications.count("NOT_ATTEMPTED") == not_attempted

    accepted_volume = sum(
        D(child["quantity"])
        for child in record["children"]
        if child["submission_classification"] == "ACCEPTED"
    )

    assert accepted_volume > 0
