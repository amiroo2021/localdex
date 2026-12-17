from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_aftermath_agent as A
from plugins.trade.ladder_math import (
    ladder_distribution_weights,
    ladder_shape_valid,
)



@pytest.fixture(autouse=True)
def offline_aftermath_capability(monkeypatch):
    """Isolate ladder tests from account capability discovery."""
    monkeypatch.setattr(
        A,
        "_resolve_cap_id",
        lambda *args, **kwargs: "0x" + "1" * 64,
    )


def plan(**overrides):
    args = dict(
        count=10,
        total=D("10"),
        start=D("100"),
        end=D("90"),
        side="buy",
        distribution="uniform",
        tick=D("0.01"),
        lot=D("0.001"),
        min_notional=D("1"),
    )
    args.update(overrides)
    request = {
        "exchange": "aftermath",
        "account": "offline-test",
        "symbol": "SOL",
        "side": args["side"],
        "distribution": args["distribution"],
        "order_count": args["count"],
        "total_volume": str(args["total"]),
        "start_price": str(args["start"]),
        "end_price": str(args["end"]),
    }

    market = {
        "minOrderUsdValue": str(args["min_notional"])
    }

    from unittest.mock import patch
    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
        confirmed_futures_children,
    )

    with patch.object(
        A, "_resolve_cap_id",
        return_value="0x" + "1" * 64,
    ), patch.object(
        A, "_price_increment",
        return_value=str(args["tick"]),
    ), patch.object(
        A, "_size_increment",
        return_value=str(args["lot"]),
    ), patch.object(
        A, "_market_params",
        return_value=market,
    ):
        instrument = A._aftermath_ladder_constraint_snapshot(
            market,
            {"account": "offline-test"},
            "SOL",
        )

    confirmed = prepare_futures_ladder_plan(
        request, instrument
    )

    return confirmed_futures_children(
        confirmed, request, instrument
    )


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("count", [1, 10, 50, 100, 250])
def test_complete_ladder(distribution, side, count):
    start, end = (
        (D("100"), D("90"))
        if side == "buy"
        else (D("90"), D("100"))
    )

    prices, sizes = plan(
        count=count,
        total=D("100"),
        start=start,
        end=end,
        side=side,
        distribution=distribution,
    )

    assert len(prices) == count
    assert len(sizes) == count
    assert prices[0] == start

    if count > 1:
        assert prices[-1] == end

    assert sum(sizes) <= D("100")
    assert sum(sizes) >= D("99.9")

    assert all(p % D("0.01") == 0 for p in prices)
    assert all(s % D("0.001") == 0 for s in sizes)
    assert all(s > 0 for s in sizes)

    assert all(
        p * s >= D("1")
        for p, s in zip(prices, sizes)
    )

    assert ladder_shape_valid(
        [int(s / D("0.001")) for s in sizes],
        distribution,
    )

    assert prices == sorted(
        prices, reverse=(side == "buy")
    )


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_shared_weights(distribution):
    assert A._ladder_distribution_weights(
        10, distribution
    ) == ladder_distribution_weights(
        10, distribution
    )


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_duplicate_prices(distribution):
    prices, sizes = plan(
        count=20,
        start=D("100.009"),
        end=D("100.001"),
        distribution=distribution,
    )

    assert len(prices) == 20
    assert len(sizes) == 20
    assert len(set(prices)) == 1
    assert sum(sizes) <= D("10")


def test_floor_price_semantics():
    prices, sizes = plan(
        count=2,
        start=D("100.009"),
        end=D("90.009"),
    )

    assert prices == [D("100.00"), D("90.00")]


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_minimum_notional(distribution):
    prices, sizes = plan(
        total=D("10"),
        min_notional=D("20"),
        distribution=distribution,
    )

    assert all(
        p * s >= D("20")
        for p, s in zip(prices, sizes)
    )

    assert sum(sizes) <= D("10")


@pytest.mark.parametrize("overrides", [
    {"count": 0},
    {"total": D("0")},
    {"total": D("NaN")},
    {"total": D("Infinity")},
    {"total": D("0.001")},
    {"start": D("0")},
    {"end": D("101")},
    {"tick": D("0")},
    {"lot": D("0")},
    {"min_notional": D("-1")},
    {"min_notional": D("100000")},
    {"distribution": "unsupported"},
    {"side": "invalid"},
])
def test_invalid_plan(overrides):
    with pytest.raises(ValueError):
        plan(**overrides)


def persisted_plan(prices, sizes):
    return [
        {
            "index": i,
            "price": str(p),
            "size": str(s),
            "state": "unsubmitted",
            "client_order_id": str(i + 100),
        }
        for i, (p, s) in enumerate(zip(prices, sizes))
    ]


def test_matching_resume():
    prices, sizes = plan()
    restored = persisted_plan(prices, sizes)

    restored[0]["state"] = "confirmed"

    assert A._aftermath_resume_plan_matches(
        restored, prices, sizes
    )


@pytest.mark.parametrize("change", [
    "price",
    "size",
    "duplicate_index",
    "missing_child",
    "missing_id",
    "invalid_state",
    "missing_plan",
])
def test_changed_resume_rejected(change):
    prices, sizes = plan()
    restored = persisted_plan(prices, sizes)

    if change == "price":
        restored[0]["price"] = "999"

    elif change == "size":
        restored[0]["size"] = "999"

    elif change == "duplicate_index":
        restored[1]["index"] = 0

    elif change == "missing_child":
        restored.pop()

    elif change == "missing_id":
        restored[0].pop("client_order_id")

    elif change == "invalid_state":
        restored[0]["state"] = "invalid"

    elif change == "missing_plan":
        restored = None

    assert not A._aftermath_resume_plan_matches(
        restored, prices, sizes
    )


@pytest.mark.parametrize("resume", [False, True])
def test_invalid_plan_never_submits(monkeypatch, resume):
    monkeypatch.setattr(
        A, "_find_market", lambda *args: {}
    )
    monkeypatch.setattr(
        A, "_market_params", lambda *args: {
            "minOrderUsdValue": "1"
        }
    )
    monkeypatch.setattr(
        A, "_price_increment", lambda *args: "0.01"
    )
    monkeypatch.setattr(
        A, "_size_increment", lambda *args: "0.001"
    )

    submit = Mock(
        side_effect=AssertionError("Unexpected submission")
    )

    monkeypatch.setattr(A, "_sign_and_submit", submit)
    monkeypatch.setattr(A, "_post_json", submit)
    monkeypatch.setattr(A, "_new_order", submit)

    failure = Mock()
    monkeypatch.setattr(A, "make_failure", failure)

    credentials = {"account": "offline-test"}

    request = {
        "exchange": A.name,
        "account": credentials["account"],
        "symbol": "SOL",
        "side": "buy",
        "order_count": 10,
        "total_volume": "10",
        "start_price": "100",
        "end_price": "90",
        "distribution": (
            "uniform" if resume else "unsupported"
        ),
        "resume": resume,
        "dry_run": False,
    }

    if resume:
        from plugins.trade.ladder_math import (
            prepare_futures_ladder_plan,
        )

        instrument = A._aftermath_ladder_constraint_snapshot(
            {}, credentials, request["symbol"]
        )

        request["confirmed_plan"] = (
            prepare_futures_ladder_plan(request, instrument)
        )

        request["execution_id"] = "offline-mismatch-test"

        # Deliberately incomplete recovery state.
        # The confirmed ladder itself remains valid.
        request["child_states"] = [
            {
                "index": 0,
                "price": "1",
                "size": "1",
                "state": "confirmed",
                "client_order_id": "invalid-recovery-child",
            }
        ]

    A._ladder(credentials, request)

    submit.assert_not_called()
    failure.assert_called_once()

    expected = (
        "LADDER_RESUME_PLAN_MISMATCH"
        if resume else "INVALID_LADDER_PLAN"
    )

    assert failure.call_args.kwargs["code"] == expected
