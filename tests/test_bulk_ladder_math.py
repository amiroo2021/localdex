"""Offline regression tests for Bulk ladder mathematics."""

from decimal import Decimal as D

import pytest

from plugins.trade.ladder_math import compute_futures_ladder


def _ladder_children(req, market):
    """Test-only bridge to the centralized ladder engine."""

    def positive(value, error):
        try:
            number = D(str(value))
        except Exception as exc:
            raise ValueError(error) from exc

        if not number.is_finite() or number <= 0:
            raise ValueError(error)

        return number

    tick = positive(
        market.get("tickSize"),
        "INVALID_PRICE_INCREMENT",
    )

    step = positive(
        market.get("sizeIncrement", market.get("lotSize")),
        "INVALID_SIZE_INCREMENT",
    )

    plan = compute_futures_ladder(
        side=req["side"],
        distribution=req["distribution"],
        start_price=req["start_price"],
        end_price=req["end_price"],
        order_count=req["order_count"],
        total_volume=req["total_volume"],
        instrument={
            "price_increment": tick,
            "size_increment": step,
            "minimum_size": step,
            "minimum_notional": D(
                str(market.get("minNotional", "0"))
            ),
            "maximum_size": D("0"),
            "price_rounding": "nearest",
            "single_order": "start",
            "allow_duplicate_prices": True,
        },
    )

    return [
        (child.price, child.size)
        for child in plan.children
    ]


MARKET = {
    "tickSize": "0.1",
    "lotSize": "0.001",
    "minNotional": "0",
}


def request(side="buy", distribution="uniform", count=11,
            total="10", **overrides):
    result = {
        "side": side,
        "distribution": distribution,
        "order_count": count,
        "total_volume": total,
        "start_price": "100" if side == "buy" else "90",
        "end_price": "90" if side == "buy" else "100",
    }
    result.update(overrides)
    return result


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize(
    "distribution", ["uniform", "half_gaussian", "gaussian"]
)
@pytest.mark.parametrize("count", [10, 11, 50, 100])
def test_distributions(side, distribution, count):
    children = _ladder_children(
        request(side, distribution, count), MARKET
    )

    assert len(children) == count

    prices = [p for p, q in children]
    sizes = [q for p, q in children]

    assert all(p > 0 for p in prices)
    assert all(q > 0 for q in sizes)
    assert all(p % D("0.1") == 0 for p in prices)
    assert all(q % D("0.001") == 0 for q in sizes)

    assert D("9.99") <= sum(sizes) <= D("10")

    if side == "buy":
        assert prices == sorted(prices, reverse=True)
        assert prices[0] == D("100")
        assert prices[-1] == D("90")
    else:
        assert prices == sorted(prices)
        assert prices[0] == D("90")
        assert prices[-1] == D("100")

    if distribution == "uniform":
        assert max(sizes) - min(sizes) <= D("0.001")

    elif distribution == "half_gaussian":
        assert sizes == sorted(sizes)
        assert sizes[-1] > sizes[0]

    elif distribution == "gaussian":
        middle = (count + 1) // 2
        assert sizes[:middle] == sorted(sizes[:middle])
        assert sizes[count // 2:] == sorted(
            sizes[count // 2:], reverse=True
        )
        assert max(sizes) > sizes[0]

        for i in range(count):
            assert abs(
                sizes[i] - sizes[-1-i]
            ) <= D("0.001")


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize(
    "distribution", ["uniform", "half_gaussian", "gaussian"]
)
def test_single_order(side, distribution):
    req = request(side, distribution, count=1)
    children = _ladder_children(req, MARKET)

    assert children == [
        (D(req["start_price"]), D("10"))
    ]


def test_volume_precision():
    children = _ladder_children(
        request(total="10.0009"), MARKET
    )
    total = sum(q for p, q in children)
    assert D("9.99") <= total <= D("10.0009")
    assert total % D("0.001") == 0


@pytest.mark.parametrize(
    "distribution", ["uniform", "half_gaussian", "gaussian"]
)
def test_minimum_notional(distribution):
    market = {**MARKET, "minNotional": "10"}

    children = _ladder_children(
        request(distribution=distribution), market
    )

    assert len(children) == 11
    assert all(p * q >= D("10") for p, q in children)
    assert sum(q for p, q in children) <= D("10")


def test_infeasible_minimum_notional():
    market = {**MARKET, "minNotional": "1000"}

    with pytest.raises(ValueError):
        _ladder_children(request(), market)


@pytest.mark.parametrize("key", ["tickSize", "lotSize"])
def test_missing_metadata(key):
    market = dict(MARKET)
    del market[key]

    with pytest.raises(ValueError):
        _ladder_children(request(), market)


@pytest.mark.parametrize("key", ["tickSize", "lotSize"])
@pytest.mark.parametrize("value", ["0", "-1", "NaN", "Infinity"])
def test_invalid_metadata(key, value):
    market = {**MARKET, key: value}

    with pytest.raises(ValueError):
        _ladder_children(request(), market)


@pytest.mark.parametrize("distribution", ["random", "invalid", "normal"])
def test_unsupported_distribution(distribution):
    with pytest.raises(ValueError):
        _ladder_children(
            request(distribution=distribution), MARKET
        )


@pytest.mark.parametrize("count", [0, -1, "2.5"])
def test_invalid_count(count):
    with pytest.raises(ValueError):
        _ladder_children(request(count=count), MARKET)


@pytest.mark.parametrize("total", ["0", "-1", "NaN", "Infinity"])
def test_invalid_volume(total):
    with pytest.raises(ValueError):
        _ladder_children(request(total=total), MARKET)


def test_insufficient_volume():
    with pytest.raises(ValueError):
        _ladder_children(
            request(count=100, total="0.001"), MARKET
        )


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_invalid_direction(side):
    req = request(side)
    req["start_price"], req["end_price"] = (
        req["end_price"], req["start_price"]
    )

    with pytest.raises(ValueError):
        _ladder_children(req, MARKET)


def test_invalid_side():
    with pytest.raises(ValueError):
        _ladder_children(request(side="invalid"), MARKET)


def test_duplicate_prices_preserved():
    children = _ladder_children(
        request(
            count=11,
            start_price="100",
            end_price="99.9",
        ),
        MARKET,
    )

    assert len(children) == 11
    assert len(set(p for p, q in children)) < 11


def test_execution_constants_unchanged():
    from plugins.trade.agents import x_bulk_agent as bulk

    assert bulk.LADDER_BATCH_SIZE == 50
    assert bulk.LADDER_BATCH_PAUSE_SECONDS == 5.0
    assert bulk.LADDER_BATCH_MAX_RETRIES == 3
    assert bulk.LADDER_BATCH_RETRY_BASE_SECONDS == 5.0


@pytest.mark.parametrize("increment_key", [
    "lotSize", "sizeIncrement",
])
@pytest.mark.parametrize("distribution", [
    "uniform", "half_gaussian", "gaussian",
])
def test_bulk_zec_120_child_metadata(
    increment_key, distribution
):
    # Synthetic market constraints for offline testing.
    market = {
        "symbol": "ZEC",
        "tickSize": "0.01",
        increment_key: "0.001",
        "minNotional": "0",
    }

    children = _ladder_children({
        "symbol": "ZEC-USD",
        "side": "sell",
        "distribution": distribution,
        "order_count": 120,
        "total_volume": "120",
        "start_price": "690",
        "end_price": "1250",
    }, market)

    assert len(children) == 120
    assert sum(q for p, q in children) == D("120")
    assert children[0][0] == D("690")
    assert children[-1][0] == D("1250")

    assert all(
        q > 0 and q % D("0.001") == 0
        for p, q in children
    )

    assert all(
        p % D("0.01") == 0
        for p, q in children
    )

    if distribution == "half_gaussian":
        assert children[0][1] < children[-1][1]


@pytest.mark.parametrize("value", [
    None, "", "0", "-1", "NaN", "Infinity",
])
def test_bulk_invalid_native_size_increment(value):
    market = {
        "tickSize": "0.1",
        "sizeIncrement": value,
        "minNotional": "0",
    }

    with pytest.raises(
        ValueError, match="INVALID_SIZE_INCREMENT"
    ):
        _ladder_children(request(), market)


def test_bulk_native_size_increment_priority():
    market = {
        **MARKET,
        "sizeIncrement": "0.01",
    }

    children = _ladder_children(request(), market)

    assert all(
        q % D("0.01") == 0
        for p, q in children
    )
