from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_nado_agent as N
from plugins.trade.ladder_math import ladder_shape_valid


DISTRIBUTIONS = [
    "uniform",
    "half_gaussian",
    "gaussian",
]


def market(
    tick="0.01",
    step="0.001",
    minimum="10",
):
    tick = D(tick)
    step = D(step)
    minimum = D(minimum)

    return {
        "symbol": "SOL-PERP",
        "product_id": 4,
        "type": "perp",
        "price_increment_x18": int(tick * N.X18),
        "size_increment": int(step * N.X18),
        "min_size": int(minimum * N.X18),
        "tick_size": tick,
        "qty_step": step,
        "min_notional": minimum,
    }



def plan(**overrides):
    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
        confirmed_futures_children,
    )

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

    instrument = N._nado_ladder_constraint_snapshot(
        args["meta"]
    )

    request = {
        "exchange": "nado",
        "account": "synthetic",
        "symbol": instrument["symbol"],
        "side": args["side"],
        "distribution": args["distribution"],
        "order_count": str(args["count"]),
        "total_volume": str(args["total"]),
        "start_price": str(args["start"]),
        "end_price": str(args["end"]),
    }

    result = prepare_futures_ladder_plan(
        request, instrument
    )

    return confirmed_futures_children(
        result, request, instrument
    )


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("count", [1, 2, 10, 50, 100, 200])
def test_complete_ladder(distribution, side, count):
    start, end = (
        (D("100"), D("90"))
        if side == "buy"
        else (D("90"), D("100"))
    )

    meta = market()

    prices, sizes = plan(
        start=start,
        end=end,
        count=count,
        total=D("1000"),
        side=side,
        distribution=distribution,
        meta=meta,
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

    assert ladder_shape_valid(
        [int(s / D("0.001")) for s in sizes],
        distribution,
    )

    for price, size in zip(prices, sizes):
        px = N._quantize_price_x18(
            price, meta["price_increment_x18"]
        )

        qty = N._quantize_size_x18(
            size, meta["size_increment"]
        )

        assert D(px) / N.X18 == price
        assert D(qty) / N.X18 == size

        assert (
            (px * qty) // N.X18_INT
            >= meta["min_size"]
        )


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_volume_floor(distribution):
    prices, sizes = plan(
        total=D("10.0009"),
        distribution=distribution,
    )

    assert sum(sizes) == D("10.000")


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_duplicate_prices(distribution):
    prices, sizes = plan(
        start=D("100.01"),
        end=D("100"),
        count=200,
        total=D("1000"),
        distribution=distribution,
    )

    assert len(prices) == len(sizes) == 200
    assert len(set(prices)) == 2
    assert sum(sizes) == D("1000")


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_non_power_of_ten_increments(distribution):
    prices, sizes = plan(
        start=D("100.12"),
        end=D("90.13"),
        total=D("100.009"),
        distribution=distribution,
        meta=market(
            tick="0.25",
            step="0.005",
            minimum="20",
        ),
    )

    assert len(prices) == len(sizes) == 10

    assert all(
        D("90.13") <= p <= D("100.12")
        for p in prices
    )

    assert all(p % D("0.25") == 0 for p in prices)
    assert all(s % D("0.005") == 0 for s in sizes)

    assert all(
        p * s >= D("20")
        for p, s in zip(prices, sizes)
    )

    assert sum(sizes) == D("100.005")


def test_per_child_notional():
    prices, sizes = plan(
        start=D("100"),
        end=D("50"),
        count=2,
        total=D("0.3"),
        side="buy",
        distribution="half_gaussian",
        meta=market(
            tick="1",
            step="0.1",
            minimum="10",
        ),
    )

    assert prices == [D("100"), D("50")]
    assert sizes == [D("0.1"), D("0.2")]


def test_single_order_start_preserved():
    prices, sizes = plan(count=1)

    assert prices == [D("100")]
    assert sizes == [D("100")]


def test_unaligned_range():
    prices, _ = plan(
        start=D("100.009"),
        end=D("99.991"),
    )

    assert prices == [D("100")] * 10


def test_compatibility_allocator():
    sizes = _central_allocator_for_test(
        D("1.0009"),
        10,
        D("0.001"),
        "gaussian",
        D("0.01"),
    )

    assert len(sizes) == 10
    assert sum(sizes) == D("1")
    assert min(sizes) >= D("0.01")


@pytest.mark.parametrize("overrides", [
    {"count": 0},
    {"count": 201},
    {"total": D("0")},
    {"total": D("NaN")},
    {"total": D("Infinity")},
    {"total": D("0.001")},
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
        "start": D("1e21"),
        "end": D("9e20"),
        "count": 1,
    },
    {
        "total": D("1e21"),
        "count": 1,
    },
])
def test_impossible_plan(overrides):
    with pytest.raises(ValueError):
        plan(**overrides)


@pytest.mark.parametrize("key,value", [
    ("price_increment_x18", 0),
    ("price_increment_x18", -1),
    ("price_increment_x18", "NaN"),
    ("price_increment_x18", "1.5"),
    ("size_increment", 0),
    ("size_increment", -1),
    ("size_increment", "Infinity"),
    ("min_size", -1),
    ("min_size", "NaN"),
    ("tick_size", D("0.02")),
    ("qty_step", D("0.002")),
    ("min_notional", D("11")),
])
def test_invalid_metadata(key, value):
    meta = market()
    meta[key] = value

    with pytest.raises(ValueError):
        plan(meta=meta)


@pytest.mark.parametrize("key", [
    "price_increment_x18",
    "size_increment",
    "min_size",
])
def test_missing_wire_metadata(key):
    meta = market()
    del meta[key]

    with pytest.raises(ValueError):
        plan(meta=meta)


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
    # This fixture mocks individual child submission.
    # Exercise the supported concurrent-mode override.
    monkeypatch.setenv(
        "NADO_LADDER_SUBMISSION_MODE", "concurrent"
    )
    meta = market()

    monkeypatch.setattr(
        N,
        "_lookup_credentials",
        lambda account: {"account": account},
    )

    monkeypatch.setattr(
        N,
        "_require_signer",
        lambda credentials: "OFFLINE_TEST_ONLY",
    )

    monkeypatch.setattr(
        N,
        "_resolve_symbol_meta",
        lambda credentials, symbol, **kwargs: meta,
    )

    monkeypatch.setattr(
        N,
        "_ensure_contracts",
        lambda credentials: {},
    )

    monkeypatch.setattr(
        N,
        "_display_symbol",
        lambda meta: "SOL",
    )

    monkeypatch.setattr(
        N.time,
        "sleep",
        lambda *args: None,
    )

    accepted = []

    def fake_child(credentials, **kwargs):
        digest = "mock-" + str(len(accepted) + 1)

        child = {
            "ok": True,
            "digest": digest,
            "price": kwargs["price"],
            "size": kwargs["size"],
        }

        accepted.append(child)

        return child

    submit = Mock(side_effect=fake_child)

    monkeypatch.setattr(
        N, "_place_limit_child", submit
    )

    verify = Mock(
        side_effect=lambda *args, **kwargs: [
            {"digest": child["digest"]}
            for child in accepted
        ]
    )

    monkeypatch.setattr(
        N, "_fetch_open_orders", verify
    )

    return meta, submit, verify, accepted


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_successful_submission(
    offline_agent, distribution
):
    meta, submit, verify, accepted = offline_agent

    result = N._ladder(
        "offline-test",
        _confirmed_execution_request(meta, request(
            distribution=distribution,
            order_count=2,
            total_volume="10.0009",
        )),
    )

    assert result.error is None
    assert result.ladder.verified
    assert result.ladder.requested_order_count == 2
    assert result.ladder.submitted_order_count == 2
    assert result.ladder.distribution == distribution

    assert D(result.ladder.requested_volume) == D("10.0009")
    assert D(result.ladder.submitted_volume) == D("10")

    assert submit.call_count == 2
    verify.assert_called_once()


def test_parallel_submission(offline_agent):
    meta, submit, verify, accepted = offline_agent

    # Unique digest derived from each distinct price.
    def fake_child(credentials, **kwargs):
        return {
            "ok": True,
            "digest": str(kwargs["price"]),
            "price": kwargs["price"],
            "size": kwargs["size"],
        }

    submit.side_effect = fake_child

    verify.side_effect = lambda *args, **kwargs: [
        {"digest": str(call.kwargs["price"])}
        for call in submit.call_args_list
    ]

    result = N._ladder(
        "offline-test",
        _confirmed_execution_request(meta, request(
            distribution="gaussian",
            order_count=10,
        )),
    )

    assert result.error is None
    assert result.ladder.verified
    assert result.ladder.submitted_order_count == 10
    assert submit.call_count == 10


def test_partial_submission(offline_agent):
    meta, submit, verify, accepted = offline_agent

    submit.side_effect = [
        {
            "ok": True,
            "digest": "mock-1",
            "price": D("100"),
            "size": D("1"),
        },
        {
            "ok": False,
            "error": "synthetic_rejection",
        },
    ]

    verify.side_effect = None
    verify.return_value = [{"digest": "mock-1"}]

    result = N._ladder(
        "offline-test",
        _confirmed_execution_request(meta, request(
            order_count=2,
            total_volume="2",
        )),
    )

    assert result.error is None
    assert result.ladder.partial
    assert result.ladder.submitted_order_count == 1
    assert D(result.ladder.submitted_volume) == D("1")
    assert submit.call_count == 2


@pytest.mark.parametrize("overrides", [
    {"total_volume": "NaN"},
    {"total_volume": "Infinity"},
    {"total_volume": "0.001"},
    {"start_price": "NaN"},
    {"end_price": "Infinity"},
    {"end_price": "110"},
    {"order_count": 201},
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
    meta, submit, verify, accepted = offline_agent

    result = N._ladder(
        "offline-test",
        request(**overrides),
    )

    assert result.error is not None
    submit.assert_not_called()
    verify.assert_not_called()


def test_invalid_metadata_never_submits(offline_agent):
    meta, submit, verify, accepted = offline_agent

    confirmed = _confirmed_execution_request(
        meta, request()
    )

    meta["size_increment"] = 0

    result = N._ladder(
        "offline-test",
        confirmed,
    )

    assert result.error is not None
    submit.assert_not_called()
    verify.assert_not_called()


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_child_signed_after_rate_limit_wait(monkeypatch, side):
    clock = [1000.0]
    events = []
    sent = []

    monkeypatch.setattr(N.time, "time", lambda: clock[0])

    monkeypatch.setattr(
        N, "_sender_hex", lambda credentials: "offline-sender"
    )

    def acquire(**kwargs):
        events.append("admitted")
        clock[0] += 90

    monkeypatch.setattr(
        N.nado_rate_limit.LIMITER,
        "acquire",
        acquire,
    )

    def sign(**kwargs):
        events.append("signed")
        assert events == ["admitted", "signed"]
        return "offline-signature"

    monkeypatch.setattr(N, "_sign_place_order", sign)

    def transport(credentials, **kwargs):
        events.append("sent")

        order = kwargs["payload"]["place_order"]["order"]

        recv_time_ms = int(order["nonce"]) >> 20
        now_ms = int(clock[0] * 1000)

        assert recv_time_ms - now_ms == 50000

        expected_amount = N.X18_INT
        if side == "sell":
            expected_amount = -expected_amount

        assert int(order["amount"]) == expected_amount

        sent.append(order)

        return {
            "status": "success",
            "data": {"digest": "offline-digest"},
        }

    monkeypatch.setattr(N, "_http_json", transport)

    result = N._place_limit_child(
        {"account": "offline-test"},
        private_key="offline-key",
        contracts={"chain_id": 1},
        meta=market(),
        side=side,
        price=D("100"),
        size=D("1"),
    )

    assert result["ok"]
    assert len(sent) == 1
    assert events == ["admitted", "signed", "sent"]


def test_recv_time_error_not_rate_limit(offline_agent):
    meta, submit, verify, accepted = offline_agent

    submit.side_effect = [
        {
            "ok": True,
            "digest": "mock-1",
            "price": D("100"),
            "size": D("1"),
        },
        {
            "ok": False,
            "error": (
                "Request received after 'recv_time'. "
                "Ensure that your 'recv_time' allows "
                "adequate time for requests to be received."
            ),
        },
    ]

    verify.side_effect = None
    verify.return_value = [{"digest": "mock-1"}]

    result = N._ladder(
        "offline-test",
        _confirmed_execution_request(meta, request(order_count=2, total_volume="2")),
    )

    assert result.ladder.partial
    assert result.ladder.submitted_order_count == 1
    assert not result.ladder.rate_limited
    assert "recv_time" in result.ladder.exchange_reason
    assert submit.call_count == 2


def test_genuine_rate_limit_classification(offline_agent):
    meta, submit, verify, accepted = offline_agent

    submit.side_effect = [
        {
            "ok": True,
            "digest": "mock-1",
            "price": D("100"),
            "size": D("1"),
        },
        {
            "ok": False,
            "error": "Nado rate limit: HTTP 429",
            "rate_limited": True,
        },
    ]

    verify.side_effect = None
    verify.return_value = [{"digest": "mock-1"}]

    result = N._ladder(
        "offline-test",
        _confirmed_execution_request(meta, request(order_count=2, total_volume="2")),
    )

    assert result.ladder.partial
    assert result.ladder.rate_limited
    assert result.ladder.submitted_order_count == 1
    assert submit.call_count == 2


def test_fresh_transport_never_retries_write(monkeypatch):
    acquire = Mock()
    build = Mock(return_value={"place_order": {}})
    send = Mock(side_effect=N.NadoRateLimited("HTTP 429"))

    monkeypatch.setattr(
        N.nado_rate_limit.LIMITER, "acquire", acquire
    )

    monkeypatch.setattr(N, "_http_json", send)

    with pytest.raises(N.NadoRateLimited):
        N._gateway_place_order_fresh(
            {"account": "offline-test"},
            build,
        )

    acquire.assert_called_once()
    build.assert_called_once()
    send.assert_called_once()


from decimal import Decimal
from typing import List

def _central_allocator_for_test(total: Decimal, count: int, increment: Decimal, distribution: str, min_size: Decimal=Decimal('0')) -> List[Decimal]:
    """Compatibility wrapper for shared quantity allocation."""
    from plugins.trade.ladder_math import allocate_constrained_ladder_sizes
    if count < 1:
        raise ValueError('Invalid order count')
    key = str(distribution or '').strip().lower().replace(' ', '_')
    return allocate_constrained_ladder_sizes(prices=[Decimal('1')] * count, total_volume=total, size_increment=increment, distribution=key, min_qty=min_size)


def _confirmed_execution_request(meta, request):
    """Prepare a centrally validated plan for offline execution tests."""
    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
    )

    routed = dict(
        request,
        operation="ladder",
        exchange="nado",
        account="offline-test",
    )

    instrument = N._nado_ladder_constraint_snapshot(meta)

    routed["confirmed_plan"] = prepare_futures_ladder_plan(
        routed, instrument
    )

    return routed
