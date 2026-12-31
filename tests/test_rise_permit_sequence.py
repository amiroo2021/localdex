import pytest

from plugins.trade.agents import x_rise_agent as R


def test_nonce_sequence_and_rollover(monkeypatch):
    reads = []

    def fetch(wallet):
        reads.append(wallet)
        return {
            "nonce_anchor": "17",
            "current_bitmap_index": 95,
        }

    monkeypatch.setattr(R, "_fetch_nonce_state", fetch)

    sequence = R._RisePermitSequence("wallet")
    permits = []

    for _ in range(210):
        permits.append(sequence.take("wallet"))
        sequence.acknowledge("wallet")

    assert len(reads) == 1
    assert len(set(permits)) == 210
    assert permits[0] == (18, 0)
    assert permits[207] == (18, 207)
    assert permits[208] == (19, 0)
    assert permits[209] == (19, 1)


@pytest.mark.parametrize(
    "state",
    [
        {},
        {"nonce_anchor": "-1", "current_bitmap_index": 0},
        {"nonce_anchor": "1", "current_bitmap_index": 209},
        {"nonce_anchor": "invalid", "current_bitmap_index": 0},
        {"nonce_anchor": str((1 << 48) - 1),
         "current_bitmap_index": 0},
    ],
)
def test_invalid_nonce_state(monkeypatch, state):
    monkeypatch.setattr(
        R, "_fetch_nonce_state", lambda wallet: state
    )

    sequence = R._RisePermitSequence("wallet")

    with pytest.raises(RuntimeError):
        sequence.take("wallet")


def test_uncertain_submission_stops_sequence(monkeypatch):
    monkeypatch.setattr(
        R, "_fetch_nonce_state",
        lambda wallet: {
            "nonce_anchor": "1",
            "current_bitmap_index": 0,
        },
    )

    sequence = R._RisePermitSequence("wallet")

    assert sequence.take("wallet") == (2, 0)

    with pytest.raises(RuntimeError, match="UNCERTAIN"):
        sequence.take("wallet")


def test_duplicate_order_acknowledgement(monkeypatch):
    monkeypatch.setattr(
        R, "_fetch_nonce_state",
        lambda wallet: {
            "nonce_anchor": "1",
            "current_bitmap_index": 0,
        },
    )

    sequence = R._RisePermitSequence("wallet")

    sequence.take("wallet")
    sequence.acknowledge("wallet", "order-1")

    sequence.take("wallet")

    with pytest.raises(RuntimeError, match="DUPLICATE"):
        sequence.acknowledge("wallet", "order-1")


def test_wallet_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(
        R, "_RISE_WRITE_LOCK_DIR", tmp_path / "locks"
    )

    with R._rise_wallet_write_lock("WALLET-A"):
        with pytest.raises(R._RiseAccountBusy):
            with R._rise_wallet_write_lock("wallet-a"):
                pytest.fail("Duplicate wallet lock acquired")

        with R._rise_wallet_write_lock("wallet-b"):
            pass

    with R._rise_wallet_write_lock("wallet-a"):
        pass


@pytest.mark.parametrize(
    "operation",
    ["ladder", "cancel_order_group"],
)
def test_public_execution_uses_nonce_sequence(
    tmp_path, monkeypatch, operation
):
    reads = []

    monkeypatch.setattr(
        R, "_RISE_WRITE_LOCK_DIR", tmp_path / "locks"
    )

    monkeypatch.setattr(
        R, "_lookup_credentials",
        lambda account: ("wallet", "unused"),
    )

    def fetch(wallet):
        reads.append(wallet)

        return {
            "nonce_anchor": "9",
            "current_bitmap_index": 12,
        }

    monkeypatch.setattr(R, "_fetch_nonce_state", fetch)

    def invoke(request):
        result = []

        for _ in range(50):
            result.append(
                R._rise_take_order_nonce("wallet")
            )

            R._rise_ack_order_nonce("wallet")

        return result

    monkeypatch.setattr(
        R, "_execute_rise_unlocked", invoke
    )

    result = R.execute({
        "operation": operation,
        "account": "amiroo",
    })

    assert len(reads) == 1
    assert len(result) == 50
    assert result[0] == (10, 0)
    assert result[-1] == (10, 49)
    assert R._RISE_PERMIT_SEQUENCE.get() is None


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"success": True}, True),
        ({"data": {"success": True}}, True),
        ({"success": False}, False),
        ({"data": {"success": False}}, False),
        ({"success": True, "error": "failed"}, False),
        ({}, False),
        (None, False),
    ],
)
def test_cancel_receipt(payload, expected):
    assert R._rise_cancel_acknowledged(payload) is expected


def test_missing_order_snapshot_cannot_verify(monkeypatch):
    monkeypatch.setattr(
        R, "_fetch_open_orders_payload",
        lambda wallet: {"data": {}},
    )

    with pytest.raises(RuntimeError, match="INCOMPLETE"):
        R._verify_rise_cancel_submission(
            wallet="wallet",
            market_cache={},
            expected_targets=[
                {"order_id": "order-1"}
            ],
            non_target_order_ids=[],
        )


def test_remaining_order_without_market_metadata(monkeypatch):
    monkeypatch.setattr(
        R, "_fetch_open_orders_payload",
        lambda wallet: {
            "data": {
                "orders": [
                    {"order_id": "order-1"}
                ]
            }
        },
    )

    result = R._verify_rise_cancel_submission(
        wallet="wallet",
        market_cache={},
        expected_targets=[
            {"order_id": "order-1"}
        ],
        non_target_order_ids=[],
    )

    assert result == (False, 0, 1)


def test_target_absent_other_order_preserved(monkeypatch):
    monkeypatch.setattr(
        R, "_fetch_open_orders_payload",
        lambda wallet: {
            "data": {
                "orders": [
                    {"order_id": "order-2"}
                ]
            }
        },
    )

    result = R._verify_rise_cancel_submission(
        wallet="wallet",
        market_cache={},
        expected_targets=[
            {"order_id": "order-1"}
        ],
        non_target_order_ids=["order-2"],
    )

    assert result == (True, 1, 0)


def _rise_execution_fixture(monkeypatch, tmp_path):
    wallet = "0x" + "22" * 20
    signer = "0x" + "11" * 32

    reads = []
    signatures = []

    monkeypatch.setattr(
        R, "_RISE_WRITE_LOCK_DIR", tmp_path / "locks"
    )

    monkeypatch.setattr(
        R, "_lookup_credentials",
        lambda account: (wallet, signer),
    )

    def nonce_state(address):
        reads.append(address)

        return {
            "nonce_anchor": "100",
            "current_bitmap_index": 20,
        }

    monkeypatch.setattr(R, "_fetch_nonce_state", nonce_state)

    def sign(**kwargs):
        signatures.append(dict(kwargs))
        return b"\x01" * 65

    monkeypatch.setattr(
        R, "_rise_sign_eip712_verify_witness", sign
    )

    monkeypatch.setattr(
        R, "_rise_sig_to_base64",
        lambda signature: "offline-signature",
    )

    market = {
        "market_id": "1",
        "symbol": "BTC",
        "raw_name": "BTC/USDC",
        "step_size": "0.001",
        "step_price": "0.1",
        "min_order_size": "0.001",
        "active": True,
    }

    monkeypatch.setattr(
        R, "_fetch_markets_payload", lambda: {}
    )

    monkeypatch.setattr(
        R, "_market_cache",
        lambda *args: {"1": market},
    )

    monkeypatch.setattr(
        R, "_resolve_market_by_symbol",
        lambda *args: market,
    )

    return reads, signatures


@pytest.mark.parametrize("uncertain", [False, True])
def test_actual_cancellation_loop(
    monkeypatch, tmp_path, uncertain
):
    reads, signatures = _rise_execution_fixture(
        monkeypatch, tmp_path
    )

    live = [
        {
            "order_id": f"0x{i:048x}",
            "resting_order_id": str(i),
            "wide_order_id": str(i * 2),
            "market_id": "1",
            "symbol": "BTC",
            "side": "buy",
        }
        for i in range(1, 51)
    ]

    unrelated = {
        "order_id": f"0x{100:048x}",
        "resting_order_id": "100",
        "wide_order_id": "200",
        "market_id": "1",
        "symbol": "BTC",
        "side": "sell",
    }

    live.append(unrelated)

    snapshots = []
    writes = []

    def fetch_orders(wallet):
        snapshots.append(wallet)
        return {
            "data": {
                "orders": [dict(row) for row in live]
            }
        }

    monkeypatch.setattr(
        R, "_fetch_open_orders_payload", fetch_orders
    )

    monkeypatch.setattr(
        R, "_normalize_open_orders",
        lambda payload, cache: payload["data"]["orders"],
    )

    def post(url, payload):
        assert url.endswith("/v1/orders/cancel")
        writes.append(dict(payload))

        if uncertain and len(writes) == 2:
            return {}

        live[:] = [
            row for row in live
            if row["order_id"] != payload["order_id"]
        ]

        return {"data": {"success": True}}

    monkeypatch.setattr(R, "_post_json", post)

    result = R.execute({
        "operation": "cancel_order_group",
        "account": "amiroo",
        "symbol": "BTC",
        "side": "buy",
    })

    assert len(reads) == 1
    assert len(snapshots) == 2

    assert unrelated in live

    assert [
        payload["permit"]["nonce_bitmap_index"]
        for payload in writes
    ] == list(range(len(writes)))

    assert all(
        payload["permit"]["nonce_anchor"] == "101"
        for payload in writes
    )

    assert len(signatures) == len(writes)

    if uncertain:
        assert len(writes) == 2
        assert not result.success
        assert not result.cancel_group.verified
        assert result.cancel_group.cancelled_order_count == 1
    else:
        assert len(writes) == 50
        assert result.success
        assert result.cancel_group.verified
        assert result.cancel_group.confirmed_absent_count == 50
        assert len(live) == 1


@pytest.mark.parametrize("uncertain", [False, True])
def test_actual_ladder_loop(
    monkeypatch, tmp_path, uncertain
):
    from decimal import Decimal
    from plugins.trade import ladder_math

    reads, signatures = _rise_execution_fixture(
        monkeypatch, tmp_path
    )

    prices = [
        Decimal("45000") - Decimal(i * 100)
        for i in range(50)
    ]

    sizes = [Decimal("0.001")] * 50

    monkeypatch.setattr(
        R, "_rise_ladder_constraint_snapshot",
        lambda *args: object(),
    )

    monkeypatch.setattr(
        ladder_math,
        "confirmed_futures_children",
        lambda *args: (prices, sizes),
    )

    writes = []
    verifications = []

    def post(url, payload):
        assert url.endswith("/v1/orders/place")
        writes.append(dict(payload))

        if uncertain and len(writes) == 2:
            return {}

        return {
            "data": {
                "order_id": f"0x{len(writes):048x}"
            }
        }

    monkeypatch.setattr(R, "_post_json", post)

    def verify(**kwargs):
        verifications.append(kwargs)

        return (
            True,
            [
                row["response_order_id"]
                for row in kwargs["expected_payloads"]
            ],
            [],
        )

    monkeypatch.setattr(
        R, "_verify_rise_ladder_submission", verify
    )

    result = R.execute({
        "operation": "ladder",
        "account": "amiroo",
        "symbol": "BTC",
        "side": "buy",
        "distribution": "half_gaussian",
        "order_count": 50,
        "total_volume": "0.05",
        "start_price": "45000",
        "end_price": "40100",
        "time_in_force": "GTC",
        "confirmed_plan": {},
    })

    assert len(reads) == 1
    assert len(signatures) == len(writes)

    for index, payload in enumerate(writes):
        assert payload["permit"]["nonce_anchor"] == "101"
        assert payload["permit"]["nonce_bitmap_index"] == index

        assert payload["price_ticks"] == int(
            prices[index] / Decimal("0.1")
        )

        assert payload["size_steps"] == int(
            sizes[index] / Decimal("0.001")
        )

    if uncertain:
        assert len(writes) == 2
        assert not result.success
        assert result.ladder.accepted_child_count == 1
    else:
        assert len(writes) == 50
        assert len(verifications) == 1
        assert result.success
        assert result.ladder.accepted_child_count == 50
        assert result.ladder.verified


def test_wallet_lock_across_processes(
    monkeypatch, tmp_path
):
    import subprocess
    import sys

    directory = tmp_path / "locks"

    monkeypatch.setattr(
        R, "_RISE_WRITE_LOCK_DIR", directory
    )

    child_code = """
import sys
from pathlib import Path
from plugins.trade.agents import x_rise_agent as R

R._RISE_WRITE_LOCK_DIR = Path(sys.argv[1])

try:
    with R._rise_wallet_write_lock("wallet-a"):
        sys.exit(1)
except R._RiseAccountBusy:
    print("CROSS_PROCESS_LOCK_PASS")
"""

    with R._rise_wallet_write_lock("wallet-a"):
        child = subprocess.run(
            [sys.executable, "-c", child_code, str(directory)],
            capture_output=True,
            text=True,
            timeout=15,
        )

    assert child.returncode == 0, child.stderr
    assert "CROSS_PROCESS_LOCK_PASS" in child.stdout
