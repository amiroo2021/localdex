from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_mexc_agent as M
from plugins.trade.ladder_math import ladder_shape_valid


DISTRIBUTIONS = [
    "uniform",
    "half_gaussian",
    "gaussian",
]


def market(
    contract_size="0.01",
    tick="0.01",
    vol_unit="1",
    min_vol="1",
    max_vol=None,
):
    raw = {
        "symbol": "SOL_USDT",
        "contractSize": contract_size,
        "priceUnit": tick,
        "volUnit": vol_unit,
        "minVol": min_vol,
    }

    if max_vol is not None:
        raw["maxVol"] = max_vol

    return {
        "symbol": "SOL_USDT",
        "base": "SOL",
        "quote": "USDT",
        "display": "SOL/USDT",
        "contract_size": D(contract_size),
        "price_unit": D(tick),
        "vol_unit": D(vol_unit),
        "min_vol": D(min_vol),
        "max_leverage": 100,
        "raw": raw,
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

    return M._build_mexc_ladder_plan(**args)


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
    assert all(s % D("0.01") == 0 for s in sizes)
    assert all(s > 0 for s in sizes)

    assert D("999") <= sum(sizes) <= D("1000")

    assert ladder_shape_valid(
        [int(s / D("0.01")) for s in sizes],
        distribution,
    )

    for price, size in zip(prices, sizes):
        contracts = M._coin_to_contracts(size, meta)

        assert contracts >= 1

        assert M._contracts_to_coin(
            D(contracts), meta
        ) == size

        assert M._quantize_price(
            price, meta
        ) == price


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_volume_floor(distribution):
    _, sizes = plan(
        total=D("10.009"),
        distribution=distribution,
    )

    assert sum(sizes) == D("10.00")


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
def test_contract_increment_and_minimum(distribution):
    meta = market(
        contract_size="0.03",
        tick="0.25",
        vol_unit="5",
        min_vol="7",
    )

    prices, sizes = plan(
        start=D("100.12"),
        end=D("90.13"),
        total=D("100.09"),
        distribution=distribution,
        meta=meta,
    )

    assert len(prices) == len(sizes) == 10

    assert all(
        D("90.13") <= p <= D("100.12")
        for p in prices
    )

    assert all(p % D("0.25") == 0 for p in prices)
    assert all(s % D("0.15") == 0 for s in sizes)

    for size in sizes:
        contracts = M._coin_to_contracts(size, meta)

        assert contracts >= 7
        assert contracts % 5 == 0

        assert M._contracts_to_coin(
            D(contracts), meta
        ) == size

    assert sum(sizes) == D("100.05")


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_maximum_contracts(distribution):
    meta = market(
        contract_size="0.01",
        max_vol="100",
    )

    _, sizes = plan(
        count=10,
        total=D("10"),
        distribution=distribution,
        meta=meta,
    )

    assert len(sizes) == 10
    assert all(size == D("1") for size in sizes)


def test_impossible_maximum_contracts():
    with pytest.raises(ValueError):
        plan(
            total=D("20"),
            meta=market(max_vol="100"),
        )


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


def test_minimum_rounds_up_to_contract_step():
    meta = market(
        contract_size="0.01",
        vol_unit="5",
        min_vol="7",
    )

    _, sizes = plan(
        count=2,
        total=D("0.20"),
        meta=meta,
    )

    assert sizes == [D("0.10"), D("0.10")]


def test_insufficient_volume_for_rounded_minimum():
    with pytest.raises(ValueError):
        plan(
            count=2,
            total=D("0.15"),
            meta=market(
                contract_size="0.01",
                vol_unit="5",
                min_vol="7",
            ),
        )


def test_compatibility_allocator():
    sizes = M._ladder_sizes(
        D("10.009"),
        10,
        D("0.01"),
        "gaussian",
        D("0.05"),
    )

    assert len(sizes) == 10
    assert sum(sizes) == D("10")
    assert min(sizes) >= D("0.05")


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
])
def test_impossible_plan(overrides):
    with pytest.raises(ValueError):
        plan(**overrides)


@pytest.mark.parametrize("key,value", [
    ("contract_size", D("0")),
    ("contract_size", D("-1")),
    ("contract_size", D("NaN")),
    ("contract_size", D("0.02")),
    ("price_unit", D("0")),
    ("price_unit", D("Infinity")),
    ("price_unit", D("0.02")),
    ("vol_unit", D("0")),
    ("vol_unit", D("-1")),
    ("vol_unit", D("2")),
    ("min_vol", D("0")),
    ("min_vol", D("NaN")),
    ("min_vol", D("2")),
])
def test_invalid_normalized_metadata(key, value):
    meta = market()
    meta[key] = value

    with pytest.raises(ValueError):
        plan(meta=meta)


@pytest.mark.parametrize("key", [
    "contractSize",
    "priceUnit",
    "volUnit",
    "minVol",
])
def test_missing_original_metadata(key):
    meta = market()
    del meta["raw"][key]

    with pytest.raises(ValueError):
        plan(meta=meta)


@pytest.mark.parametrize("meta", [
    market(vol_unit="0.5"),
    market(min_vol="1.5"),
    market(max_vol="1.5"),
    market(max_vol="0"),
    market(max_vol="-1"),
    market(max_vol="NaN"),
    market(max_vol="Infinity"),
    market(min_vol="10", max_vol="5"),
])
def test_unsupported_contract_constraints(meta):
    with pytest.raises(ValueError):
        plan(meta=meta)


def test_missing_raw_metadata():
    meta = market()
    del meta["raw"]

    with pytest.raises(ValueError):
        plan(meta=meta)


def test_wire_price_precision_loss():
    with pytest.raises(ValueError):
        plan(
            start=D("100.00000000000000001"),
            end=D("100.00000000000000000"),
            count=1,
            meta=market(
                tick="0.00000000000000001"
            ),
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
        M,
        "_lookup_credentials",
        lambda account: {
            "account": account,
            "access_key": "OFFLINE_TEST",
            "secret_key": "OFFLINE_TEST",
        },
    )

    monkeypatch.setattr(
        M,
        "_resolve_meta",
        lambda credentials, symbol: meta,
    )

    monkeypatch.setattr(
        M,
        "_display_symbol",
        lambda meta: "SOL",
    )

    leverage = Mock(return_value=10)

    monkeypatch.setattr(
        M, "_position_leverage", leverage
    )

    monkeypatch.setattr(
        M.time, "sleep", lambda *args: None
    )

    accepted = []

    def fake_child(credentials, **kwargs):
        order_id = str(len(accepted) + 1)

        contracts = M._coin_to_contracts(
            kwargs["size_coin"],
            kwargs["meta"],
        )

        child = {
            "ok": True,
            "order_id": order_id,
            "client_order_id": "mock-" + order_id,
            "error": None,
            "price": M._quantize_price(
                kwargs["price"], kwargs["meta"]
            ),
            "size": M._contracts_to_coin(
                D(contracts), kwargs["meta"]
            ),
            "contracts": contracts,
            "rate_limited": False,
            "attempts": 1,
        }

        accepted.append(child)

        return child

    submit = Mock(side_effect=fake_child)

    monkeypatch.setattr(
        M, "_place_ladder_child", submit
    )

    verify = Mock(
        side_effect=lambda *args, **kwargs: [
            {"orderId": child["order_id"]}
            for child in accepted
        ]
    )

    monkeypatch.setattr(
        M, "_fetch_open_order_rows", verify
    )

    return meta, submit, verify, leverage


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_successful_submission(
    offline_agent, distribution
):
    meta, submit, verify, leverage = offline_agent

    result = M._ladder(
        "offline-test",
        request(
            distribution=distribution,
            order_count=10,
            total_volume="10.009",
        ),
    )

    assert result.error is None
    assert result.ladder.verified
    assert result.ladder.requested_order_count == 10
    assert result.ladder.submitted_order_count == 10
    assert result.ladder.distribution == distribution

    assert D(
        result.ladder.requested_volume
    ) == D("10.009")

    assert D(
        result.ladder.submitted_volume
    ) == D("10")

    assert submit.call_count == 10

    assert [
        call.kwargs["child_index"]
        for call in submit.call_args_list
    ] == list(range(10))

    assert all(
        call.kwargs["leverage"] == 10
        for call in submit.call_args_list
    )

    verify.assert_called_once()


def test_partial_submission(offline_agent):
    meta, submit, verify, leverage = offline_agent

    submit.side_effect = [
        {
            "ok": True,
            "order_id": "1",
            "client_order_id": "mock-1",
            "price": D("100"),
            "size": D("1"),
            "contracts": 100,
            "rate_limited": False,
        },
        {
            "ok": False,
            "order_id": None,
            "error": "insufficient balance",
            "rate_limited": False,
        },
    ]

    verify.side_effect = None
    verify.return_value = [{"orderId": "1"}]

    result = M._ladder(
        "offline-test",
        request(
            order_count=3,
            total_volume="3",
        ),
    )

    assert result.error is None
    assert result.ladder.partial
    assert not result.ladder.verified
    assert result.ladder.submitted_order_count == 1
    assert result.ladder.omitted_order_count == 2

    assert D(
        result.ladder.submitted_volume
    ) == D("1")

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
    meta, submit, verify, leverage = offline_agent

    result = M._ladder(
        "offline-test",
        request(**overrides),
    )

    assert result.error is not None

    submit.assert_not_called()
    verify.assert_not_called()
    leverage.assert_not_called()


def test_invalid_metadata_never_submits(
    offline_agent
):
    meta, submit, verify, leverage = offline_agent

    del meta["raw"]["contractSize"]

    result = M._ladder(
        "offline-test",
        request(),
    )

    assert result.error is not None

    submit.assert_not_called()
    verify.assert_not_called()
    leverage.assert_not_called()


def test_actual_wire_payload(monkeypatch):
    meta = market(
        contract_size="0.03",
        vol_unit="5",
        min_vol="7",
    )

    transport = Mock(
        return_value={
            "success": True,
            "data": {"orderId": "123"},
        }
    )

    monkeypatch.setattr(
        M, "_contract_request", transport
    )

    monkeypatch.setattr(
        M.time, "sleep", lambda *args: None
    )

    result = M._place_ladder_child(
        {
            "account": "offline-test",
            "access_key": "OFFLINE_TEST",
            "secret_key": "OFFLINE_TEST",
        },
        native="SOL_USDT",
        side_in="buy",
        price=D("100"),
        size_coin=D("0.30"),
        meta=meta,
        leverage=10,
        child_index=0,
    )

    assert result["ok"]
    assert result["contracts"] == 10
    assert result["size"] == D("0.30")

    transport.assert_called_once()

    body = transport.call_args.kwargs["body"]

    assert body["symbol"] == "SOL_USDT"
    assert body["vol"] == 10
    assert isinstance(body["vol"], int)
    assert body["price"] == 100.0
    assert body["leverage"] == 10
