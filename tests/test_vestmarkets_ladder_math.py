from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_vestmarkets_agent as V
from plugins.trade.ladder_math import (
    ladder_distribution_weights,
    ladder_shape_valid,
)


DISTRIBUTIONS = [
    "uniform",
    "half_gaussian",
    "gaussian",
]


def plan(**overrides):
    args = dict(
        start_price=D("100"),
        end_price=D("90"),
        order_count=10,
        total_volume=D("10"),
        side="buy",
        distribution="uniform",
        price_increment=D("0.01"),
        size_increment=D("0.001"),
    )

    args.update(overrides)

    return V._build_vest_ladder_children(**args)


def values(children):
    return (
        [D(row["price_text"]) for row in children],
        [D(row["size_text"]) for row in children],
    )


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("count", [1, 2, 10, 50, 100])
def test_complete_ladder(distribution, side, count):
    start, end = (
        (D("100"), D("90"))
        if side == "buy"
        else (D("90"), D("100"))
    )

    children, kept = plan(
        start_price=start,
        end_price=end,
        order_count=count,
        total_volume=D("100"),
        side=side,
        distribution=distribution,
    )

    prices, sizes = values(children)

    assert len(children) == count

    if count == 1:
        assert prices == [D("95")]
    else:
        assert prices[0] == start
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

    assert sum(sizes) == kept
    assert D("99.9") <= kept <= D("100")

    assert ladder_shape_valid(
        [int(s / D("0.001")) for s in sizes],
        distribution,
    )


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_shared_weights(distribution):
    assert V._ladder_distribution_weights(
        10, distribution
    ) == ladder_distribution_weights(
        10, distribution
    )


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_volume_never_rounded_up(distribution):
    children, kept = plan(
        total_volume=D("10.0009"),
        distribution=distribution,
    )

    _, sizes = values(children)

    assert sum(sizes) == kept == D("10.000")


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_duplicate_prices_preserved(distribution):
    children, kept = plan(
        start_price=D("100.01"),
        end_price=D("100.00"),
        order_count=100,
        total_volume=D("100"),
        distribution=distribution,
    )

    prices, sizes = values(children)

    assert len(children) == 100
    assert len(set(prices)) == 2
    assert sum(sizes) == kept == D("100")


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_venue_tick_and_minimum_constraints(distribution):
    children, kept = plan(
        start_price=D("100.12"),
        end_price=D("90.13"),
        price_increment=D("0.25"),
        distribution=distribution,
        min_qty=D("0.2"),
        min_notional=D("20"),
    )

    prices, sizes = values(children)

    assert len(children) == 10
    assert all(p % D("0.25") == 0 for p in prices)
    assert all(D("90.13") <= p <= D("100.12") for p in prices)
    assert all(s >= D("0.2") for s in sizes)

    assert all(
        p * s >= D("20")
        for p, s in zip(prices, sizes)
    )

    assert sum(sizes) == kept <= D("10")


def test_unaligned_price_range():
    children, _ = plan(
        start_price=D("100.009"),
        end_price=D("99.991"),
    )

    prices, _ = values(children)

    assert prices == [D("100")] * 10


def test_allocator_compatibility():
    sizes, kept = V._ladder_allocate_sizes(
        D("1.0009"),
        10,
        D("0.001"),
        "gaussian",
    )

    assert len(sizes) == 10
    assert sum(sizes) == kept == D("1.000")


@pytest.mark.parametrize("overrides", [
    {"order_count": 0},
    {"order_count": 101},
    {"total_volume": D("0")},
    {"total_volume": D("NaN")},
    {"total_volume": D("Infinity")},
    {"total_volume": D("0.001")},
    {"start_price": D("0")},
    {"start_price": D("NaN")},
    {"end_price": D("Infinity")},
    {"end_price": D("110")},
    {"side": "invalid"},
    {"distribution": "unsupported"},
    {"price_increment": D("0")},
    {"price_increment": D("NaN")},
    {"size_increment": D("-1")},
    {"size_increment": D("Infinity")},
    {"min_qty": D("-1")},
    {"min_notional": D("NaN")},
    {"min_qty": D("100")},
    {"min_notional": D("100000")},
    {
        "start_price": D("100.009"),
        "end_price": D("100.001"),
    },
])
def test_impossible_plan_rejected(overrides):
    with pytest.raises(ValueError):
        plan(**overrides)


def request(**overrides):
    result = {
        "symbol": "SOL",
        "side": "buy",
        "order_count": 10,
        "total_volume": "10",
        "start_price": "100",
        "end_price": "90",
        "distribution": "uniform",
        "dry_run": False,
    }

    result.update(overrides)

    return result


@pytest.fixture
def offline_agent(monkeypatch):
    row = {
        "symbol": "SOL-USD-PERP",
        "price_decimals": 2,
        "size_decimals": 3,
        "tick_sizes": ["0.01"],
    }

    monkeypatch.setattr(
        V,
        "_lookup_credentials",
        lambda account: {
            "account": account,
            "sign_private_key": "OFFLINE_TEST_ONLY",
        },
    )

    monkeypatch.setattr(
        V,
        "_fetch_catalog",
        lambda credentials: [row],
    )

    monkeypatch.setattr(
        V,
        "_vest_resolve_symbol",
        lambda symbol, catalog: catalog,
    )

    monkeypatch.setattr(
        V,
        "_normalize_signing_key",
        lambda key: object(),
    )

    nonce_fetch = Mock(return_value=1000)

    monkeypatch.setattr(
        V, "_fetch_next_nonce", nonce_fetch
    )

    nonce = iter(range(1001, 10000))

    monkeypatch.setattr(
        V,
        "_allocate_nonce",
        lambda *args, **kwargs: next(nonce),
    )

    def fake_payload(**kwargs):
        return {
            "order": {
                "time": kwargs["time_ms"],
                "nonce": kwargs["nonce"],
                "limitPrice": kwargs["limit_price_text"],
                "size": kwargs["size_text"],
            }
        }

    build = Mock(side_effect=fake_payload)

    monkeypatch.setattr(
        V, "_build_new_order_payload", build
    )

    submit = Mock()

    monkeypatch.setattr(
        V, "_submit_new_order", submit
    )

    monkeypatch.setattr(
        V,
        "_extract_order_id",
        lambda payload: payload.get("id"),
    )

    verify = Mock(return_value=(True, {}))

    monkeypatch.setattr(
        V, "_verify_order_status", verify
    )

    return row, nonce_fetch, build, submit, verify


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_successful_submission_result(
    offline_agent, distribution
):
    row, nonce_fetch, build, submit, verify = offline_agent

    submit.side_effect = [
        {"id": f"mock-{i}"}
        for i in range(10)
    ]

    result = V._ladder(
        "offline-test",
        request(
            distribution=distribution,
            total_volume="10.0009",
        ),
    )

    assert result.error is None
    assert result.ladder.requested_order_count == 10
    assert result.ladder.submitted_order_count == 10
    assert result.ladder.distribution == distribution

    assert D(result.ladder.requested_volume) == D("10.0009")
    assert D(result.ladder.submitted_volume) == D("10")

    assert submit.call_count == 10
    assert verify.call_count == 10
    assert build.call_count == 10
    nonce_fetch.assert_called_once()

    assert len(result.data["child_diagnostics"]) == 10
    assert result.data["failed_children"] == []

    assert "child_diagnostics" not in result.ladder.to_dict()

    nonces = [
        call.kwargs["nonce"]
        for call in build.call_args_list
    ]

    assert len(set(nonces)) == 10
    assert nonces == sorted(nonces)


def test_partial_submission_result(offline_agent):
    row, nonce_fetch, build, submit, verify = offline_agent

    submit.side_effect = [
        {"id": "mock-1"},
        RuntimeError("Synthetic offline rejection"),
        {"id": "mock-3"},
    ]

    result = V._ladder(
        "offline-test",
        request(order_count=3, total_volume="3"),
    )

    assert result.error is None
    assert result.ladder.partial is True
    assert result.ladder.submitted_order_count == 2

    assert D(result.ladder.submitted_volume) == D("2")

    assert len(result.data["child_diagnostics"]) == 3
    assert len(result.data["failed_children"]) == 1

    assert submit.call_count == 3
    assert verify.call_count == 2

    assert "child_diagnostics" not in result.ladder.to_dict()


def test_manual_children_preserved(offline_agent):
    row, nonce_fetch, build, submit, verify = offline_agent

    submit.side_effect = [
        {"id": "manual-1"},
        {"id": "manual-2"},
    ]

    result = V._ladder(
        "offline-test",
        request(
            children=[
                {"price": "100", "size": "1"},
                {"price": "99", "size": "2"},
            ]
        ),
    )

    assert result.error is None
    assert result.ladder.distribution == "manual"
    assert result.ladder.submitted_order_count == 2
    assert D(result.ladder.submitted_volume) == D("3")

    assert submit.call_count == 2

    assert [
        D(call.kwargs["size_text"])
        for call in build.call_args_list
    ] == [D("1"), D("2")]


@pytest.mark.parametrize("overrides", [
    {"total_volume": "NaN"},
    {"total_volume": "Infinity"},
    {"total_volume": "0.001"},
    {"start_price": "NaN"},
    {"end_price": "Infinity"},
    {"start_price": "0"},
    {"end_price": "110"},
    {"order_count": 101},
    {"distribution": "unsupported"},
    {"children": [None]},
    {
        "children": [
            {"price": "100", "size": "1"},
            None,
        ]
    },
    {"children": [{"price": "NaN", "size": "1"}]},
    {"children": [{"price": "100", "size": "Infinity"}]},
])
def test_invalid_request_never_submits(
    offline_agent, overrides
):
    row, nonce_fetch, build, submit, verify = offline_agent

    result = V._ladder(
        "offline-test",
        request(**overrides),
    )

    assert result.error is not None

    nonce_fetch.assert_not_called()
    build.assert_not_called()
    submit.assert_not_called()
    verify.assert_not_called()


@pytest.mark.parametrize("field,value", [
    ("price_decimals", None),
    ("price_decimals", "invalid"),
    ("size_decimals", -1),
    ("size_decimals", "NaN"),
    ("minimum_size", "1000"),
    ("minimum_notional", "100000"),
])
def test_invalid_catalog_constraints(
    offline_agent, field, value
):
    row, nonce_fetch, build, submit, verify = offline_agent

    row[field] = value

    result = V._ladder(
        "offline-test",
        request(),
    )

    assert result.error is not None

    nonce_fetch.assert_not_called()
    submit.assert_not_called()
