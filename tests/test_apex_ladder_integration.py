from decimal import Decimal as D
from confirmed_ladder_helper import central_test_children

import pytest

from plugins.trade.agents import x_apex_agent as apex
from plugins.trade.ladder_math import (
    build_ladder_prices,
    allocate_constrained_ladder_sizes,
    ladder_shape_valid,
)


def build(**overrides):
    params = {
        "symbol": "SOL-USDT",
        "side": "buy",
        "distribution": "half_gaussian",
        "order_count": 100,
        "total_volume": D("1000"),
        "start_price": D("60"),
        "end_price": D("30"),
        "size_increment": D("0.001"),
        "price_increment": D("0.01"),
        "min_order_size": D("0.001"),
        "max_order_size": D("0"),
        "min_notional": D("10"),
    }

    params.update(overrides)

    prices, sizes, volume = central_test_children(
        "apex",
        params["symbol"],
        params["side"],
        params["distribution"],
        params["order_count"],
        params["total_volume"],
        params["start_price"],
        params["end_price"],
        {
            "price_increment": str(params["price_increment"]),
            "size_increment": str(params["size_increment"]),
            "minimum_size": str(params["min_order_size"]),
            "maximum_size": str(params["max_order_size"]),
            "minimum_notional": str(params["min_notional"]),
            "price_rounding": "nearest",
            "allow_duplicate_prices": True,
        },
    )
    children = [
        {"price": price, "size": size}
        for price, size in zip(prices, sizes)
    ]
    return children, volume, 0, len(children)


@pytest.mark.parametrize("distribution", [
    "uniform",
    "half_gaussian",
    "gaussian",
])
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("count", [100, 500])
def test_apex_ladder(distribution, side, count):
    start, end = (
        (D("60"), D("30"))
        if side == "buy"
        else (D("30"), D("60"))
    )

    children, volume, omitted, kept = build(
        distribution=distribution,
        side=side,
        order_count=count,
        total_volume=D("1000"),
        start_price=start,
        end_price=end,
    )

    assert len(children) == count
    assert kept == count
    assert omitted == 0

    prices = [D(c["price"]) for c in children]
    sizes = [D(c["size"]) for c in children]

    assert prices == sorted(
        prices, reverse=(side == "buy")
    )

    assert D("999") <= volume <= D("1000")
    assert sum(sizes) == volume

    assert all(
        D("30") <= price <= D("60")
        for price in prices
    )

    assert all(
        price % D("0.01") == 0
        for price in prices
    )

    assert all(
        size >= D("0.001")
        and size % D("0.001") == 0
        for size in sizes
    )

    assert all(
        price * size >= D("10")
        for price, size in zip(prices, sizes)
    )

    units = [
        int(size / D("0.001"))
        for size in sizes
    ]

    assert ladder_shape_valid(units, distribution)



    # ApeX must preserve shared planner output exactly.

    expected_prices = build_ladder_prices(
        start_price=start,
        end_price=end,
        order_count=count,
        price_increment=D("0.01"),
    )

    expected_sizes = allocate_constrained_ladder_sizes(
        prices=expected_prices,
        total_volume=D("1000"),
        size_increment=D("0.001"),
        distribution=distribution,
        min_qty=D("0.001"),
        min_notional=D("10"),
    )

    assert prices == expected_prices
    assert sizes == expected_sizes


@pytest.mark.parametrize("distribution", [
    "uniform",
    "half_gaussian",
    "gaussian",
])
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_duplicate_prices(distribution, side):
    start, end = (
        (D("51"), D("50"))
        if side == "buy"
        else (D("50"), D("51"))
    )

    children, volume, omitted, kept = build(
        distribution=distribution,
        side=side,
        order_count=500,
        start_price=start,
        end_price=end,
    )

    assert len(children) == 500
    assert kept == 500
    assert omitted == 0

    assert len({
        D(c["price"]) for c in children
    }) == 101


    assert volume <= D("1000")


@pytest.mark.parametrize("distribution", [
    "uniform",
    "half_gaussian",
    "gaussian",
])
def test_minimum_and_maximum_constraints(distribution):
    children, volume, omitted, kept = build(
        distribution=distribution,
        order_count=100,
        total_volume=D("100"),
        min_order_size=D("0.5"),
        max_order_size=D("2"),
        min_notional=D("20"),
    )

    sizes = [D(c["size"]) for c in children]

    assert kept == 100
    assert omitted == 0
    assert D("99.9") <= volume <= D("100")

    assert all(
        D("0.5") <= size <= D("2")
        for size in sizes
    )

    assert all(
        D(c["price"]) * D(c["size"]) >= D("20")
        for c in children
    )

    assert ladder_shape_valid(
        [int(size / D("0.001")) for size in sizes],
        distribution,
    )


@pytest.mark.parametrize("distribution", [
    "uniform",
    "half_gaussian",
    "gaussian",
])
def test_infeasible_minimum_rejected(distribution):
    with pytest.raises((ValueError, ArithmeticError)):
        build(
            distribution=distribution,
            total_volume=D("1"),
            order_count=100,
            min_notional=D("10"),
        )


@pytest.mark.parametrize("distribution", [
    "uniform",
    "half_gaussian",
    "gaussian",
])
def test_infeasible_maximum_rejected(distribution):
    with pytest.raises((ValueError, ArithmeticError)):
        build(
            distribution=distribution,
            total_volume=D("1000"),
            order_count=100,
            max_order_size=D("1"),
        )


@pytest.mark.parametrize("distribution", [
    "uniform",
    "half_gaussian",
    "gaussian",
])
def test_never_exceed_requested_volume(distribution):
    requested = D("100.0009")

    children, volume, omitted, kept = build(
        distribution=distribution,
        total_volume=requested,
        order_count=100,
    )

    assert kept == 100
    assert omitted == 0
    assert volume <= requested
    assert requested - volume <= D("0.1")
    assert sum(D(c["size"]) for c in children) == volume


# Public ApeX instrument metadata captured in Task 242.
# Price ranges and total quantities are synthetic test inputs.

APEX_MARKETS = [
    # symbol, tick, step, min_qty, max_qty, low, high, volume
    ("BTC-USDT", "0.1", "0.001", "0.001", "50",
     "40000", "60000", "10"),

    ("ETH-USDT", "0.01", "0.01", "0.01", "1000",
     "1500", "2500", "100"),

    ("SOL-USDT", "0.01", "0.1", "0.1", "5000",
     "30", "60", "1000"),

    ("HYPE-USDT", "0.001", "0.1", "0.1", "20000",
     "50", "80", "1000"),

    ("ZEC-USDT", "0.01", "0.01", "0.01", "200",
     "500", "900", "100"),

    ("XAU-USDT", "0.01", "0.001", "0.001", "30",
     "3000", "4000", "10"),
]


@pytest.mark.parametrize(
    "symbol,tick,step,min_qty,max_qty,low,high,total",
    APEX_MARKETS,
)
@pytest.mark.parametrize("distribution", [
    "uniform",
    "half_gaussian",
    "gaussian",
])
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_actual_apex_market_constraints(
    symbol, tick, step, min_qty, max_qty,
    low, high, total, distribution, side,
):
    tick = D(tick)
    step = D(step)
    min_qty = D(min_qty)
    max_qty = D(max_qty)
    total = D(total)

    start, end = (
        (D(high), D(low))
        if side == "buy"
        else (D(low), D(high))
    )

    children, volume, omitted, kept = build(
        symbol=symbol,
        side=side,
        distribution=distribution,
        order_count=100,
        total_volume=total,
        start_price=start,
        end_price=end,
        price_increment=tick,
        size_increment=step,
        min_order_size=min_qty,
        max_order_size=max_qty,
        min_notional=D("10"),
    )

    assert len(children) == 100
    assert kept == 100
    assert omitted == 0

    prices = [D(c["price"]) for c in children]
    sizes = [D(c["size"]) for c in children]

    assert prices == sorted(
        prices, reverse=(side == "buy")
    )

    assert all(
        min(start, end) <= p <= max(start, end)
        for p in prices
    )

    assert all(p % tick == 0 for p in prices)
    assert all(s % step == 0 for s in sizes)

    assert all(
        min_qty <= s <= max_qty
        for s in sizes
    )

    assert all(
        p * s >= D("10")
        for p, s in zip(prices, sizes)
    )

    assert sum(sizes) == volume
    assert total * D("0.999") <= volume <= total

    assert ladder_shape_valid(
        [int(s / step) for s in sizes],
        distribution,
    )



    expected_prices = build_ladder_prices(
        start_price=start,
        end_price=end,
        order_count=100,
        price_increment=tick,
    )

    expected_sizes = allocate_constrained_ladder_sizes(
        prices=expected_prices,
        total_volume=total,
        size_increment=step,
        distribution=distribution,
        min_qty=min_qty,
        max_qty=max_qty,
        min_notional=D("10"),
    )

    assert prices == expected_prices
    assert sizes == expected_sizes
