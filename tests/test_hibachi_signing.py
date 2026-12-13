"""Offline Hibachi signing and nonce reservation tests."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from unittest.mock import Mock
import hashlib
import hmac
import socket

import pytest

from eth_keys import keys

from plugins.trade.agents import x_hibachi_agent as agent


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Network access forbidden")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(agent, "_HIBACHI_LAST_NONCE", 0)
    monkeypatch.setattr(
        agent.time,
        "time_ns",
        Mock(return_value=1_800_000_000_000_000_000),
    )


DESCRIPTOR = {
    "id": 1,
    "symbol": "BTC/USDT-P",
    "underlying_decimals": 8,
    "settlement_decimals": 6,
    "tick_size": "0.1",
    "step_size": "0.001",
    "min_order_size": "0.001",
    "min_notional": "0",
}

HMAC_KEY = "synthetic-test-secret"
ECDSA_KEY = "0x" + "01" * 32


def build(count=10, side="buy", private_key=HMAC_KEY):
    children = [
        {
            "price": Decimal("50000") + i,
            "quantity": Decimal("0.01"),
        }
        for i in range(count)
    ]

    return agent._build_hibachi_ladder_payload(
        credentials={
            "account_id": "123",
            "private_key": private_key,
        },
        descriptor=DESCRIPTOR,
        side=side,
        order_requests=children,
        market_payload={
            "feeConfig": {
                "tradeMakerFeeRate": "0.0001",
                "tradeTakerFeeRate": "0.00045",
            }
        },
    )


def test_single_nonce_monotonic():
    first = agent._next_hibachi_nonce()
    second = agent._next_hibachi_nonce()

    assert second == first + 1


def test_range_reservation():
    first = agent._next_hibachi_nonce(200)
    second = agent._next_hibachi_nonce(100)

    assert second == first + 200


def test_single_after_batch():
    first = agent._next_hibachi_nonce(200)
    second = agent._next_hibachi_nonce()

    assert second == first + 200


def test_clock_rollback(monkeypatch):
    first = agent._next_hibachi_nonce(100)

    monkeypatch.setattr(
        agent.time,
        "time_ns",
        Mock(return_value=1000),
    )

    assert agent._next_hibachi_nonce() == first + 100


@pytest.mark.parametrize(
    "count", [0, -1, True, False, 1.5, "10", None]
)
def test_invalid_reservation(count):
    with pytest.raises(ValueError):
        agent._next_hibachi_nonce(count)


def test_concurrent_reservations():
    counts = [1, 10, 50, 100, 200] * 20

    with ThreadPoolExecutor(max_workers=16) as pool:
        starts = list(
            pool.map(agent._next_hibachi_nonce, counts)
        )

    all_nonces = [
        nonce
        for start, count in zip(starts, counts)
        for nonce in range(start, start + count)
    ]

    assert len(all_nonces) == sum(counts)
    assert len(set(all_nonces)) == sum(counts)


@pytest.mark.parametrize("count", [2, 10, 50, 100, 200])
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_native_payload(count, side):
    payload = build(count=count, side=side)

    assert payload["accountId"] == 123
    assert len(payload["orders"]) == count

    nonces = []

    for i, child in enumerate(payload["orders"]):
        assert child["action"] == "place"
        assert child["orderType"] == "LIMIT"
        assert child["symbol"] == DESCRIPTOR["symbol"]
        assert child["side"] == (
            "BID" if side == "buy" else "ASK"
        )
        assert Decimal(child["quantity"]) == Decimal("0.01")
        assert Decimal(child["price"]) == Decimal("50000") + i
        assert Decimal(child["maxFeesPercent"]) == Decimal("0.00045")
        assert len(bytes.fromhex(child["signature"])) == 32

        nonces.append(child["nonce"])

    assert nonces == list(
        range(nonces[0], nonces[0] + count)
    )

    assert agent._next_hibachi_nonce() == nonces[-1] + 1


def signing_buffer(child, side):
    return agent._build_hibachi_place_order_buffer(
        nonce=child["nonce"],
        contract_id=1,
        quantity=Decimal(child["quantity"]),
        price=Decimal(child["price"]),
        side=side,
        underlying_decimals=8,
        settlement_decimals=6,
        max_fees_percent=Decimal(child["maxFeesPercent"]),
    )


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_hmac_signature(side):
    payload = build(count=10, side=side)

    for child in payload["orders"]:
        expected = hmac.new(
            HMAC_KEY.encode(),
            signing_buffer(child, side),
            hashlib.sha256,
        ).hexdigest()

        assert child["signature"] == expected


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_ecdsa_signature_recovery(side):
    payload = build(
        count=10,
        side=side,
        private_key=ECDSA_KEY,
    )

    private_key = keys.PrivateKey(
        bytes.fromhex(ECDSA_KEY[2:])
    )

    for child in payload["orders"]:
        signature_bytes = bytes.fromhex(child["signature"])

        assert len(signature_bytes) == 65

        digest = hashlib.sha256(
            signing_buffer(child, side)
        ).digest()

        signature = keys.Signature(
            signature_bytes=signature_bytes
        )

        recovered = signature.recover_public_key_from_msg_hash(
            digest
        )

        assert recovered == private_key.public_key


def test_consecutive_batches_do_not_overlap():
    first = build(count=200)
    second = build(count=100)

    first_ids = {
        child["nonce"] for child in first["orders"]
    }

    second_ids = {
        child["nonce"] for child in second["orders"]
    }

    assert first_ids.isdisjoint(second_ids)


def test_native_single_order_after_ladder():
    ladder = build(count=200)

    single = agent._build_single_order_batch_payload(
        credentials={
            "account_id": "123",
            "private_key": HMAC_KEY,
        },
        descriptor=DESCRIPTOR,
        side="buy",
        submitted_volume=Decimal("0.01"),
        submitted_price=Decimal("50000"),
        client_id="synthetic-client",
        market_payload={},
    )

    child = single["orders"][0]

    assert child["nonce"] == ladder["orders"][-1]["nonce"] + 1
    assert child["clientId"] == "synthetic-client"
    assert len(bytes.fromhex(child["signature"])) == 32
