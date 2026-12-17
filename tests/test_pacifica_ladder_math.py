from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_pacifica_agent as P
from plugins.trade.ladder_math import (
    ladder_shape_valid,
    ladder_distribution_weights,
)



def _central_pacifica_children(
    *,
    symbol,
    side,
    distribution,
    order_count,
    total_volume,
    start_price,
    end_price,
    size_increment,
    price_increment,
    min_qty=None,
    min_notional=None,
):
    from decimal import Decimal
    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
    )

    snapshot = P._pacifica_ladder_constraint_snapshot(
        symbol,
        size_increment,
        price_increment,
        min_qty,
        min_notional,
    )

    request = {
        "exchange": "pacifica",
        "account": "offline-test",
        "symbol": symbol,
        "side": side,
        "distribution": distribution,
        "order_count": order_count,
        "total_volume": total_volume,
        "start_price": start_price,
        "end_price": end_price,
    }

    result = prepare_futures_ladder_plan(
        request, snapshot
    )

    children = [
        {
            "symbol": symbol,
            "side": side,
            "size": P._format_market_value(
                Decimal(child["size"]),
                size_increment,
            ),
            "price": P._format_market_value(
                Decimal(child["price"]),
                price_increment,
            ),
            "client_order_id": None,
        }
        for child in result["children"]
    ]

    kept_volume = sum(
        (Decimal(child["size"]) for child in children),
        Decimal("0"),
    )

    return children, kept_volume, 0, len(children)


def plan(**overrides):
    args = dict(
        symbol="SOL",
        side="buy",
        distribution="uniform",
        order_count=10,
        total_volume=D("10"),
        start_price=D("100"),
        end_price=D("90"),
        size_increment=D("0.001"),
        price_increment=D("0.01"),
    )
    args.update(overrides)
    return _central_pacifica_children(**args)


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

    children, total, omitted, count = plan(
        distribution=distribution,
        side=side,
        start_price=start,
        end_price=end,
    )

    assert count == len(children) == 10
    assert total == D("10")
    assert omitted == 0

    prices = [D(c["price"]) for c in children]
    sizes = [D(c["size"]) for c in children]

    assert prices == sorted(
        prices, reverse=(side == "buy")
    )

    assert all(
        D("90") <= price <= D("100")
        for price in prices
    )

    assert all(
        price * size >= D("10")
        for price, size in zip(prices, sizes)
    )

    assert ladder_shape_valid(
        [int(size / D("0.001")) for size in sizes],
        distribution,
    )

    assert all(
        c["symbol"] == "SOL"
        and c["side"] == side
        and c["client_order_id"] is None
        for c in children
    )


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_shared_weights(distribution):
    assert P._ladder_distribution_weights(
        11, distribution
    ) == ladder_distribution_weights(
        11, distribution
    )


def test_volume_never_rounded_up():
    children, total, omitted, count = plan(
        total_volume=D("10.0009")
    )

    assert total == D("10.000")
    assert count == 10
    assert omitted == 0


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_minimum_notional_redistribution(distribution):
    children, total, omitted, count = plan(
        distribution=distribution,
        total_volume=D("2"),
    )

    assert count == 10
    assert total == D("2")
    assert omitted == 0

    assert all(
        D(c["price"]) * D(c["size"]) >= D("10")
        for c in children
    )


def test_insufficient_notional_rejected():
    with pytest.raises(ValueError):
        plan(total_volume=D("0.5"))


def test_market_minimum_quantity():
    children, total, omitted, count = plan(
        min_qty=D("0.5")
    )

    assert count == 10
    assert total == D("10")
    assert omitted == 0

    assert all(
        D(c["size"]) >= D("0.5")
        for c in children
    )


def test_higher_market_notional():
    children, total, omitted, count = plan(
        min_notional=D("50")
    )

    assert count == 10
    assert total == D("10")
    assert omitted == 0

    assert all(
        D(c["price"]) * D(c["size"]) >= D("50")
        for c in children
    )


def test_market_cannot_lower_default_notional():
    children, _, _, _ = plan(
        min_notional=D("1"),
        total_volume=D("2"),
    )

    assert all(
        D(c["price"]) * D(c["size"]) >= D("10")
        for c in children
    )


def test_duplicate_prices_preserved():
    children, total, omitted, count = plan(
        start_price=D("100.01"),
        end_price=D("100.00"),
    )

    assert count == len(children) == 10
    assert len({c["price"] for c in children}) == 2
    assert total == D("10")
    assert omitted == 0


def test_price_range_preserved():
    children, _, _, count = plan(
        start_price=D("100.009"),
        end_price=D("99.991"),
    )

    assert count == 10

    assert all(
        D(c["price"]) == D("100")
        for c in children
    )


def test_impossible_tick_range():
    with pytest.raises(ValueError):
        plan(
            start_price=D("100.009"),
            end_price=D("100.001"),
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
        {"start_price": D("NaN")},
        {"end_price": D("Infinity")},
        {"end_price": D("101")},
        {"size_increment": D("0")},
        {"price_increment": D("-1")},
        {"min_qty": D("-1")},
        {"min_notional": D("-1")},
        {"min_notional": D("NaN")},
    ],
)
def test_invalid_plan_rejected(overrides):
    with pytest.raises(ValueError):
        plan(**overrides)


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_250_child_ladder(distribution):
    children, total, omitted, count = plan(
        distribution=distribution,
        order_count=250,
        total_volume=D("100"),
    )

    assert count == len(children) == 250
    assert total == D("100")
    assert omitted == 0

    assert ladder_shape_valid(
        [
            int(D(c["size"]) / D("0.001"))
            for c in children
        ],
        distribution,
    )

    assert all(
        D(c["price"]) * D(c["size"]) >= D("10")
        for c in children
    )


@pytest.mark.parametrize(
    "submission_mode",
    ["batch", "sequential"],
)
@pytest.mark.parametrize(
    "volume",
    ["0.5", "NaN", "Infinity"],
)
def test_invalid_ladder_never_submitted(
    monkeypatch, submission_mode, volume
):
    monkeypatch.setattr(
        P, "_lookup_credentials",
        lambda account: {
            "account": account,
            "address": "offline-test",
        },
    )

    monkeypatch.setattr(
        P, "_get_market_info",
        lambda symbol: {
            "tick_size": "0.01",
            "lot_size": "0.001",
        },
    )

    batch = Mock(
        side_effect=AssertionError("Unexpected batch write")
    )

    single = Mock(
        side_effect=AssertionError("Unexpected single write")
    )

    monkeypatch.setattr(P, "_ladder_submit_batch", batch)
    monkeypatch.setattr(P, "_ladder_submit_child", single)

    failure = Mock(return_value="structured-failure")
    monkeypatch.setattr(P, "make_failure", failure)

    result = P._execute_ladder(
        "offline",
        {
            "symbol": "SOL",
            "side": "buy",
            "distribution": "gaussian",
            "order_count": 10,
            "total_volume": volume,
            "start_price": "100",
            "end_price": "90",
            "submission_mode": submission_mode,
        },
    )

    assert result == "structured-failure"

    expected = (
        "LADDER_PREFLIGHT_FAILED"
        if volume == "0.5"
        else "INVALID_VOLUME"
    )

    assert failure.call_args.kwargs["code"] == expected

    batch.assert_not_called()
    single.assert_not_called()
