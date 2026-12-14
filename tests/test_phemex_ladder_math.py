from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_phemex_agent as P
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
    notional="0",
    maximum="0",
    min_price="0",
    max_price="0",
):
    return {
        "symbol": "SOLUSDT",
        "display": "SOL/USDT",
        "type": "PerpetualV2",
        "settle": "USDT",
        "tick_size": D(tick),
        "qty_step": D(step),
        "min_qty": D(minimum),
        "min_notional": D(notional),
        "max_qty": D(maximum),
        "min_price": D(min_price),
        "max_price": D(max_price),
        "qty_precision": 8,
        "price_precision": 8,
        "_ladder_raw_constraints": {
            "tickSize": tick,
            "qtyStepSize": step,
            "minOrderQtyRq": minimum,
            "minOrderValueRv": notional,
            "maxOrderQtyRq": maximum,
            "minPriceRp": min_price,
            "maxPriceRp": max_price,
        },
    }


def plan(**overrides):
    args = {
        "start": D("100"),
        "end": D("90"),
        "count": 10,
        "total": D("100"),
        "side": "buy",
        "distribution": "uniform",
        "meta": market(),
    }

    args.update(overrides)

    return P._build_phemex_ladder_plan(**args)


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("count", [1, 2, 10, 50, 100, 300])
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
        meta=market(notional="5"),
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

    assert D("999") <= sum(sizes) <= D("1000")

    assert all(
        p * s >= D("5")
        for p, s in zip(prices, sizes)
    )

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
        count=300,
        total=D("1000"),
        distribution=distribution,
    )

    assert len(prices) == len(sizes) == 300
    assert len(set(prices)) == 2
    assert sum(sizes) == D("1000")


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_nonstandard_increments(distribution):
    prices, sizes = plan(
        start=D("100.12"),
        end=D("90.13"),
        total=D("100.009"),
        distribution=distribution,
        meta=market(
            tick="0.25",
            step="0.005",
            minimum="0.007",
            notional="10",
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

    assert all(
        p * s >= D("10")
        for p, s in zip(prices, sizes)
    )

    assert sum(sizes) == D("100.005")


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_maximum_quantity(distribution):
    _, sizes = plan(
        total=D("10"),
        meta=market(maximum="1"),
        distribution=distribution,
    )

    assert sizes == [D("1")] * 10


def test_per_child_notional():
    prices, sizes = plan(
        start=D("100"),
        end=D("50"),
        count=2,
        total=D("0.3"),
        distribution="half_gaussian",
        meta=market(
            step="0.1",
            minimum="0.1",
            notional="10",
        ),
    )

    assert prices == [D("100"), D("50")]
    assert sizes == [D("0.1"), D("0.2")]


def test_minimum_rounds_up():
    _, sizes = plan(
        count=2,
        total=D("0.02"),
        meta=market(
            step="0.005",
            minimum="0.007",
        ),
    )

    assert sizes == [D("0.01"), D("0.01")]


def test_single_order_start():
    prices, sizes = plan(count=1)

    assert prices == [D("100")]
    assert sizes == [D("100")]


def test_unaligned_range():
    prices, _ = plan(
        start=D("100.009"),
        end=D("99.991"),
    )

    assert prices == [D("100")] * 10


def test_market_price_bounds():
    prices, _ = plan(
        meta=market(
            min_price="90",
            max_price="100",
        ),
    )

    assert min(prices) == D("90")
    assert max(prices) == D("100")


def test_compatibility_allocator():
    sizes = P._ladder_sizes(
        D("10.0009"),
        10,
        D("0.001"),
        "gaussian",
        D("0.005"),
    )

    assert len(sizes) == 10
    assert sum(sizes) == D("10")
    assert min(sizes) >= D("0.005")


@pytest.mark.parametrize("overrides", [
    {"count": 0},
    {"count": 301},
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
        "total": D("1"),
        "meta": market(notional="100"),
    },
    {
        "total": D("20"),
        "meta": market(maximum="1"),
    },
    {
        "meta": market(min_price="91"),
    },
    {
        "meta": market(max_price="99"),
    },
    {
        "meta": market(
            min_price="100",
            max_price="90",
        ),
    },
    {
        "meta": market(
            minimum="2",
            maximum="1",
        ),
    },
    {
        "count": 2,
        "total": D("0.015"),
        "meta": market(
            step="0.005",
            minimum="0.007",
        ),
    },
])
def test_impossible_plan(overrides):
    with pytest.raises(ValueError):
        plan(**overrides)


@pytest.mark.parametrize("key,value", [
    ("tick_size", D("0")),
    ("tick_size", D("NaN")),
    ("tick_size", D("0.02")),
    ("qty_step", D("0")),
    ("qty_step", D("Infinity")),
    ("qty_step", D("0.002")),
    ("min_qty", D("-1")),
    ("min_qty", D("NaN")),
    ("min_notional", D("-1")),
    ("min_notional", D("NaN")),
    ("max_qty", D("-1")),
    ("max_qty", D("Infinity")),
    ("min_price", D("-1")),
    ("max_price", D("NaN")),
])
def test_invalid_normalized_metadata(key, value):
    meta = market()
    meta[key] = value

    with pytest.raises(ValueError):
        plan(meta=meta)


@pytest.mark.parametrize("key", [
    "tickSize",
    "qtyStepSize",
])
def test_missing_original_increment(key):
    meta = market()

    del meta["_ladder_raw_constraints"][key]

    with pytest.raises(ValueError):
        plan(meta=meta)


@pytest.mark.parametrize("value", [
    "0", "-1", "NaN", "Infinity", "invalid",
])
def test_invalid_original_increment(value):
    meta = market()

    meta["_ladder_raw_constraints"]["tickSize"] = value

    with pytest.raises(ValueError):
        plan(meta=meta)


def test_missing_raw_constraints():
    meta = market()

    del meta["_ladder_raw_constraints"]

    with pytest.raises(ValueError):
        plan(meta=meta)


def test_conflicting_aliases():
    meta = market()

    meta["_ladder_raw_constraints"]["tickSizeRp"] = "0.02"

    with pytest.raises(ValueError):
        plan(meta=meta)


def test_matching_aliases():
    meta = market()

    meta["_ladder_raw_constraints"]["tickSizeRp"] = "0.010"
    meta["_ladder_raw_constraints"]["lotSize"] = "0.001"

    prices, sizes = plan(meta=meta)

    assert len(prices) == len(sizes) == 10


def test_alternative_increment_fields():
    meta = market()

    raw = meta["_ladder_raw_constraints"]

    raw["tickSizeRp"] = raw.pop("tickSize")
    raw["lotSize"] = raw.pop("qtyStepSize")

    prices, sizes = plan(meta=meta)

    assert len(prices) == len(sizes) == 10


def test_optional_constraints_absent():
    meta = market()

    raw = meta["_ladder_raw_constraints"]

    for key in (
        "minOrderQtyRq",
        "minOrderValueRv",
        "maxOrderQtyRq",
        "minPriceRp",
        "maxPriceRp",
    ):
        del raw[key]

    prices, sizes = plan(meta=meta)

    assert len(prices) == len(sizes) == 10


def test_catalog_preserves_original_constraints(monkeypatch):
    row = {
        "symbol": "SOLUSDT",
        "type": "PerpetualV2",
        "settleCurrency": "USDT",
        "tickSize": "0.01",
        "qtyStepSize": "0.001",
        "minOrderQtyRq": "0.001",
        "minOrderValueRv": "5",
        "maxOrderQtyRq": "1000",
        "minPriceRp": "1",
        "maxPriceRp": "10000",
    }

    monkeypatch.setattr(
        P,
        "_PRODUCT_CACHE",
        {
            "ts": 0,
            "by_symbol": {},
            "by_base": {},
        },
    )

    monkeypatch.setattr(
        P, "_phemex_ok", lambda payload: True
    )

    monkeypatch.setattr(
        P,
        "_signed_request",
        Mock(return_value={
            "data": {"perpProductsV2": [row]},
        }),
    )

    products = P._load_products(
        {"account": "offline-test"},
        force=True,
    )

    meta = products["SOLUSDT"]

    assert meta["_ladder_raw_constraints"]["tickSize"] == "0.01"
    assert meta["_ladder_raw_constraints"]["minOrderValueRv"] == "5"

    prices, sizes = plan(meta=meta)

    assert len(prices) == len(sizes) == 10

    assert all(
        p * s >= D("5")
        for p, s in zip(prices, sizes)
    )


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


@pytest.fixture
def offline_agent(monkeypatch):
    meta = market()

    monkeypatch.setattr(
        P,
        "_lookup_credentials",
        lambda account: {
            "account": account,
            "api_key": "OFFLINE_TEST",
            "api_secret": "OFFLINE_TEST",
            "currency": "USDT",
        },
    )

    monkeypatch.setattr(
        P,
        "_resolve_native_symbol",
        lambda credentials, symbol: ("SOLUSDT", meta),
    )

    monkeypatch.setattr(
        P.time, "sleep", lambda *args: None
    )

    accepted = []

    def fake_child(credentials, **kwargs):
        order_id = str(len(accepted) + 1)

        child = {
            "ok": True,
            "order_id": order_id,
            "price": kwargs["price"],
            "size": kwargs["size"],
            "error": None,
        }

        accepted.append(child)

        return child

    submit = Mock(side_effect=fake_child)

    monkeypatch.setattr(
        P, "_place_limit_child", submit
    )

    verify = Mock(
        side_effect=lambda *args, **kwargs: [
            {"orderID": child["order_id"]}
            for child in accepted
        ]
    )

    monkeypatch.setattr(
        P, "_fetch_active_orders_for_symbol", verify
    )

    return meta, submit, verify


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_successful_submission(
    offline_agent, distribution
):
    meta, submit, verify = offline_agent

    result = P._ladder(
        "offline-test",
        request(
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

    verify.assert_called_once()


def test_partial_submission(offline_agent):
    meta, submit, verify = offline_agent

    submit.side_effect = [
        {
            "ok": True,
            "order_id": "1",
            "price": D("100"),
            "size": D("1"),
        },
        {
            "ok": False,
            "order_id": None,
            "error": "insufficient balance",
        },
        {
            "ok": True,
            "order_id": "3",
            "price": D("90"),
            "size": D("1"),
        },
    ]

    verify.side_effect = None

    verify.return_value = [
        {"orderID": "1"},
        {"orderID": "3"},
    ]

    result = P._ladder(
        "offline-test",
        request(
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

    # Preserve existing sequential continuation behavior.
    assert submit.call_count == 3


@pytest.mark.parametrize("overrides", [
    {"total_volume": "NaN"},
    {"total_volume": "Infinity"},
    {"total_volume": "0.0001"},
    {"start_price": "NaN"},
    {"end_price": "Infinity"},
    {"end_price": "110"},
    {"order_count": 301},
    {"order_count": "1.5"},
    {"distribution": "unsupported"},
    {
        "start_price": "100.009",
        "end_price": "100.001",
    },
])
def test_invalid_request_never_submits(
    offline_agent, overrides
):
    meta, submit, verify = offline_agent

    result = P._ladder(
        "offline-test",
        request(**overrides),
    )

    assert result.error is not None

    submit.assert_not_called()
    verify.assert_not_called()


def test_invalid_metadata_never_submits(
    offline_agent
):
    meta, submit, verify = offline_agent

    del meta["_ladder_raw_constraints"]["tickSize"]

    result = P._ladder(
        "offline-test",
        request(),
    )

    assert result.error is not None

    submit.assert_not_called()
    verify.assert_not_called()


def test_impossible_notional_never_submits(
    offline_agent
):
    meta, submit, verify = offline_agent

    meta["min_notional"] = D("100")

    meta["_ladder_raw_constraints"][
        "minOrderValueRv"
    ] = "100"

    result = P._ladder(
        "offline-test",
        request(total_volume="0.1"),
    )

    assert result.error is not None

    submit.assert_not_called()
    verify.assert_not_called()
