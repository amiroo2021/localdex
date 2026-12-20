from decimal import Decimal as D

import pytest

from plugins.trade.agents import x_lighter_agent as L
from plugins.trade.ladder_math import (
    ladder_shape_valid,
    ladder_distribution_weights,
)



def _central_lighter_children(
    *,
    side,
    distribution,
    order_count,
    total_volume,
    start_price,
    end_price,
    size_decimals,
    price_decimals,
    min_base_amount,
    min_quote_amount=None,
):
    from decimal import Decimal
    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
    )

    market = {
        "market_id": 1,
        "size_decimals": size_decimals,
        "price_decimals": price_decimals,
        "min_base_amount": min_base_amount,
        "min_quote_amount": min_quote_amount,
    }

    credentials = {
        "base_url": "https://offline.invalid",
        "account_index": 1,
    }

    snapshot = L._lighter_ladder_constraint_snapshot(
        market, credentials, "SOL"
    )

    request = {
        "exchange": "lighter",
        "account": "offline-test",
        "symbol": "SOL",
        "side": side,
        "distribution": distribution,
        "order_count": order_count,
        "total_volume": total_volume,
        "start_price": start_price,
        "end_price": end_price,
    }

    plan = prepare_futures_ladder_plan(
        request, snapshot
    )

    children = [
        {
            "price": Decimal(child["price"]),
            "size": Decimal(child["size"]),
        }
        for child in plan["children"]
    ]

    submitted_volume = sum(
        (child["size"] for child in children),
        Decimal("0"),
    )

    return children, submitted_volume, 0


def plan(**overrides):
    args = dict(
        side="buy",
        distribution="uniform",
        order_count=10,
        total_volume=D("10"),
        start_price=D("100"),
        end_price=D("90"),
        size_decimals=3,
        price_decimals=2,
        min_base_amount=D("0.001"),
    )
    args.update(overrides)
    return _central_lighter_children(**args)


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_distribution_and_direction(distribution, side):
    start, end = (
        (D("100"), D("90"))
        if side == "buy"
        else (D("90"), D("100"))
    )

    children, total, omitted = plan(
        side=side,
        distribution=distribution,
        start_price=start,
        end_price=end,
    )

    assert len(children) == 10
    assert total == D("10")
    assert omitted == 0

    prices = [c["price"] for c in children]

    assert prices == sorted(
        prices, reverse=(side == "buy")
    )

    assert all(
        D("90") <= p <= D("100")
        for p in prices
    )

    units = [
        int(c["size"] / D("0.001"))
        for c in children
    ]

    assert ladder_shape_valid(
        units, distribution
    )


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_shared_weights(distribution):
    assert L._ladder_distribution_weights(
        11, distribution
    ) == ladder_distribution_weights(
        11, distribution
    )


def test_never_round_volume_up():
    children, total, omitted = plan(
        total_volume=D("1.0009")
    )

    assert total == D("1.000")
    assert total <= D("1.0009")
    assert len(children) == 10
    assert omitted == 0


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_minimum_quantity_redistribution(distribution):
    children, total, omitted = plan(
        distribution=distribution,
        total_volume=D("1"),
        min_base_amount=D("0.05"),
    )

    assert len(children) == 10
    assert total == D("1")
    assert omitted == 0

    assert all(
        c["size"] >= D("0.05")
        for c in children
    )


def test_insufficient_quantity_rejected():
    with pytest.raises(ValueError):
        plan(
            total_volume=D("0.49"),
            min_base_amount=D("0.05"),
        )


def test_duplicate_prices_preserved():
    children, total, omitted = plan(
        start_price=D("100.01"),
        end_price=D("100.00"),
    )

    assert len(children) == 10
    assert len({
        c["price"] for c in children
    }) == 2

    assert total == D("10")
    assert omitted == 0


def test_price_precision_inside_range():
    children, _, _ = plan(
        start_price=D("100.009"),
        end_price=D("99.991"),
    )

    assert len(children) == 10

    assert all(
        c["price"] == D("100.00")
        for c in children
    )


def test_no_valid_price_rejected():
    with pytest.raises(ValueError):
        plan(
            start_price=D("100.009"),
            end_price=D("100.001"),
        )


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_minimum_quote_amount(distribution):
    children, total, omitted = plan(
        distribution=distribution,
        total_volume=D("10"),
        min_quote_amount=D("20"),
    )

    assert len(children) == 10
    assert total == D("10")
    assert omitted == 0

    assert all(
        c["price"] * c["size"] >= D("20")
        for c in children
    )


def test_insufficient_quote_notional_rejected():
    with pytest.raises(ValueError):
        plan(
            total_volume=D("1"),
            min_quote_amount=D("20"),
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"side": "invalid"},
        {"distribution": "invalid"},
        {"order_count": 0},
        {"order_count": True},
        {"total_volume": D("NaN")},
        {"total_volume": D("Infinity")},
        {"total_volume": D("-1")},
        {"start_price": D("0")},
        {"end_price": D("101")},
        {"size_decimals": -1},
        {"price_decimals": -1},
        {"min_base_amount": D("-1")},
        {"min_quote_amount": D("-1")},
    ],
)
def test_invalid_plan_rejected(overrides):
    with pytest.raises(ValueError):
        plan(**overrides)


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_large_ladder(distribution):
    children, total, omitted = plan(
        distribution=distribution,
        order_count=250,
        total_volume=D("100"),
        min_base_amount=D("0.001"),
    )

    assert len(children) == 250
    assert total == D("100")
    assert omitted == 0

    assert ladder_shape_valid(
        [
            int(c["size"] / D("0.001"))
            for c in children
        ],
        distribution,
    )



def test_ladder_continuation_requires_nonce_rollback():
    from plugins.trade.agents import x_lighter_agent as agent

    for outcome in (
        agent._LADDER_BATCH_OUTCOME_INSUFFICIENT_MARGIN,
        agent._LADDER_BATCH_OUTCOME_INVALID_ORDER,
        agent._LADDER_BATCH_OUTCOME_PRICE_TOO_FAR,
        agent._LADDER_BATCH_OUTCOME_EXCHANGE_REJECTED,
    ):
        result = {
            "outcome": outcome,
            "nonce_rollback_complete": True,
            "accepted_count": 0,
            "rejected_count": 10,
            "unknown_count": 0,
        }

        assert agent._lighter_can_continue_rejected_batch(
            result, 10
        )

        for changes in (
            {"nonce_rollback_complete": False},
            {"unknown_count": 1},
            {"accepted_count": 1},
            {"rejected_count": 9},
            {
                "outcome":
                    agent._LADDER_BATCH_OUTCOME_RATE_LIMITED
            },
            {
                "outcome":
                    agent._LADDER_BATCH_OUTCOME_AMBIGUOUS
            },
        ):
            assert not agent._lighter_can_continue_rejected_batch(
                dict(result, **changes), 10
            )
