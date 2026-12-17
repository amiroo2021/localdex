from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_qfex_agent as Q
from plugins.trade.ladder_math import ladder_shape_valid


DISTRIBUTIONS = [
    "uniform",
    "half_gaussian",
    "gaussian",
]


def market(
    tick="0.01",
    step="0.001",
    minimum="0.001",
):
    return {
        "symbol": "SOLUSDT",
        "tick_size": tick,
        "lot_size": step,
        "min_quantity": minimum,
    }


def plan(**overrides):
    args = {
        "start": D("100"),
        "end": D("90"),
        "count": 10,
        "total": D("100"),
        "side": "buy",
        "distribution": "uniform",
        "row": market(),
    }

    args.update(overrides)

    return Q._build_qfex_ladder_plan(**args)


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("count", [1, 2, 10, 50, 100, 200])
def test_complete_ladder(distribution, side, count):
    start, end = (
        (D("100"), D("90"))
        if side == "buy"
        else (D("90"), D("100"))
    )

    prices, sizes = plan(
        start=start,
        end=end,
        count=count,
        total=D("1000"),
        side=side,
        distribution=distribution,
    )

    assert len(prices) == len(sizes) == count
    assert prices[0] == start

    if count > 1:
        assert prices[-1] == end

    assert prices == sorted(
        prices, reverse=(side == "buy")
    )

    assert all(
        min(start, end) <= p <= max(start, end)
        for p in prices
    )

    assert all(p % D("0.01") == 0 for p in prices)
    assert all(s % D("0.001") == 0 for s in sizes)
    assert all(s > 0 for s in sizes)

    assert sum(sizes) == D("1000")

    assert ladder_shape_valid(
        [int(s / D("0.001")) for s in sizes],
        distribution,
    )


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_volume_floor(distribution):
    _, sizes = plan(
        total=D("10.0009"),
        distribution=distribution,
    )

    assert sum(sizes) == D("10")


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_duplicate_prices(distribution):
    prices, sizes = plan(
        start=D("100.01"),
        end=D("100"),
        count=100,
        total=D("100"),
        distribution=distribution,
    )

    assert len(prices) == len(sizes) == 100
    assert len(set(prices)) == 2
    assert sum(sizes) == D("100")


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_nonstandard_increments(distribution):
    prices, sizes = plan(
        start=D("100.12"),
        end=D("90.13"),
        total=D("100.009"),
        distribution=distribution,
        row=market(
            tick="0.25",
            step="0.005",
            minimum="0.007",
        ),
    )

    assert len(prices) == len(sizes) == 10

    assert all(
        D("90.13") <= p <= D("100.12")
        for p in prices
    )

    assert all(p % D("0.25") == 0 for p in prices)
    assert all(s % D("0.005") == 0 for s in sizes)
    assert all(s >= D("0.007") for s in sizes)

    assert sum(sizes) == D("100.005")


def test_minimum_rounds_up():
    _, sizes = plan(
        count=2,
        total=D("0.02"),
        row=market(
            step="0.005",
            minimum="0.007",
        ),
    )

    assert sizes == [D("0.01"), D("0.01")]


def test_minimum_does_not_round_down():
    _, sizes = plan(
        count=2,
        total=D("0.02"),
        row=market(
            step="0.005",
            minimum="0.006",
        ),
    )

    assert sizes == [D("0.01"), D("0.01")]


@pytest.mark.parametrize("end", ["90", "100", "110"])
def test_single_order_start(end):
    prices, sizes = plan(
        count=1,
        end=D(end),
    )

    assert prices == [D("100")]
    assert sizes == [D("100")]


def test_unaligned_single_order_rejected():
    with pytest.raises(ValueError):
        plan(
            count=1,
            start=D("100.005"),
        )


def test_unaligned_range():
    prices, _ = plan(
        start=D("100.009"),
        end=D("99.991"),
    )

    assert prices == [D("100")] * 10


def test_optional_minimum_absent():
    row = market()

    del row["min_quantity"]

    _, sizes = plan(row=row)

    assert all(s >= D("0.001") for s in sizes)


def test_zero_minimum_uses_increment():
    _, sizes = plan(
        row=market(minimum="0"),
    )

    assert all(s >= D("0.001") for s in sizes)


def test_compatibility_allocator():
    sizes = Q._ladder_sizes(
        D("10.0009"),
        10,
        "gaussian",
        D("0.001"),
        D("0.005"),
    )

    assert len(sizes) == 10
    assert sum(sizes) == D("10")
    assert min(sizes) >= D("0.005")


@pytest.mark.parametrize("overrides", [
    {"count": 0},
    {"count": 201},
    {"total": D("0")},
    {"total": D("NaN")},
    {"total": D("Infinity")},
    {"total": D("0.0001")},
    {"start": D("0")},
    {"start": D("NaN")},
    {"end": D("Infinity")},
    {"end": D("110")},
    {"side": "invalid"},
    {"distribution": "unsupported"},
    {
        "start": D("100.009"),
        "end": D("100.001"),
    },
    {
        "count": 2,
        "total": D("0.015"),
        "row": market(
            step="0.005",
            minimum="0.007",
        ),
    },
    {
        "count": 2,
        "total": D("0.015"),
        "row": market(
            step="0.005",
            minimum="0.006",
        ),
    },
    {"row": None},
    {"row": {}},
])
def test_impossible_plan(overrides):
    with pytest.raises(ValueError):
        plan(**overrides)


@pytest.mark.parametrize("key", [
    "tick_size",
    "lot_size",
])
@pytest.mark.parametrize("value", [
    "0", "-1", "NaN", "Infinity", "invalid", "", None,
])
def test_invalid_required_metadata(key, value):
    row = market()
    row[key] = value

    with pytest.raises(ValueError):
        plan(row=row)


@pytest.mark.parametrize("key", [
    "tick_size",
    "lot_size",
])
def test_missing_required_metadata(key):
    row = market()
    del row[key]

    with pytest.raises(ValueError):
        plan(row=row)


@pytest.mark.parametrize("value", [
    "-1", "NaN", "Infinity", "invalid",
])
def test_invalid_minimum(value):
    with pytest.raises(ValueError):
        plan(row=market(minimum=value))


def test_wire_price_precision_loss():
    with pytest.raises(ValueError, match="precision"):
        plan(
            count=1,
            start=D("100.00000000000000001"),
            end=D("100"),
            row=market(
                tick="0.00000000000000001",
            ),
        )


def test_wire_quantity_precision_loss():
    with pytest.raises(ValueError, match="precision"):
        plan(
            count=1,
            total=D("100.00000000000000001"),
            row=market(
                step="0.00000000000000001",
                minimum="0.00000000000000001",
            ),
        )


def confirmed_test_request(**overrides):
    """Simulate central preparation and user confirmation."""
    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
    )

    req = request(**overrides)
    req.setdefault("account", "offline-test")
    req.setdefault("exchange", Q.name)
    req["operation"] = "ladder"

    instrument = Q._qfex_ladder_constraint_snapshot(market())

    req["confirmed_plan"] = prepare_futures_ladder_plan(
        req, instrument
    )

    return req


def request(**overrides):
    args = {
        "symbol": "SOL",
        "side": "buy",
        "distribution": "uniform",
        "order_count": 10,
        "total_volume": "100",
        "start_price": "100",
        "end_price": "90",
        "dry_run": False,
    }

    args.update(overrides)

    return args


def child_success(order_id):
    return SimpleNamespace(
        success=True,
        order=SimpleNamespace(
            verified=True,
            exchange_order_id=order_id,
        ),
        error=None,
    )


def child_failure(message="insufficient balance"):
    return SimpleNamespace(
        success=False,
        order=None,
        error=SimpleNamespace(message=message),
    )


@pytest.fixture
def offline_agent(monkeypatch):
    row = market()

    monkeypatch.setattr(
        Q,
        "_lookup_credentials",
        lambda account: {
            "account": account,
            "public_key": "OFFLINE_TEST",
            "secret_key": "OFFLINE_TEST",
        },
    )

    monkeypatch.setattr(
        Q,
        "_native_symbol",
        lambda symbol: "SOLUSDT",
    )

    monkeypatch.setattr(
        Q,
        "_qfex_side",
        lambda side: side.upper(),
    )

    metadata = Mock(return_value=row)

    monkeypatch.setattr(
        Q,
        "_find_refdata_symbol",
        metadata,
    )

    monkeypatch.setattr(
        Q,
        "_display_symbol",
        lambda symbol: "SOL",
    )

    accepted = []

    def fake_order(account, payload):
        accepted.append(payload)

        return child_success(str(len(accepted)))

    submit = Mock(side_effect=fake_order)

    confirmed_rows = []

    class OfflineSession:
        def __init__(self, credentials):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def submit(self, account, payload):
            result = submit(account, payload)

            if (
                result.success
                and result.order is not None
                and result.order.verified
            ):
                confirmed_rows.append({
                    "symbol": payload["symbol"],
                    "side": payload["side"].upper(),
                    "client_order_id": payload["client_order_id"],
                    "order_id": result.order.exchange_order_id,
                    "status": "ACK",
                    "quantity": payload["volume"],
                    "quantity_remaining": payload["volume"],
                })

            return result

    monkeypatch.setattr(
        Q,
        "_QfexLadderSession",
        OfflineSession,
    )

    monkeypatch.setattr(
        Q,
        "_ws_command",
        lambda *args, **kwargs: {
            "all_orders_response": {
                "orders": confirmed_rows,
            },
        },
    )

    monkeypatch.setattr(
        Q.time,
        "sleep",
        lambda seconds: None,
    )

    return row, metadata, submit


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_successful_submission(
    offline_agent, distribution
):
    row, metadata, submit = offline_agent

    result = Q._ladder(
        "offline-test",
        confirmed_test_request(
            distribution=distribution,
            total_volume="10.0009",
        ),
    )

    assert result.error is None
    assert result.ladder.verified
    assert result.ladder.requested_order_count == 10
    assert result.ladder.submitted_order_count == 10
    assert result.ladder.distribution == distribution

    assert D(
        result.ladder.requested_volume
    ) == D("10.0009")

    assert D(
        result.ladder.submitted_volume
    ) == D("10")

    assert submit.call_count == 10

    metadata.assert_called_once_with("SOLUSDT")

    payloads = [
        call.args[1]
        for call in submit.call_args_list
    ]

    client_ids = [
        payload["client_order_id"]
        for payload in payloads
    ]

    assert len(set(client_ids)) == 10

    assert all(
        len(client_id) == 32
        for client_id in client_ids
    )

    assert all(
        payload["symbol"] == "SOLUSDT"
        for payload in payloads
    )

    assert all(
        payload["side"] == "buy"
        for payload in payloads
    )

    assert sum(
        D(payload["volume"])
        for payload in payloads
    ) == D("10")

    assert all(
        D(payload["price"]) % D("0.01") == 0
        for payload in payloads
    )

    assert ladder_shape_valid(
        [
            int(D(payload["volume"]) / D("0.001"))
            for payload in payloads
        ],
        distribution,
    )


def test_partial_submission(offline_agent):
    row, metadata, submit = offline_agent

    submit.side_effect = [
        child_success("1"),
        child_failure(),
        child_success("3"),
    ]

    result = Q._ladder(
        "offline-test",
        confirmed_test_request(
            order_count=3,
            total_volume="3",
        ),
    )

    assert result.error is not None
    assert result.ladder.partial
    assert not result.ladder.verified
    assert result.ladder.submitted_order_count == 2
    assert result.ladder.omitted_order_count == 1

    assert D(
        result.ladder.submitted_volume
    ) == D("2")

    assert submit.call_count == 3


def test_unverified_child_not_counted(offline_agent):
    row, metadata, submit = offline_agent

    submit.side_effect = [
        child_success("1"),
        SimpleNamespace(
            success=True,
            order=SimpleNamespace(
                verified=False,
                exchange_order_id="2",
            ),
            error=None,
        ),
    ]

    result = Q._ladder(
        "offline-test",
        confirmed_test_request(
            order_count=2,
            total_volume="2",
        ),
    )

    assert result.error is not None
    assert result.ladder.partial
    assert not result.ladder.verified
    assert result.ladder.submitted_order_count == 1


@pytest.mark.parametrize("overrides", [
    {"total_volume": "NaN"},
    {"total_volume": "Infinity"},
    {"total_volume": "0.0001"},
    {"start_price": "NaN"},
    {"end_price": "Infinity"},
    {"end_price": "110"},
    {"order_count": 201},
    {"order_count": "1.5"},
    {"side": "invalid"},
    {"distribution": "unsupported"},
    {
        "start_price": "100.009",
        "end_price": "100.001",
    },
])
def test_invalid_request_never_submits(
    offline_agent, overrides
):
    row, metadata, submit = offline_agent

    result = Q._ladder(
        "offline-test",
        request(**overrides),
    )

    assert result.error is not None

    submit.assert_not_called()


@pytest.mark.parametrize("missing_key", [
    "tick_size",
    "lot_size",
])
def test_invalid_metadata_never_submits(
    offline_agent, missing_key
):
    row, metadata, submit = offline_agent

    del row[missing_key]

    result = Q._ladder(
        "offline-test",
        request(),
    )

    assert result.error is not None

    submit.assert_not_called()


def test_unknown_instrument_never_submits(
    offline_agent
):
    row, metadata, submit = offline_agent

    metadata.return_value = None

    result = Q._ladder(
        "offline-test",
        request(),
    )

    assert result.error is not None

    submit.assert_not_called()


def test_impossible_minimum_never_submits(
    offline_agent
):
    row, metadata, submit = offline_agent

    row["min_quantity"] = "10"

    result = Q._ladder(
        "offline-test",
        request(total_volume="1"),
    )

    assert result.error is not None

    submit.assert_not_called()


def test_single_child_submission(offline_agent):
    row, metadata, submit = offline_agent

    result = Q._ladder(
        "offline-test",
        confirmed_test_request(
            order_count=1,
            total_volume="1",
            start_price="100",
            end_price="100",
            distribution="gaussian",
        ),
    )

    assert result.error is None
    assert result.ladder.verified

    submit.assert_called_once()

    payload = submit.call_args.args[1]

    assert D(payload["price"]) == D("100")
    assert D(payload["volume"]) == D("1")


def test_200_child_execution(offline_agent):
    _, _, submit = offline_agent

    result = Q._ladder(
        "offline-test",
        confirmed_test_request(
            order_count=200,
            total_volume="200",
        ),
    )

    assert result.error is None
    assert result.ladder.verified
    assert result.ladder.submitted_order_count == 200
    assert submit.call_count == 200

    ids = {
        call.args[1]["client_order_id"]
        for call in submit.call_args_list
    }

    assert len(ids) == 200


def test_reconciliation_failure_warns_against_replay(
    offline_agent, monkeypatch
):
    _, _, submit = offline_agent

    def unavailable(*args, **kwargs):
        raise RuntimeError("snapshot unavailable")

    monkeypatch.setattr(Q, "_ws_command", unavailable)

    result = Q._ladder(
        "offline-test",
        confirmed_test_request(order_count=3, total_volume="3"),
    )

    assert result.error is not None
    assert not result.ladder.verified
    assert submit.call_count == 3
    assert "may already exist" in result.error.message


def test_unconfirmed_ladder_never_submits(offline_agent):
    row, metadata, submit = offline_agent

    result = Q._ladder("offline-test", request())

    assert result.error is not None
    submit.assert_not_called()
