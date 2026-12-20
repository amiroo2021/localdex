from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_nado_agent as N


@pytest.fixture
def setup_batch(monkeypatch):
    credentials = {
        "account": "offline-test",
        "owner": "offline-owner",
    }

    meta = {
        "product_id": 4,
        "price_increment_x18": int(D("0.01") * N.X18),
        "size_increment": int(D("0.001") * N.X18),
        "min_size": int(D("10") * N.X18),
    }

    limiter = Mock()

    monkeypatch.setattr(
        N.nado_rate_limit, "LIMITER", limiter
    )

    monkeypatch.setattr(
        N, "_sender_hex", lambda _: "0x" + "00" * 32
    )

    nonces = iter(range(1001, 1100))

    def nonce():
        assert limiter.acquire.called
        return next(nonces)

    monkeypatch.setattr(N, "_gen_nonce", nonce)

    signer = Mock(return_value="offline-signature")
    monkeypatch.setattr(N, "_sign_place_order", signer)

    monkeypatch.setattr(N.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        N, "_fetch_open_orders", lambda *a, **k: []
    )

    transport = Mock()
    monkeypatch.setattr(N, "_http_json", transport)

    def submit(side="buy"):
        return N._place_limit_batch(
            credentials,
            private_key="offline-key",
            contracts={"chain_id": 1},
            meta=meta,
            side=side,
            children=[
                (D("100"), D("1")),
                (D("99"), D("2")),
            ],
        )

    return submit, transport, limiter, signer


def response(rows):
    return {
        "status": "success",
        "data": {"place_orders": rows},
    }


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_native_batch_success(setup_batch, side):
    submit, transport, limiter, signer = setup_batch

    transport.return_value = response([
        {"digest": "digest-1"},
        {"digest": "digest-2"},
    ])

    result = submit(side)

    assert len(result) == 2
    assert all(r["ok"] for r in result)

    assert transport.call_count == 1
    assert signer.call_count == 2
    assert limiter.acquire_order_count.call_count == 0

    assert limiter.acquire.call_args.kwargs["weight"] == 2

    payload = transport.call_args.kwargs["payload"]

    batch = payload["place_orders"]

    assert batch["stop_on_failure"] is False
    assert len(batch["orders"]) == 2

    orders = batch["orders"]

    assert orders[0]["order"]["nonce"] != orders[1]["order"]["nonce"]

    assert N._request_weight(payload, "execute") == 2

    for order in orders:
        amount = int(order["order"]["amount"])
        assert (amount > 0) == (side == "buy")

        assert "spot_leverage" not in order

    assert sum(r["size"] for r in result) == D("3")


def test_partial_rejection(setup_batch):
    submit, transport, _, _ = setup_batch

    transport.return_value = response([
        {"digest": "digest-1"},
        {"error": "Insufficient margin"},
    ])

    result = submit()

    assert [r["outcome"] for r in result] == [
        "accepted", "rejected"
    ]

    assert transport.call_count == 1


@pytest.mark.parametrize("rows", [
    [],
    [{"digest": "digest-1"}],
    [{"digest": "same"}, {"digest": "same"}],
    [{}, {}],
    [None, None],
])
def test_ambiguous_acknowledgment(setup_batch, rows):
    submit, transport, _, _ = setup_batch

    transport.return_value = response(rows)

    result = submit()

    assert len(result) == 2
    assert all(r["outcome"] == "unknown" for r in result)
    assert not any(r["ok"] for r in result)
    assert transport.call_count == 1


def test_timeout_never_replayed(setup_batch):
    submit, transport, _, _ = setup_batch

    transport.side_effect = TimeoutError(
        "Synthetic timeout"
    )

    result = submit()

    assert all(r["outcome"] == "unknown" for r in result)
    assert transport.call_count == 1


def test_admission_failure_never_submitted(setup_batch):
    submit, transport, limiter, signer = setup_batch

    limiter.acquire.side_effect = (
        N.nado_rate_limit.RateLimitExceeded(
            "Synthetic admission refusal"
        )
    )

    result = submit()

    assert all(
        r["outcome"] == "unsubmitted" for r in result
    )

    assert all(r["rate_limited"] for r in result)
    assert transport.call_count == 0
    assert signer.call_count == 0


def test_signing_failure_never_submitted(setup_batch):
    submit, transport, _, signer = setup_batch

    signer.side_effect = ValueError(
        "Synthetic signing failure"
    )

    result = submit()

    assert all(
        r["outcome"] == "unsubmitted" for r in result
    )

    assert transport.call_count == 0


@pytest.mark.parametrize(
    "scenario,accepted,unknown,unsubmitted,expected_batches,verified",
    [
        ("success", 6, 0, 0, 3, True),
        ('timeout', 4, 2, 0, 3, False),
        ("missing_open_order", 6, 0, 0, 3, False),
        ("verification_error", 6, 0, 0, 3, False),
    ],
)
def test_complete_native_ladder(
    monkeypatch,
    scenario,
    accepted,
    unknown,
    unsubmitted,
    expected_batches,
    verified,
):
    # Exercise the repository default without overrides.
    monkeypatch.delenv(
        "NADO_LADDER_SUBMISSION_MODE", raising=False
    )

    credentials = {
        "account": "offline-test",
        "owner": "offline-owner",
    }

    meta = {
        "symbol": "SOL-PERP",
        "product_id": 4,
        "type": "perp",
        "price_increment_x18": int(D("0.01") * N.X18),
        "size_increment": int(D("0.001") * N.X18),
        "min_size": int(D("10") * N.X18),
        "tick_size": D("0.01"),
        "qty_step": D("0.001"),
        "min_notional": D("10"),
    }

    monkeypatch.setattr(
        N, "_lookup_credentials", lambda _: credentials
    )
    monkeypatch.setattr(
        N, "_require_signer", lambda _: "offline-key"
    )
    monkeypatch.setattr(
        N, "_resolve_symbol_meta", lambda *a, **kw: meta
    )
    monkeypatch.setattr(
        N, "_ensure_contracts",
        lambda _: {"chain_id": 1}
    )
    monkeypatch.setattr(
        N, "_display_symbol", lambda _: "SOL-PERP"
    )
    monkeypatch.setattr(N.time, "sleep", lambda _: None)

    monkeypatch.setattr(N, "_NADO_NATIVE_BATCH_SIZE", 2)

    calls = []
    accepted_ids = []
    progress = []

    def submit_batch(credentials, **kwargs):
        calls.append(kwargs["children"])
        reports = []

        failed = (
            scenario == "timeout"
            and len(calls) == 2
        )

        for price, size in kwargs["children"]:
            digest = None

            if not failed:
                digest = f"digest-{len(accepted_ids) + 1}"
                accepted_ids.append(digest)

            reports.append({
                "ok": not failed,
                "digest": digest,
                "outcome": (
                    "unknown" if failed else "accepted"
                ),
                "error": (
                    "Synthetic timeout" if failed else None
                ),
                "price": price,
                "size": size,
            })

        return reports

    monkeypatch.setattr(
        N, "_place_limit_batch", submit_batch
    )

    def fetch_orders(*args, **kwargs):
        if scenario == "verification_error":
            raise TimeoutError("Verification unavailable")

        ids = accepted_ids

        if scenario == "missing_open_order":
            ids = ids[:-1]

        return [{"digest": oid} for oid in ids]

    monkeypatch.setattr(
        N, "_fetch_open_orders", fetch_orders
    )

    result = N._ladder(
        "offline-test",
        _confirmed_execution_request(meta, {
            "symbol": "SOL-PERP",
            "side": "buy",
            "distribution": "uniform",
            "order_count": 6,
            "total_volume": "12",
            "start_price": "100",
            "end_price": "90",
            "on_progress": lambda frame: progress.append(frame),
        }),
    )

    ladder = result.ladder

    assert ladder is not None, result
    assert len(calls) == expected_batches
    assert ladder.batch_count == expected_batches
    assert ladder.accepted_child_count == accepted
    assert ladder.uncertain_child_count == unknown
    assert ladder.not_attempted_child_count == unsubmitted
    assert ladder.verified is verified

    assert (
        accepted + unknown + unsubmitted
        == 6
    )

    assert progress
    assert all(
        frame["placed"] <= accepted
        for frame in progress
    )


def test_native_batch_default_size():
    assert N._NADO_NATIVE_BATCH_SIZE == 10


def test_native_batch_weight_accounting():
    orders = [{} for _ in range(10)]

    payload = {
        "place_orders": {"orders": orders}
    }

    assert N._request_weight(payload, "execute") == 10

    orders[0]["spot_leverage"] = False

    assert N._request_weight(payload, "execute") == 29


def test_native_batch_real_limiter_admission():
    limiter = N.nado_rate_limit.NadoRateLimiter(
        safety_margin=0.8
    )

    limiter.acquire(
        kind="execute",
        key="offline-wallet",
        weight=10,
        host="gateway",
    )

    assert limiter.stats["execute_weight"] == 10
    assert limiter.stats["executes"] == 1


def test_failed_envelope_not_accepted(setup_batch):
    submit, transport, _, _ = setup_batch

    transport.return_value = {
        "status": "failure",
        "error": "Synthetic exchange failure",
        "data": {
            "place_orders": [
                {"digest": "digest-1"},
                {"digest": "digest-2"},
            ]
        },
    }

    result = submit()

    assert all(
        r["outcome"] == "unknown" for r in result
    )
    assert transport.call_count == 1


@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("exact", 2),
        ("wrong_nonce", 0),
        ("wrong_price", 0),
        ("wrong_amount", 0),
        ("duplicate", 0),
        ("partial", 1),
    ],
)
def test_native_batch_reconciliation(
    monkeypatch, setup_batch, scenario, expected
):
    submit, transport, _, _ = setup_batch

    transport.return_value = {
        "status": "success",
        "data": {"unexpected_format": True},
    }

    def fetch(*args, **kwargs):
        payload = transport.call_args.kwargs["payload"]

        orders = payload["place_orders"]["orders"]

        rows = []

        for i, item in enumerate(orders):
            row = dict(item["order"])
            row["digest"] = f"recovered-{i}"

            if scenario == "wrong_nonce":
                row["nonce"] = str(int(row["nonce"]) + 10000)

            if scenario == "wrong_price":
                row["priceX18"] = str(int(row["priceX18"]) + 1)

            if scenario == "wrong_amount":
                row["amount"] = str(int(row["amount"]) + 1)

            rows.append(row)

        if scenario == "duplicate":
            rows += [dict(r) for r in rows]

        if scenario == "partial":
            rows = rows[:1]

        return rows

    monkeypatch.setattr(N, "_fetch_open_orders", fetch)

    result = submit()

    assert sum(r["ok"] for r in result) == expected
    assert transport.call_count == 1

    assert sum(
        r["outcome"] == "unknown" for r in result
    ) == 2 - expected


def test_live_gateway_direct_list_response(setup_batch):
    submit, transport, _, _ = setup_batch

    transport.return_value = {
        "status": "success",
        "data": [
            {"digest": "digest-1", "error": None},
            {"digest": "digest-2", "error": None},
        ],
        "request_type": "place_orders",
    }

    result = submit()

    assert len(result) == 2
    assert all(r["ok"] for r in result)

    assert [r["digest"] for r in result] == [
        "digest-1", "digest-2"
    ]

    assert transport.call_count == 1


def test_live_gateway_direct_list_partial_rejection(setup_batch):
    submit, transport, _, _ = setup_batch

    transport.return_value = {
        "status": "success",
        "data": [
            {"digest": "digest-1", "error": None},
            {"digest": None, "error": "Insufficient margin"},
        ],
        "request_type": "place_orders",
    }

    result = submit()

    assert [r["outcome"] for r in result] == [
        "accepted", "rejected"
    ]

    assert transport.call_count == 1


def _confirmed_execution_request(meta, request):
    """Prepare a centrally validated plan for offline execution tests."""
    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
    )

    routed = dict(
        request,
        operation="ladder",
        exchange="nado",
        account="offline-test",
    )

    instrument = N._nado_ladder_constraint_snapshot(meta)

    routed["confirmed_plan"] = prepare_futures_ladder_plan(
        routed, instrument
    )

    return routed
