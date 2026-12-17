"""Offline regression tests for centralized Hibachi ladder math."""

from decimal import Decimal as D

import pytest

from plugins.trade.agents.x_hibachi_agent import (
    _hibachi_ladder_constraint_snapshot,
    _HIBACHI_LADDER_MIN_VALID_CHILDREN,
)


from plugins.trade.ladder_math import (
    prepare_futures_ladder_plan,
)


MARKET = {
    "tick_size": "0.1",
    "step_size": "0.001",
    "min_order_size": "0.001",
    "min_notional": "0",
}


def build(
    side="buy",
    distribution="uniform",
    count=10,
    total="10",
    start=None,
    end=None,
    descriptor=None,
):
    if start is None:
        start = "60000" if side == "buy" else "50000"
    if end is None:
        end = "50000" if side == "buy" else "60000"

    market = {
        "id": 1,
        "symbol": "BTC/USDT-P",
        "underlying_decimals": 8,
        "settlement_decimals": 6,
        **(MARKET if descriptor is None else descriptor),
    }

    snapshot = _hibachi_ladder_constraint_snapshot(
        market, {"account_id": "123"}
    )

    request = {
        "exchange": "hibachi",
        "account": "test",
        "symbol": "BTC",
        "side": side,
        "distribution": distribution,
        "order_count": count,
        "total_volume": total,
        "start_price": start,
        "end_price": end,
    }

    plan = prepare_futures_ladder_plan(
        request, snapshot
    )

    children = [
        {
            "price": D(child["price"]),
            "quantity": D(child["size"]),
        }
        for child in plan["children"]
    ]

    return children, sum(
        (child["quantity"] for child in children),
        D("0"),
    )


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
@pytest.mark.parametrize("count", [2, 10, 11, 25, 50, 100, 200])
def test_distribution(side, distribution, count):
    children, submitted = build(
        side=side,
        distribution=distribution,
        count=count,
        total="100",
    )

    prices = [c["price"] for c in children]
    sizes = [c["quantity"] for c in children]

    assert len(children) == count
    assert len(set(prices)) == count
    assert sum(sizes) == submitted
    assert submitted <= D("100")
    assert D("100") - submitted <= D("0.001")

    assert all(p > 0 for p in prices)
    assert all(q > 0 for q in sizes)
    assert all(p % D("0.1") == 0 for p in prices)
    assert all(q % D("0.001") == 0 for q in sizes)

    if side == "buy":
        assert prices == sorted(prices, reverse=True)
        assert prices[0] == D("60000")
        assert prices[-1] == D("50000")
    else:
        assert prices == sorted(prices)
        assert prices[0] == D("50000")
        assert prices[-1] == D("60000")

    if distribution == "uniform":
        assert max(sizes) - min(sizes) <= D("0.001")

    elif distribution == "half_gaussian":
        assert sizes == sorted(sizes)
        assert sizes[-1] >= sizes[0]

    else:
        for left, right in zip(sizes, reversed(sizes)):
            assert abs(left - right) <= D("0.001")

        assert max(sizes) >= sizes[0]
        assert max(sizes) >= sizes[-1]


@pytest.mark.parametrize("tick", ["0.05", "0.25", "2.5"])
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_price_precision(tick, side):
    market = {**MARKET, "tick_size": tick}

    children, _ = build(
        side=side,
        descriptor=market,
        start="60001.137" if side == "buy" else "50001.137",
        end="50001.137" if side == "buy" else "60001.137",
    )

    assert all(c["price"] % D(tick) == 0 for c in children)


def test_rounding_down():
    children, _ = build(
        count=2,
        start="60000.19",
        end="50000.19",
    )

    assert children[0]["price"] == D("60000.1")
    assert children[-1]["price"] == D("50000.1")


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_volume_floor(distribution):
    children, submitted = build(
        distribution=distribution,
        total="10.0009",
    )

    assert submitted == sum(c["quantity"] for c in children)
    assert submitted <= D("10.0009")
    assert submitted == D("10.000")


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_minimum_quantity(distribution):
    market = {**MARKET, "min_order_size": "0.2"}

    children, _ = build(
        distribution=distribution,
        total="10",
        descriptor=market,
    )

    assert all(c["quantity"] >= D("0.2") for c in children)


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_minimum_notional(distribution):
    market = {**MARKET, "min_notional": "1000"}

    children, _ = build(
        distribution=distribution,
        total="1",
        descriptor=market,
    )

    assert all(
        c["price"] * c["quantity"] >= D("1000")
        for c in children
    )


def test_infeasible_minimum_quantity():
    market = {**MARKET, "min_order_size": "2"}

    with pytest.raises(ValueError):
        build(total="10", count=10, descriptor=market)


def test_infeasible_minimum_notional():
    market = {**MARKET, "min_notional": "100000"}

    with pytest.raises(ValueError):
        build(total="1", descriptor=market)


def test_insufficient_volume():
    with pytest.raises(ValueError):
        build(total="0.001", count=10)


def test_duplicate_prices_rejected():
    with pytest.raises(ValueError):
        build(
            count=100,
            start="100",
            end="99.9",
        )


@pytest.mark.parametrize("count", [0, 1, -1, 2.5, True])
def test_invalid_count(count):
    with pytest.raises(ValueError):
        build(count=count)


@pytest.mark.parametrize("total", ["0", "-1", "NaN", "Infinity"])
def test_invalid_volume(total):
    with pytest.raises(ValueError):
        build(total=total)


@pytest.mark.parametrize("price", ["0", "-1", "NaN", "Infinity"])
@pytest.mark.parametrize("field", ["start", "end"])
def test_invalid_price(price, field):
    with pytest.raises(ValueError):
        build(**{field: price})


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_invalid_direction(side):
    start, end = (
        ("50000", "60000")
        if side == "buy"
        else ("60000", "50000")
    )

    with pytest.raises(ValueError):
        build(side=side, start=start, end=end)


def test_invalid_side():
    with pytest.raises(ValueError):
        build(side="invalid")


@pytest.mark.parametrize("distribution", ["random", "normal", "invalid"])
def test_invalid_distribution(distribution):
    with pytest.raises(ValueError):
        build(distribution=distribution)


@pytest.mark.parametrize("field", ["tick_size", "step_size"])
def test_missing_increment(field):
    market = dict(MARKET)
    del market[field]

    with pytest.raises(ValueError):
        build(descriptor=market)


@pytest.mark.parametrize("field", ["tick_size", "step_size"])
@pytest.mark.parametrize("value", ["0", "-1", "NaN", "Infinity"])
def test_invalid_increment(field, value):
    market = {**MARKET, field: value}

    with pytest.raises(ValueError):
        build(descriptor=market)


@pytest.mark.parametrize("field", ["min_order_size", "min_notional"])
@pytest.mark.parametrize("value", ["-1", "NaN", "Infinity", "invalid"])
def test_invalid_minimum(field, value):
    market = {**MARKET, field: value}

    with pytest.raises(ValueError):
        build(descriptor=market)


def test_missing_optional_minimums():
    market = {
        "tick_size": "0.1",
        "step_size": "0.001",
    }

    children, _ = build(descriptor=market)

    assert len(children) == 10
    assert all(c["quantity"] >= D("0.001") for c in children)


def test_distribution_alias():
    assert build(distribution="Half Gaussian") == build(
        distribution="half_gaussian"
    )


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_central_child_constraints(distribution):
    children, _ = build(distribution=distribution)

    assert len(children) == 10

    assert len({
        child["price"] for child in children
    }) == len(children)

    for child in children:
        assert child["price"] > 0
        assert child["quantity"] >= D("0.001")
        assert child["price"] % D("0.1") == 0
        assert child["quantity"] % D("0.001") == 0


def test_minimum_children_preserved():
    assert _HIBACHI_LADDER_MIN_VALID_CHILDREN == 2
