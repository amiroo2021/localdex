from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_ondoperps_agent as O
from plugins.trade.ladder_math import (
    ladder_shape_valid,
    ladder_distribution_weights,
)


def metadata(**overrides):
    result = {
        "market": "SOL-USD",
        "quote_increment": D("0.01"),
        "base_increment": D("0.001"),
    }
    result.update(overrides)
    return result


def plan(**overrides):
    args = dict(
        start=D("100"),
        end=D("90"),
        count=10,
        total_volume=D("10"),
        side="buy",
        distribution="uniform",
        metadata=metadata(),
    )
    args.update(overrides)

    return O._build_ondo_ladder_children(**args)


def values(children):
    return (
        [D(row["price"]) for row in children],
        [D(row["size"]) for row in children],
    )


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("count", [2, 10, 50, 250, 1000])
def test_complete_ladder(distribution, side, count):
    start, end = (
        (D("100"), D("90"))
        if side == "buy"
        else (D("90"), D("100"))
    )

    children = plan(
        start=start,
        end=end,
        count=count,
        total_volume=D("1000"),
        side=side,
        distribution=distribution,
    )

    prices, sizes = values(children)

    assert len(children) == count
    assert prices[0] == start
    assert prices[-1] == end

    assert all(
        min(start, end) <= p <= max(start, end)
        for p in prices
    )

    assert prices == sorted(
        prices, reverse=(side == "buy")
    )

    assert all(p % D("0.01") == 0 for p in prices)
    assert all(s % D("0.001") == 0 for s in sizes)
    assert all(s > 0 for s in sizes)

    assert D("999") <= sum(sizes) <= D("1000")

    assert ladder_shape_valid(
        [int(s / D("0.001")) for s in sizes],
        distribution,
    )

    for row in children:
        assert row["market"] == "SOL-USD"
        assert row["side"] == side
        assert row["type"] == "limit"
        assert row["timeInForce"] == "GTC"


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_shared_weights(distribution):
    assert O._ladder_distribution_weights(
        10, distribution
    ) == ladder_distribution_weights(
        10, distribution
    )


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_volume_never_rounded_up(distribution):
    children = plan(
        total_volume=D("10.0009"),
        distribution=distribution,
    )

    _, sizes = values(children)

    assert sum(sizes) == D("10.000")


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_duplicate_prices_preserved(distribution):
    children = plan(
        start=D("100.01"),
        end=D("100.00"),
        count=100,
        total_volume=D("100"),
        distribution=distribution,
    )

    prices, sizes = values(children)

    assert len(children) == 100
    assert len(set(prices)) == 2
    assert sum(sizes) == D("100")


def test_prices_stay_inside_unaligned_range():
    children = plan(
        start=D("100.009"),
        end=D("99.991"),
    )

    prices, _ = values(children)

    assert prices == [D("100")] * 10


def test_single_price_compatibility_wrapper():
    assert O._build_ladder_prices(
        D("100"), D("90"), 1, D("0.01")
    ) == [D("95")]


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_minimum_constraints(distribution):
    children = plan(
        distribution=distribution,
        metadata=metadata(
            minimum_size="0.2",
            minimum_notional="20",
        ),
    )

    prices, sizes = values(children)

    assert len(children) == 10
    assert all(s >= D("0.2") for s in sizes)
    assert all(
        p * s >= D("20")
        for p, s in zip(prices, sizes)
    )

    assert sum(sizes) <= D("10")


@pytest.mark.parametrize("overrides", [
    {"count": 0},
    {"count": 1},
    {"count": 1001},
    {"total_volume": D("0")},
    {"total_volume": D("NaN")},
    {"total_volume": D("Infinity")},
    {"total_volume": D("0.001")},
    {"start": D("0")},
    {"start": D("NaN")},
    {"end": D("Infinity")},
    {"end": D("101")},
    {"side": "invalid"},
    {"distribution": "unsupported"},
    {
        "start": D("100.009"),
        "end": D("100.001"),
    },
    {"metadata": metadata(quote_increment=None)},
    {"metadata": metadata(base_increment=None)},
    {"metadata": metadata(quote_increment="0")},
    {"metadata": metadata(base_increment="-1")},
    {"metadata": metadata(base_increment="NaN")},
    {"metadata": metadata(minimum_size="-1")},
    {"metadata": metadata(minimum_notional="NaN")},
    {"metadata": metadata(minimum_notional="100000")},
    {"metadata": metadata(minimum_size="100")},
    {"metadata": metadata(max_qty="0.01")},
])
def test_invalid_plan(overrides):
    with pytest.raises(ValueError):
        plan(**overrides)


def confirmed_test_request(**overrides):
    """Simulate central preparation and user confirmation."""
    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
    )

    req = request(**overrides)
    req.setdefault("account", "offline-test")
    req.setdefault("exchange", O.name)
    req["operation"] = "ladder"

    instrument = O._ondo_ladder_constraint_snapshot(metadata())

    req["confirmed_plan"] = prepare_futures_ladder_plan(
        req, instrument
    )

    return req


def request(**overrides):
    result = {
        "symbol": "SOL",
        "side": "buy",
        "order_count": 10,
        "total_volume": "10",
        "start_price": "100",
        "end_price": "90",
        "distribution": "uniform",
        "dry_run": False,
    }

    result.update(overrides)
    return result


@pytest.fixture
def offline_agent(monkeypatch):
    monkeypatch.setattr(
        O, "_lookup_credentials",
        lambda account: {"offline": True},
    )

    monkeypatch.setattr(
        O, "_resolve_market_metadata",
        lambda *args: (metadata(), None),
    )

    submit = Mock()
    monkeypatch.setattr(O, "_signed_post", submit)

    verify = Mock(return_value=True)

    monkeypatch.setattr(
        O, "_verify_snapshot_with_backoff", verify
    )

    return submit, verify


@pytest.mark.parametrize("overrides", [
    {"total_volume": "NaN"},
    {"total_volume": "Infinity"},
    {"total_volume": "0.001"},
    {"start_price": "NaN"},
    {"end_price": "Infinity"},
    {"distribution": "unsupported"},
    {"order_count": 1},
    {"order_count": 1001},
    {"end_price": "110"},
])
def test_invalid_request_never_submits(
    offline_agent, overrides
):
    submit, verify = offline_agent

    result = O._ladder(
        "offline-test", request(**overrides)
    )

    assert result.error is not None
    submit.assert_not_called()
    verify.assert_not_called()


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_batch_execution_preserves_all_children(
    offline_agent, distribution
):
    submit, verify = offline_agent

    posted = []

    def fake_post(credentials, path, payload):
        assert path.endswith("/batch")

        chunk = payload["orders"]

        offset = len(posted)

        posted.extend(chunk)

        return {
            "addedOrders": [
                {"orderId": f"mock-{offset + i}"}
                for i in range(len(chunk))
            ],
            "failedOrders": [],
        }

    submit.side_effect = fake_post

    result = O._ladder(
        "offline-test",
        confirmed_test_request(
            order_count=45,
            total_volume="100",
            start_price="100.01",
            end_price="100.00",
            distribution=distribution,
        ),
    )

    assert result.error is None
    assert submit.call_count == 3

    assert [
        len(call.args[2]["orders"])
        for call in submit.call_args_list
    ] == [20, 20, 5]

    assert len(posted) == 45

    prices, sizes = values(posted)

    assert len(set(prices)) == 2
    assert sum(sizes) == D("100")

    verify.assert_called_once()


def test_batch_failure_continues_distinct_batches(
    offline_agent
):
    submit, verify = offline_agent

    submit.side_effect = RuntimeError(
        "Synthetic offline batch failure"
    )

    result = O._ladder(
        "offline-test",
        confirmed_test_request(
            order_count=45,
            total_volume="100",
        ),
    )

    assert result.error is not None
    assert submit.call_count == 3
    assert result.ladder.uncertain_child_count == 45
    assert result.ladder.not_attempted_child_count == 0
    verify.assert_not_called()


def test_unconfirmed_ladder_never_submits(offline_agent):
    submit, verify = offline_agent

    result = O._ladder("offline-test", request())

    assert result.error is not None
    submit.assert_not_called()



@pytest.mark.parametrize(
    "change",
    [
        "none",
        "reordered",
        "price",
        "size",
        "market",
        "side",
        "missing",
        "protective",
        "duplicate",
    ],
)
def test_ondo_ladder_real_verification(monkeypatch, change):
    import socket

    def blocked(*args, **kwargs):
        raise AssertionError("Live network access prohibited")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(O, "_signed_request", blocked)
    monkeypatch.setattr(O.time, "sleep", lambda _: None)

    monkeypatch.setattr(
        O, "_lookup_credentials",
        lambda account: {"offline": True},
    )

    monkeypatch.setattr(
        O, "_resolve_market_metadata",
        lambda *args: (metadata(), None),
    )

    posted = []
    batch_sizes = []
    verification_calls = []

    def fake_post(credentials, path, payload):
        assert path.endswith("/batch")

        chunk = payload["orders"]
        batch_sizes.append(len(chunk))

        added = []

        for child in chunk:
            oid = f"mock-{len(posted)}"

            posted.append({
                **child,
                "orderId": oid,
                "status": "open",
                "filledSize": "0",
                "closePosition": False,
                "reduceOnly": False,
            })

            added.append({"orderId": oid})

        return {
            "addedOrders": added,
            "failedOrders": [],
        }

    def fake_snapshot(credentials):
        verification_calls.append(True)

        rows = [dict(row) for row in posted]

        if change == "reordered":
            rows.reverse()
        elif change == "price":
            rows[0]["price"] = "999"
        elif change == "size":
            rows[0]["size"] = "999"
        elif change == "market":
            rows[0]["market"] = "BTC-USD.P"
        elif change == "side":
            rows[0]["side"] = "sell"
        elif change == "missing":
            rows.pop()
        elif change == "protective":
            rows[0]["reduceOnly"] = True
        elif change == "duplicate":
            rows.append(dict(rows[0]))

        return rows

    monkeypatch.setattr(O, "_signed_post", fake_post)

    monkeypatch.setattr(
        O, "_fetch_orders_for_verification", fake_snapshot
    )

    result = O._ladder(
        "offline-test",
        confirmed_test_request(
            order_count=45,
            total_volume="100",
        ),
    )

    assert batch_sizes == [20, 20, 5]
    assert len(posted) == 45
    assert verification_calls

    assert result.ladder is not None

    expected_verified = change in {"none", "reordered"}

    assert result.ladder.verified is expected_verified

    if expected_verified:
        assert result.success
        assert result.error is None
