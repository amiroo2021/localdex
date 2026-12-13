from decimal import Decimal as D

import pytest

from plugins.trade.agents import x_hyperliquid_spot_agent as spot
from plugins.trade.agents import x_hyperliquid_spot_agent as ladder
from plugins.trade.agents import x_hyperliquid_agent as hl


DISTRIBUTIONS = [
    "uniform",
    "half_gaussian",
    "gaussian",
]


def instrument(precision=3):
    metadata = {
        "tokens": [
            {
                "index": 0,
                "name": "USDC",
                "szDecimals": 2,
            },
            {
                "index": 1,
                "name": "USOL",
                "szDecimals": precision,
            },
        ],
        "universe": [
            {
                "index": 107,
                "name": "@107",
                "tokens": [1, 0],
            }
        ],
    }

    return spot._parse_spot_meta(metadata)[0]


def make_plan(
    distribution,
    side,
    allocation,
    count=100,
    start="60",
    end="30",
    precision=3,
):
    market = instrument(precision)

    if side == "SELL":
        start, end = end, start

    response = ladder.plan_ladder({
        "account": "TEST",
        "instrument": market,
        "side": side,
        "distribution": distribution,
        "order_count": count,
        "start_price": start,
        "end_price": end,
        "total_volume": (
            "1000" if allocation == "coin" else None
        ),
        "total_quote_budget": (
            "50000" if allocation == "quote" else None
        ),
    })

    assert response.success, response.error

    return response.data["plan"], market


def verify_plan(
    plan, market, distribution, side, allocation, count
):
    children = plan["children"]

    assert len(children) == count

    prices = [D(str(c["price"])) for c in children]
    sizes = [D(str(c["size"])) for c in children]

    assert all(q > 0 for q in sizes)

    assert prices == sorted(
        prices, reverse=(side == "BUY")
    )

    precision = max(
        0,
        -market["size_step"].normalize().as_tuple().exponent,
    )

    for price, size in zip(prices, sizes):
        assert hl._hyperliquid_price_is_valid(
            price, precision, is_spot=True
        )

        assert price % market["price_tick"] == 0
        assert size % market["size_step"] == 0
        assert price * size >= D("10")

        assert spot._normalize_spot_price(
            price, market["size_step"]
        ) == price

    units = [
        int(q / market["size_step"])
        for q in sizes
    ]

    from plugins.trade.ladder_math import ladder_shape_valid

    assert ladder_shape_valid(units, distribution)

    total = sum(sizes)
    notional = sum(
        p * q for p, q in zip(prices, sizes)
    )

    if allocation == "coin":
        assert D("999") <= total <= D("1000")
    else:
        assert notional <= D("50000")
        assert D("50000") - notional <= (
            D("50") + max(prices) * market["size_step"]
        )

    return prices, sizes


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
@pytest.mark.parametrize("side,allocation", [
    ("BUY", "coin"),
    ("BUY", "quote"),
    ("SELL", "coin"),
])
def test_spot_planner(distribution, side, allocation):
    plan, market = make_plan(
        distribution, side, allocation
    )

    verify_plan(
        plan, market, distribution,
        side, allocation, 100
    )


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
@pytest.mark.parametrize("side,allocation", [
    ("BUY", "coin"),
    ("BUY", "quote"),
    ("SELL", "coin"),
])
def test_duplicate_prices(distribution, side, allocation):
    plan, market = make_plan(
        distribution,
        side,
        allocation,
        count=500,
        start="50",
        end="49.90",
        precision=3,
    )

    prices, sizes = verify_plan(
        plan, market, distribution,
        side, allocation, 500
    )

    assert len(set(prices)) == 101


@pytest.mark.parametrize("precision", [0, 2, 3, 4, 5, 6])
def test_precision_metadata(precision):
    market = instrument(precision)

    assert market["max_significant_figures"] == 5
    assert market["max_decimal_places"] == 8 - precision
    assert market["allow_integer_prices"] is True
    assert market["allow_duplicate_prices"] is True
    assert market["price_rounding"] == "nearest"
