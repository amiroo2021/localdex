from decimal import Decimal as D

import pytest
from confirmed_ladder_helper import confirmed_request

from hyperliquid.utils.signing import order_request_to_order_wire
from plugins.trade.agents import x_hyperliquid_agent as hl


CANDIDATE = {
    "public_symbol": "SOL",
    "route_symbol": "SOL",
    "internal_name": "SOL",
    "public_key": hl._symbol_key("SOL"),
    "internal_key": hl._symbol_key("SOL"),
    "size_increment": "0.0001",
    "sz_decimals": 4,
}


class FakeExchange:
    def __init__(self, reject_index=None):
        self.batches = []
        self.orders = []
        self.next_oid = 1000
        self.reject_index = reject_index

    def bulk_orders(self, requests):
        self.batches.append(list(requests))
        statuses = []

        for index, request in enumerate(requests):
            wire = order_request_to_order_wire(request, 1)

            if (
                len(self.batches) == 1
                and index == self.reject_index
            ):
                statuses.append({
                    "error": "Insufficient margin"
                })
                continue

            oid = self.next_oid
            self.next_oid += 1

            self.orders.append({
                "symbol": "SOL",
                "side": "B" if wire["b"] else "A",
                "limitPx": wire["p"],
                "sz": wire["s"],
                "oid": oid,
            })

            statuses.append({"resting": {"oid": oid}})

        return {
            "status": "ok",
            "response": {
                "type": "order",
                "data": {"statuses": statuses},
            },
        }


def setup_exchange(monkeypatch, reject_index=None):
    client = FakeExchange(reject_index)

    monkeypatch.setattr(
        hl, "_lookup_credentials",
        lambda account: ("test-wallet", None),
    )


    monkeypatch.setattr(
        hl, "_normalize_account_alias",
        lambda account: account,
    )

    monkeypatch.setattr(
        hl, "_fetch_perp_market_candidates",
        lambda: [CANDIDATE],
    )

    monkeypatch.setattr(
        hl, "_resolve_instrument_candidate",
        lambda symbol, candidates: (CANDIDATE, ""),
    )

    monkeypatch.setattr(
        hl, "_build_exchange_client",
        lambda account: (client, "test-wallet", None),
    )

    monkeypatch.setattr(
        hl, "_fetch_open_orders_snapshot",
        lambda wallet: list(client.orders),
    )

    monkeypatch.setattr(
        hl.time, "sleep", lambda _: None
    )

    return client


def ladder_request(distribution, side="buy"):
    return {
        "operation": "ladder",
        "symbol": "SOL",
        "side": side,
        "distribution": distribution,
        "order_count": 500,
        "total_volume": "1000",
        "start_price": "50" if side == "buy" else "49",
        "end_price": "49" if side == "buy" else "50",
        "dry_run": False,
    }


@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_complete_execution(
    monkeypatch, distribution, side
):
    client = setup_exchange(monkeypatch)

    result = hl._execute_ladder(
        "TEST", confirmed_request(hl, dict(ladder_request(distribution, side), account='TEST'))
    )

    assert [len(b) for b in client.batches] == [
        200, 200, 100
    ]

    assert len(client.orders) == 500
    assert len({o["oid"] for o in client.orders}) == 500
    assert len({o["limitPx"] for o in client.orders}) == 101

    total = sum(D(o["sz"]) for o in client.orders)

    assert D("999") <= total <= D("1000")

    assert all(
        D(o["sz"]) * D(o["limitPx"]) >= D("10")
        for o in client.orders
    )

    assert result.ladder.verified is True
    assert result.ladder.status == "success"
    assert result.ladder.submitted_order_count == 500
    assert result.ladder.accepted_child_count == 500
    assert result.ladder.batch_count == 3


def test_partial_batch_continues_submission(monkeypatch):
    client = setup_exchange(monkeypatch, reject_index=25)

    request = dict(
        ladder_request("half_gaussian"),
        account="TEST",
    )

    result = hl._execute_ladder(
        "TEST",
        confirmed_request(hl, request),
    )

    count = int(request["order_count"])

    assert len(client.batches) == 3

    assert sum(
        len(batch) for batch in client.batches
    ) == count

    accepted = len(client.orders)

    assert 0 < accepted < count

    assert result.ladder.verified is False
    assert result.ladder.partial is True
    assert result.ladder.accepted_child_count == accepted
    assert result.ladder.not_attempted_child_count == 0

    assert result.ladder.rejected_child_count == (
        count - accepted
    )

    assert result.ladder.uncertain_child_count == 0
    assert result.ladder.status == "partial"


def test_impossible_ladder_never_submitted(monkeypatch):
    client = setup_exchange(monkeypatch)

    request = ladder_request("half_gaussian")
    request["total_volume"] = "1"

    result = hl._execute_ladder("TEST", request)

    assert client.batches == []
    assert client.orders == []
    assert result.ladder is None
