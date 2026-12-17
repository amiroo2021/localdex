"""Offline regression tests for EdgeX ladder mathematics."""

from decimal import Decimal as D

import pytest

from plugins.trade.agents import x_edgex_agent as edge


def request(side="buy", distribution="uniform",
            count=11, total="10", **overrides):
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



def _central_edgex_children(
    request, tick, increment, min_size
):
    from decimal import Decimal
    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
    )

    snapshot = edge._edgex_ladder_constraint_snapshot(
        "1",
        "BTC",
        Decimal(str(tick)),
        Decimal(str(increment)),
        Decimal(str(min_size)),
        {"account": "offline-test"},
    )

    routed = dict(
        request,
        exchange="edgex",
        account="offline-test",
        symbol="BTC",
    )

    routed["distribution"] = str(
        routed.get("distribution") or "uniform"
    ).strip().lower().replace(" ", "_")

    plan = prepare_futures_ladder_plan(
        routed, snapshot
    )

    return [
        (
            Decimal(child["price"]),
            Decimal(child["size"]),
        )
        for child in plan["children"]
    ]


def children(req, tick="0.1", step="0.001",
             minimum="0.001"):
    return _central_edgex_children(
        req, D(tick), D(step), D(minimum)
    )


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"]
)
@pytest.mark.parametrize("count", [10, 11, 25, 50, 100, 200])
def test_distributions(side, distribution, count):
    rows = children(request(side, distribution, count))

    assert len(rows) == count

    prices = [p for p, q in rows]
    sizes = [q for p, q in rows]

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
    "distribution",
    ["uniform", "half_gaussian", "gaussian"]
)
def test_single_order(side, distribution):
    req = request(side, distribution, count=1)

    assert children(req) == [
        (D(req["start_price"]), D("10"))
    ]


@pytest.mark.parametrize("tick", ["0.05", "0.25", "2.5"])
def test_non_decimal_tick_alignment(tick):
    rows = children(
        request(
            start_price="100.13",
            end_price="90.07"
        ),
        tick=tick
    )

    assert len(rows) == 11
    assert all(p % D(tick) == 0 for p, q in rows)


def test_volume_never_rounded_up():
    rows = children(request(total="10.0009"))

    total = sum(q for p, q in rows)

    assert D("9.99") <= total <= D("10.0009")
    assert total % D("0.001") == 0


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"]
)
def test_minimum_quantity(distribution):
    rows = children(
        request(distribution=distribution),
        step="0.01",
        minimum="0.123"
    )

    assert len(rows) == 11
    assert all(q >= D("0.13") for p, q in rows)
    assert all(q % D("0.01") == 0 for p, q in rows)
    assert sum(q for p, q in rows) <= D("10")


def test_infeasible_minimum_quantity():
    with pytest.raises(ValueError):
        children(
            request(count=100, total="1"),
            minimum="0.1"
        )


def test_insufficient_volume():
    with pytest.raises(ValueError):
        children(request(count=100, total="0.001"))


@pytest.mark.parametrize("count", [0, -1, "2.5", 201, 300])
def test_invalid_count(count):
    with pytest.raises(ValueError):
        children(request(count=count))


@pytest.mark.parametrize(
    "total", ["0", "-1", "NaN", "Infinity"]
)
def test_invalid_volume(total):
    with pytest.raises(ValueError):
        children(request(total=total))


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_invalid_direction(side):
    req = request(side)

    req["start_price"], req["end_price"] = (
        req["end_price"], req["start_price"]
    )

    with pytest.raises(ValueError):
        children(req)


def test_invalid_side():
    with pytest.raises(ValueError):
        children(request(side="invalid"))


@pytest.mark.parametrize(
    "distribution", ["random", "invalid", "normal"]
)
def test_invalid_distribution(distribution):
    with pytest.raises(ValueError):
        children(request(distribution=distribution))


@pytest.mark.parametrize(
    "field", ["start_price", "end_price"]
)
@pytest.mark.parametrize(
    "value", ["0", "-1", "NaN", "Infinity"]
)
def test_invalid_price(field, value):
    with pytest.raises(ValueError):
        children(request(**{field: value}))


@pytest.mark.parametrize(
    "field", ["tick", "step"]
)
@pytest.mark.parametrize(
    "value", ["0", "-1", "NaN", "Infinity"]
)
def test_invalid_increment(field, value):
    with pytest.raises(ValueError):
        children(request(), **{field: value})


@pytest.mark.parametrize(
    "minimum", ["-1", "NaN", "Infinity"]
)
def test_invalid_minimum(minimum):
    with pytest.raises(ValueError):
        children(request(), minimum=minimum)


def test_duplicate_prices_preserved():
    rows = children(
        request(
            count=11,
            start_price="100",
            end_price="99.9"
        )
    )

    assert len(rows) == 11
    assert len(set(p for p, q in rows)) < 11


def test_distribution_alias():
    assert children(
        request(distribution="Half Gaussian")
    ) == children(
        request(distribution="half_gaussian")
    )


def mock_metadata(monkeypatch, row):
    monkeypatch.setattr(
        edge,
        "_metadata_full",
        lambda: {"contractList": [row]}
    )


def test_contract_rules(monkeypatch):
    mock_metadata(monkeypatch, {
        "contractId": "123",
        "tickSize": "0.25",
        "stepSize": "0.001",
        "minOrderSize": "0.01",
    })

    assert edge._contract_rules("123") == (
        D("0.25"), D("0.001"), D("0.01")
    )


def test_missing_minimum_uses_step(monkeypatch):
    mock_metadata(monkeypatch, {
        "contractId": "123",
        "tickSize": "0.25",
        "stepSize": "0.001",
    })

    assert edge._contract_rules("123") == (
        D("0.25"), D("0.001"), D("0.001")
    )


def test_unknown_contract_rejected(monkeypatch):
    mock_metadata(monkeypatch, {
        "contractId": "456",
        "tickSize": "0.1",
        "stepSize": "0.001",
    })

    with pytest.raises(ValueError):
        edge._contract_rules("123")


@pytest.mark.parametrize("field", ["tickSize", "stepSize"])
def test_missing_contract_increment(monkeypatch, field):
    row = {
        "contractId": "123",
        "tickSize": "0.1",
        "stepSize": "0.001",
    }

    del row[field]
    mock_metadata(monkeypatch, row)

    with pytest.raises(ValueError):
        edge._contract_rules("123")


@pytest.mark.parametrize(
    "field", ["tickSize", "stepSize"]
)
@pytest.mark.parametrize(
    "value", ["0", "-1", "NaN", "Infinity", "invalid"]
)
def test_invalid_contract_increment(
    monkeypatch, field, value
):
    row = {
        "contractId": "123",
        "tickSize": "0.1",
        "stepSize": "0.001",
    }

    row[field] = value
    mock_metadata(monkeypatch, row)

    with pytest.raises(ValueError):
        edge._contract_rules("123")


def test_execution_constants_unchanged():
    assert edge._EDGEX_LADDER_BATCH_SIZE == 25
    assert edge._EDGEX_LADDER_BATCH_PAUSE_S == 1.0
    assert edge._EDGEX_LADDER_CHILD_PAUSE_S == 0.08
    assert edge._EDGEX_LADDER_RATE_LIMIT_BACKOFF_S == 3.0
    assert edge._EDGEX_LADDER_RATE_LIMIT_MAX_RETRIES == 3
    assert edge._EDGEX_MAX_ACTIVE_ORDERS_PER_ACCOUNT == 200
