from decimal import Decimal as D
from confirmed_ladder_helper import hyperliquid_test_requests

import pytest

from hyperliquid.utils.signing import order_request_to_order_wire
from plugins.trade.agents import x_hyperliquid_agent as hl


@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian"
])
@pytest.mark.parametrize("symbol,start,end,volume,precision", [
    ("BTC", "60000", "30000", "1", 5),
    ("SOL", "60", "30", "1000", 3),
    ("HYPE", "70", "40", "1000", 2),
    ("SOL", "50", "49", "1000", 4),
])
def test_sdk_serialization(
    distribution, symbol, start, end, volume, precision
):
    orders, submitted = hyperliquid_test_requests(
        symbol=symbol,
        side="buy",
        distribution=distribution,
        order_count=500,
        total_volume=D(volume),
        start_price=D(start),
        end_price=D(end),
        sz_decimals=precision,
        size_increment=D(10) ** (-precision),
    )

    wires = []

    for order in orders:
        payload = dict(order)
        payload["sz"] = float(order["sz"])
        payload["limit_px"] = float(order["limit_px"])

        wire = order_request_to_order_wire(payload, 1)

        assert D(wire["p"]) == order["limit_px"]
        assert D(wire["s"]) == order["sz"]
        assert wire["b"] is True
        assert wire["r"] is False

        wires.append(wire)

    assert len(wires) == 500
    assert sum(D(w["s"]) for w in wires) == submitted


CANDIDATE = {
    "public_symbol": "SOL",
    "internal_name": "SOL",
    "public_key": hl._symbol_key("SOL"),
    "internal_key": hl._symbol_key("SOL"),
}


def requests(count):
    return [
        {"limit_px": D("50"), "sz": D("2")}
        for _ in range(count)
    ]


def snapshot(count):
    return [
        {
            "symbol": "SOL",
            "side": "B",
            "limitPx": "50",
            "sz": "2",
            "oid": 1000 + i,
        }
        for i in range(count)
    ]


@pytest.mark.parametrize("count", [2, 100, 500])
def test_identical_orders_distinct_ids(monkeypatch, count):
    monkeypatch.setattr(
        hl, "_fetch_open_orders_snapshot",
        lambda wallet: snapshot(count),
    )

    records = [
        {"kind": "resting", "oid": 1000 + i}
        for i in range(count)
    ]

    verified, matched, oids = hl._verify_ladder_submission(
        "test-wallet", CANDIDATE, "buy",
        requests(count), records,
    )

    assert verified
    assert matched == count
    assert len(set(oids)) == count


def test_missing_duplicate_child(monkeypatch):
    monkeypatch.setattr(
        hl, "_fetch_open_orders_snapshot",
        lambda wallet: snapshot(1),
    )
    monkeypatch.setattr(hl.time, "sleep", lambda _: None)

    verified, matched, oids = hl._verify_ladder_submission(
        "test-wallet", CANDIDATE, "buy",
        requests(2),
        [
            {"kind": "resting", "oid": 1000},
            {"kind": "resting", "oid": 1001},
        ],
    )

    assert not verified
    assert matched == 1


def test_matching_without_oid_consumes_orders(monkeypatch):
    monkeypatch.setattr(
        hl, "_fetch_open_orders_snapshot",
        lambda wallet: snapshot(2),
    )

    verified, matched, oids = hl._verify_ladder_submission(
        "test-wallet", CANDIDATE, "buy",
        requests(2),
        [{"kind": "resting"}, {"kind": "resting"}],
    )

    assert verified
    assert matched == 2
    assert len(set(oids)) == 2


def test_duplicate_resting_oid_rejected(monkeypatch):
    monkeypatch.setattr(
        hl, "_fetch_open_orders_snapshot",
        lambda wallet: snapshot(2),
    )
    monkeypatch.setattr(hl.time, "sleep", lambda _: None)

    verified, matched, oids = hl._verify_ladder_submission(
        "test-wallet", CANDIDATE, "buy",
        requests(2),
        [
            {"kind": "resting", "oid": 1000},
            {"kind": "resting", "oid": 1000},
        ],
    )

    assert not verified


@pytest.mark.parametrize("kinds", [
    ("filled", "filled"),
    ("filled", "resting"),
    ("resting", "filled"),
    ("resting", "resting"),
])
def test_reused_oid_rejected(monkeypatch, kinds):
    monkeypatch.setattr(
        hl, "_fetch_open_orders_snapshot",
        lambda wallet: snapshot(2),
    )
    monkeypatch.setattr(hl.time, "sleep", lambda _: None)

    verified, matched, oids = hl._verify_ladder_submission(
        "test-wallet", CANDIDATE, "buy",
        requests(2),
        [
            {"kind": kinds[0], "oid": 1000},
            {"kind": kinds[1], "oid": 1000},
        ],
    )

    assert not verified
    assert matched == 1
    assert oids == [1000]


@pytest.mark.parametrize("kinds", [
    ("filled", "filled"),
    ("filled", "resting"),
    ("resting", "filled"),
    ("resting", "resting"),
])
def test_distinct_oids_accepted(monkeypatch, kinds):
    monkeypatch.setattr(
        hl, "_fetch_open_orders_snapshot",
        lambda wallet: snapshot(2),
    )

    verified, matched, oids = hl._verify_ladder_submission(
        "test-wallet", CANDIDATE, "buy",
        requests(2),
        [
            {"kind": kinds[0], "oid": 1000},
            {"kind": kinds[1], "oid": 1001},
        ],
    )

    assert verified
    assert matched == 2
    assert len(set(oids)) == 2
