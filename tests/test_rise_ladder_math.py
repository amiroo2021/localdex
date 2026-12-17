from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_rise_agent as R

from plugins.trade.ladder_math import (
    ladder_shape_valid,
    ladder_distribution_weights,
)


DISTRIBUTIONS = [
    "uniform",
    "half_gaussian",
    "gaussian",
]


def plan(**overrides):
    args = {
        "side": "buy",
        "distribution": "uniform",
        "order_count": 10,
        "total_volume": D("100"),
        "start_price": D("100"),
        "end_price": D("90"),
        "step_size": D("0.001"),
        "step_price": D("0.01"),
        "min_order_size": D("0.001"),
    }

    args.update(overrides)

    return R._build_rise_ladder_children(**args)


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("count", [1, 2, 10, 50, 100, 200])
def test_complete_ladder(distribution, side, count):
    start, end = (
        (D("100"), D("90"))
        if side == "buy"
        else (D("90"), D("100"))
    )

    children, submitted, omitted = plan(
        side=side,
        distribution=distribution,
        order_count=count,
        total_volume=D("1000"),
        start_price=start,
        end_price=end,
    )

    assert len(children) == count
    assert omitted == 0

    prices = [child["price"] for child in children]
    sizes = [child["size"] for child in children]

    assert submitted == sum(sizes) == D("1000")

    assert prices == sorted(
        prices,
        reverse=(side == "buy"),
    )

    if count == 1:
        assert prices == [D("95")]
    else:
        assert prices[0] == start
        assert prices[-1] == end

    assert all(
        min(start, end) <= price <= max(start, end)
        for price in prices
    )

    assert all(
        price % D("0.01") == 0
        for price in prices
    )

    assert all(
        size > 0 and size % D("0.001") == 0
        for size in sizes
    )

    assert all(
        child["side"] == side
        for child in children
    )

    assert ladder_shape_valid(
        [int(size / D("0.001")) for size in sizes],
        distribution,
    )


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_shared_weights(distribution):
    assert R._ladder_distribution_weights(
        10, distribution
    ) == ladder_distribution_weights(
        10, distribution
    )


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_volume_floor(distribution):
    children, submitted, omitted = plan(
        distribution=distribution,
        total_volume=D("10.0009"),
    )

    assert len(children) == 10
    assert submitted == D("10")
    assert submitted == sum(
        child["size"] for child in children
    )
    assert omitted == 0


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_duplicate_prices_not_merged(distribution):
    children, submitted, omitted = plan(
        distribution=distribution,
        order_count=100,
        total_volume=D("100"),
        start_price=D("100.01"),
        end_price=D("100"),
    )

    assert len(children) == 100

    assert len({
        child["price"] for child in children
    }) == 2

    assert submitted == D("100")
    assert omitted == 0


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_nonstandard_increments(distribution):
    children, submitted, omitted = plan(
        distribution=distribution,
        start_price=D("100.12"),
        end_price=D("90.13"),
        total_volume=D("100.009"),
        step_price=D("0.25"),
        step_size=D("0.005"),
        min_order_size=D("0.007"),
    )

    assert len(children) == 10
    assert submitted == D("100.005")
    assert omitted == 0

    for child in children:
        price = child["price"]
        size = child["size"]

        assert D("90.13") <= price <= D("100.12")
        assert price % D("0.25") == 0
        assert size % D("0.005") == 0
        assert size >= D("0.007")


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_minimum_redistribution(distribution):
    children, submitted, omitted = plan(
        distribution=distribution,
        order_count=10,
        total_volume=D("1"),
        step_size=D("0.01"),
        min_order_size=D("0.05"),
    )

    assert len(children) == 10
    assert submitted == D("1")
    assert omitted == 0

    sizes = [child["size"] for child in children]

    assert min(sizes) >= D("0.05")

    assert ladder_shape_valid(
        [int(size / D("0.01")) for size in sizes],
        distribution,
    )


def test_minimum_rounds_up():
    children, submitted, omitted = plan(
        order_count=2,
        total_volume=D("0.02"),
        step_size=D("0.005"),
        min_order_size=D("0.007"),
    )

    assert [
        child["size"] for child in children
    ] == [D("0.01"), D("0.01")]

    assert submitted == D("0.02")
    assert omitted == 0


def test_zero_minimum_uses_increment():
    children, submitted, omitted = plan(
        min_order_size=D("0"),
    )

    assert all(
        child["size"] >= D("0.001")
        for child in children
    )


def test_unaligned_range_stays_inside():
    children, _, _ = plan(
        start_price=D("100.009"),
        end_price=D("99.991"),
    )

    assert [
        child["price"] for child in children
    ] == [D("100")] * 10


def test_downward_rounding_preference():
    prices = R._build_ladder_prices(
        D("100.009"),
        D("90.009"),
        2,
        D("0.01"),
    )

    assert prices == [
        D("100"),
        D("90.01"),
    ]


def test_single_child_midpoint():
    children, submitted, omitted = plan(
        order_count=1,
        start_price=D("100.01"),
        end_price=D("90"),
    )

    assert len(children) == 1
    assert children[0]["price"] == D("95")
    assert submitted == D("100")
    assert omitted == 0


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_compatibility_allocator(distribution):
    sizes, submitted = R._allocate_ladder_sizes(
        D("10.0009"),
        10,
        D("0.001"),
        distribution,
    )

    assert len(sizes) == 10
    assert submitted == sum(sizes) == D("10")


@pytest.mark.parametrize("overrides", [
    {"order_count": 0},
    {"order_count": -1},
    {"side": "invalid"},
    {"distribution": "unsupported"},
    {"total_volume": D("0")},
    {"total_volume": D("-1")},
    {"total_volume": D("NaN")},
    {"total_volume": D("Infinity")},
    {"total_volume": D("0.0001")},
    {"start_price": D("0")},
    {"start_price": D("NaN")},
    {"end_price": D("Infinity")},
    {"end_price": D("110")},
    {"end_price": D("100")},
    {"side": "sell"},
    {"step_price": D("0")},
    {"step_price": D("-1")},
    {"step_price": D("NaN")},
    {"step_price": D("Infinity")},
    {"step_size": D("0")},
    {"step_size": D("-1")},
    {"step_size": D("NaN")},
    {"step_size": D("Infinity")},
    {"min_order_size": D("-1")},
    {"min_order_size": D("NaN")},
    {"min_order_size": D("Infinity")},
    {
        "start_price": D("100.009"),
        "end_price": D("100.001"),
    },
    {
        "order_count": 2,
        "total_volume": D("0.015"),
        "step_size": D("0.005"),
        "min_order_size": D("0.007"),
    },
    {
        "total_volume": D("0.01"),
        "min_order_size": D("0.01"),
    },
])
def test_impossible_plan(overrides):
    with pytest.raises(ValueError):
        plan(**overrides)


def test_integer_wire_units():
    children, _, _ = plan(
        step_price=D("0.25"),
        step_size=D("0.005"),
    )

    for child in children:
        price = child["price"]
        size = child["size"]

        ticks = R._rise_steps(price, D("0.25"))
        steps = R._rise_steps(size, D("0.005"))

        assert ticks > 0
        assert steps > 0

        assert D(ticks) * D("0.25") == price
        assert D(steps) * D("0.005") == size


def test_wire_quantization_mismatch(monkeypatch):
    monkeypatch.setattr(
        R,
        "_rise_steps",
        lambda value, step: 0,
    )

    with pytest.raises(ValueError, match="MISMATCH"):
        plan()


def confirmed_test_request(**overrides):
    """Simulate central preparation and user confirmation."""
    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
    )

    req = request(**overrides)
    req.setdefault("account", "offline-test")
    req.setdefault("exchange", R.name)
    req["operation"] = "ladder"

    instrument = R._rise_ladder_constraint_snapshot({
            "symbol": "SOL",
            "market_id": "1",
            "step_price": "0.01",
            "step_size": "0.001",
            "min_order_size": "0.001",
        }, "SOL")

    req["confirmed_plan"] = prepare_futures_ladder_plan(
        req, instrument
    )

    return req


def request(**overrides):
    args = {
        "symbol": "SOL",
        "side": "buy",
        "distribution": "uniform",
        "order_count": 10,
        "total_volume": "100",
        "start_price": "100",
        "end_price": "90",
        "time_in_force": "GTC",
        "dry_run": False,
    }

    args.update(overrides)

    return args


@pytest.fixture
def offline_agent(monkeypatch):
    market = {
        "symbol": "SOL",
        "market_id": "1",
        "step_price": "0.01",
        "step_size": "0.001",
        "min_order_size": "0.001",
    }

    monkeypatch.setattr(
        R,
        "_lookup_credentials",
        lambda account: (
            "OFFLINE_WALLET",
            "OFFLINE_SIGNER",
        ),
    )

    monkeypatch.setattr(
        R,
        "_fetch_markets_payload",
        lambda: {},
    )

    monkeypatch.setattr(
        R,
        "_market_cache",
        lambda payload, extra: {"1": market},
    )

    resolve = Mock(return_value=market)

    monkeypatch.setattr(
        R,
        "_resolve_market_by_symbol",
        resolve,
    )

    accepted = []

    def fake_submit(**kwargs):
        price = kwargs["requested_price"]
        size = kwargs["requested_volume"]

        order_id = str(len(accepted) + 1)

        payload = {
            "price_ticks": R._rise_steps(
                price,
                D(market["step_price"]),
            ),
            "size_steps": R._rise_steps(
                size,
                D(market["step_size"]),
            ),
        }

        accepted.append(payload)

        response = SimpleNamespace(
            success=True,
            error=None,
            order=SimpleNamespace(
                exchange_order_id=order_id,
            ),
        )

        return response, payload, size, price

    submit = Mock(side_effect=fake_submit)

    monkeypatch.setattr(
        R,
        "_submit_rise_limit_order",
        submit,
    )

    def fake_verify(**kwargs):
        ids = [
            row["response_order_id"]
            for row in kwargs["expected_payloads"]
        ]

        return True, ids, []

    verify = Mock(side_effect=fake_verify)

    monkeypatch.setattr(
        R,
        "_verify_rise_ladder_submission",
        verify,
    )

    return market, resolve, submit, verify


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_successful_submission(
    offline_agent,
    distribution,
):
    market, resolve, submit, verify = offline_agent

    result = R._execute_ladder(
        "offline-test",
        confirmed_test_request(
            distribution=distribution,
            total_volume="10.0009",
        ),
    )

    assert result.error is None
    assert result.ladder.verified

    assert result.ladder.requested_order_count == 10
    assert result.ladder.submitted_order_count == 10
    assert result.ladder.omitted_order_count == 0
    assert result.ladder.omitted_below_minimum == 0

    assert D(
        result.ladder.requested_volume
    ) == D("10.0009")

    assert D(
        result.ladder.submitted_volume
    ) == D("10")

    assert submit.call_count == 10
    verify.assert_called_once()

    calls = [
        call.kwargs
        for call in submit.call_args_list
    ]

    assert all(
        call["requested_side"] == "buy"
        for call in calls
    )

    assert all(
        call["verify_after_submit"] is False
        for call in calls
    )

    assert all(
        call["reduce_only"] is False
        for call in calls
    )

    assert ladder_shape_valid(
        [
            int(call["requested_volume"] / D("0.001"))
            for call in calls
        ],
        distribution,
    )

    expected = verify.call_args.kwargs[
        "expected_payloads"
    ]

    assert len(expected) == 10

    assert len({
        row["response_order_id"]
        for row in expected
    }) == 10


def test_duplicate_price_submission(offline_agent):
    market, resolve, submit, verify = offline_agent

    result = R._execute_ladder(
        "offline-test",
        confirmed_test_request(
            order_count=100,
            start_price="100.01",
            end_price="100",
        ),
    )

    assert result.error is None
    assert result.ladder.submitted_order_count == 100
    assert submit.call_count == 100

    prices = {
        call.kwargs["requested_price"]
        for call in submit.call_args_list
    }

    assert len(prices) == 2


def test_stops_after_first_failure(offline_agent):
    market, resolve, submit, verify = offline_agent

    original = submit.side_effect
    calls = []

    def fail_second(**kwargs):
        calls.append(kwargs)

        if len(calls) == 2:
            return (
                SimpleNamespace(
                    success=False,
                    order=None,
                    error=SimpleNamespace(
                        code="ORDER_SUBMISSION_FAILED",
                        message="Offline rejection",
                    ),
                ),
                {},
                D("0"),
                D("0"),
            )

        return original(**kwargs)

    submit.side_effect = fail_second

    result = R._execute_ladder(
        "offline-test",
        confirmed_test_request(
            order_count=3,
            total_volume="3",
        ),
    )

    assert result.error is not None
    assert result.ladder.partial
    assert not result.ladder.verified

    assert result.ladder.submitted_order_count == 1
    assert result.ladder.omitted_order_count == 2

    assert D(
        result.ladder.submitted_volume
    ) == D("1")

    assert submit.call_count == 2
    verify.assert_not_called()


def test_verification_failure(offline_agent):
    market, resolve, submit, verify = offline_agent

    verify.side_effect = None
    verify.return_value = (False, [], [])

    result = R._execute_ladder(
        "offline-test",
        confirmed_test_request(
            order_count=3,
            total_volume="3",
        ),
    )

    assert result.error is not None
    assert result.ladder.partial
    assert not result.ladder.verified
    assert result.ladder.submitted_order_count == 3

    assert submit.call_count == 3


@pytest.mark.parametrize("overrides", [
    {"total_volume": "NaN"},
    {"total_volume": "Infinity"},
    {"total_volume": "0.0001"},
    {"start_price": "NaN"},
    {"end_price": "Infinity"},
    {"end_price": "110"},
    {"order_count": 0},
    {"order_count": "1.5"},
    {"side": "invalid"},
    {"distribution": "unsupported"},
    {
        "start_price": "100.009",
        "end_price": "100.001",
    },
])
def test_invalid_request_never_submits(
    offline_agent,
    overrides,
):
    market, resolve, submit, verify = offline_agent

    result = R._execute_ladder(
        "offline-test",
        request(**overrides),
    )

    assert result.error is not None
    submit.assert_not_called()
    verify.assert_not_called()


@pytest.mark.parametrize("key", [
    "step_price",
    "step_size",
])
@pytest.mark.parametrize("value", [
    "0",
    "-1",
    "NaN",
    "Infinity",
    "invalid",
    "",
    None,
])
def test_invalid_metadata_never_submits(
    offline_agent,
    key,
    value,
):
    market, resolve, submit, verify = offline_agent

    market[key] = value

    result = R._execute_ladder(
        "offline-test",
        request(),
    )

    assert result.error is not None
    assert result.error.code == "INVALID_MARKET_METADATA"

    submit.assert_not_called()
    verify.assert_not_called()


@pytest.mark.parametrize("value", [
    "-1",
    "NaN",
    "Infinity",
    "invalid",
])
def test_invalid_minimum_never_submits(
    offline_agent,
    value,
):
    market, resolve, submit, verify = offline_agent

    market["min_order_size"] = value

    result = R._execute_ladder(
        "offline-test",
        request(),
    )

    assert result.error is not None
    assert result.error.code == "INVALID_MARKET_METADATA"

    submit.assert_not_called()


def test_unknown_market_never_submits(offline_agent):
    market, resolve, submit, verify = offline_agent

    resolve.return_value = None

    result = R._execute_ladder(
        "offline-test",
        request(),
    )

    assert result.error is not None
    assert result.error.code == "INSTRUMENT_NOT_FOUND"

    submit.assert_not_called()


def test_impossible_minimum_never_submits(offline_agent):
    market, resolve, submit, verify = offline_agent

    market["min_order_size"] = "10"

    result = R._execute_ladder(
        "offline-test",
        request(total_volume="1"),
    )

    assert result.error is not None
    assert result.error.code == "LADDER_PREFLIGHT_FAILED"

    submit.assert_not_called()
    verify.assert_not_called()


def test_single_child_submission(offline_agent):
    market, resolve, submit, verify = offline_agent

    result = R._execute_ladder(
        "offline-test",
        confirmed_test_request(
            order_count=1,
            total_volume="1",
            distribution="gaussian",
        ),
    )

    assert result.error is None
    assert result.ladder.verified

    submit.assert_called_once()

    payload = submit.call_args.kwargs

    assert payload["requested_price"] == D("95")
    assert payload["requested_volume"] == D("1")


def test_unconfirmed_ladder_never_submits(offline_agent):
    market, resolve, submit, verify = offline_agent

    result = R._execute_ladder("offline-test", request())

    assert result.error is not None
    submit.assert_not_called()
