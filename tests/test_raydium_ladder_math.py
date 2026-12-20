from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_raydium_agent as R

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
        "distribution": "uniform",
        "order_count": 10,
        "total_volume": D("100"),
        "start_price": D("100"),
        "end_price": D("90"),
        "size_decimals": 3,
        "price_decimals": 2,
        "min_quantity": D("0.001"),
        "min_notional": D("0"),
        "price_increment": D("0.01"),
        "size_increment": D("0.001"),
    }

    args.update(overrides)

    return R._build_raydium_ladder_children(**args)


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
        distribution=distribution,
        order_count=count,
        total_volume=D("1000"),
        start_price=start,
        end_price=end,
    )

    assert len(children) == count
    assert omitted == 0

    prices = [c["price"] for c in children]
    sizes = [c["size"] for c in children]

    assert submitted == sum(sizes) == D("1000")

    assert prices == sorted(
        prices, reverse=(side == "buy")
    )

    if count == 1:
        assert prices == [D("95")]
    else:
        assert prices[0] == start
        assert prices[-1] == end

    assert all(
        min(start, end) <= p <= max(start, end)
        for p in prices
    )

    assert all(p % D("0.01") == 0 for p in prices)

    assert all(
        s > 0 and s % D("0.001") == 0
        for s in sizes
    )

    assert ladder_shape_valid(
        [int(s / D("0.001")) for s in sizes],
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
    assert omitted == 0


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_duplicate_prices(distribution):
    children, submitted, omitted = plan(
        distribution=distribution,
        order_count=100,
        total_volume=D("100"),
        start_price=D("100.01"),
        end_price=D("100"),
    )

    assert len(children) == 100
    assert len({c["price"] for c in children}) == 2
    assert submitted == D("100")
    assert omitted == 0


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_actual_exchange_ticks(distribution):
    children, submitted, omitted = plan(
        distribution=distribution,
        start_price=D("100.12"),
        end_price=D("90.13"),
        total_volume=D("100.009"),
        price_increment=D("0.25"),
        size_increment=D("0.005"),
        min_quantity=D("0.007"),
    )

    assert len(children) == 10
    assert submitted == D("100.005")
    assert omitted == 0

    for child in children:
        assert D("90.13") <= child["price"] <= D("100.12")
        assert child["price"] % D("0.25") == 0
        assert child["size"] % D("0.005") == 0
        assert child["size"] >= D("0.007")


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_minimum_notional_redistribution(
    distribution, side
):
    start, end = (
        (D("100"), D("90"))
        if side == "buy"
        else (D("90"), D("100"))
    )

    children, submitted, omitted = plan(
        distribution=distribution,
        start_price=start,
        end_price=end,
        total_volume=D("2"),
        min_quantity=D("0.01"),
        min_notional=D("10"),
    )

    assert len(children) == 10
    assert submitted == D("2")
    assert omitted == 0

    for child in children:
        assert child["size"] >= D("0.01")
        assert child["price"] * child["size"] >= D("10")

    assert ladder_shape_valid(
        [int(c["size"] / D("0.001")) for c in children],
        distribution,
    )


def test_minimum_quantity_rounds_up():
    children, submitted, omitted = plan(
        order_count=2,
        total_volume=D("0.02"),
        size_increment=D("0.005"),
        min_quantity=D("0.007"),
    )

    assert [c["size"] for c in children] == [
        D("0.01"), D("0.01")
    ]

    assert submitted == D("0.02")
    assert omitted == 0


def test_unaligned_range():
    children, _, _ = plan(
        start_price=D("100.009"),
        end_price=D("99.991"),
    )

    assert [c["price"] for c in children] == [
        D("100")
    ] * 10


def test_downward_rounding_inside_range():
    assert R._build_ladder_prices(
        D("100.009"),
        D("90.009"),
        2,
        2,
    ) == [D("100"), D("90.01")]


def test_single_child_midpoint():
    children, submitted, omitted = plan(
        order_count=1,
        start_price=D("100.01"),
        end_price=D("90"),
    )

    assert children[0]["price"] == D("95")
    assert submitted == D("100")
    assert omitted == 0


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_compatibility_allocator(distribution):
    sizes, submitted = R._allocate_ladder_sizes(
        D("10.0009"),
        10,
        3,
        distribution,
    )

    assert len(sizes) == 10
    assert submitted == sum(sizes) == D("10")


@pytest.mark.parametrize("overrides", [
    {"order_count": 0},
    {"order_count": -1},
    {"total_volume": D("0")},
    {"total_volume": D("-1")},
    {"total_volume": D("NaN")},
    {"total_volume": D("Infinity")},
    {"total_volume": D("0.0001")},
    {"start_price": D("0")},
    {"start_price": D("NaN")},
    {"end_price": D("Infinity")},
    {"distribution": "unsupported"},
    {"price_increment": D("0")},
    {"price_increment": D("-1")},
    {"price_increment": D("NaN")},
    {"price_increment": D("Infinity")},
    {"size_increment": D("0")},
    {"size_increment": D("-1")},
    {"size_increment": D("NaN")},
    {"size_increment": D("Infinity")},
    {"min_quantity": D("-1")},
    {"min_quantity": D("NaN")},
    {"min_notional": D("-1")},
    {"min_notional": D("Infinity")},
    {"price_decimals": -1},
    {"size_decimals": -1},
    {"price_decimals": 1.5},
    {"size_decimals": True},
    {"price_increment": D("0.005")},
    {"size_increment": D("0.0005")},
    {
        "start_price": D("100.009"),
        "end_price": D("100.001"),
    },
    {
        "total_volume": D("0.1"),
        "min_notional": D("10"),
    },
    {
        "order_count": 2,
        "total_volume": D("0.015"),
        "size_increment": D("0.005"),
        "min_quantity": D("0.007"),
    },
])
def test_impossible_plan(overrides):
    with pytest.raises(ValueError):
        plan(**overrides)


def metadata():
    return {
        "symbol": "PERP_SOL_USDC",
        "display_symbol": "SOL",
        "price_precision": 2,
        "size_precision": 3,
        "quote_tick": D("0.01"),
        "base_tick": D("0.001"),
        "min_quantity": D("0.001"),
        "min_notional": D("0"),
    }


@pytest.mark.parametrize("key", [
    "quote_tick",
    "base_tick",
])
@pytest.mark.parametrize("value", [
    None, "", "0", "-1", "NaN", "Infinity", "invalid",
])
def test_invalid_increment_metadata(key, value):
    row = metadata()
    row[key] = value

    with pytest.raises((ValueError, ArithmeticError)):
        R._raydium_ladder_constraints(row)


@pytest.mark.parametrize("key", [
    "price_precision",
    "size_precision",
])
@pytest.mark.parametrize("value", [
    None, "-1", "1.5", "NaN", "Infinity", True,
])
def test_invalid_precision_metadata(key, value):
    row = metadata()
    row[key] = value

    with pytest.raises((ValueError, ArithmeticError)):
        R._raydium_ladder_constraints(row)


@pytest.mark.parametrize("key", [
    "min_quantity",
    "min_notional",
])
@pytest.mark.parametrize("value", [
    "-1", "NaN", "Infinity", "invalid",
])
def test_invalid_minimum_metadata(key, value):
    row = metadata()
    row[key] = value

    with pytest.raises((ValueError, ArithmeticError)):
        R._raydium_ladder_constraints(row)


def test_malformed_raw_minimum_rejected():
    row = metadata()

    row["_ladder_raw_constraints"] = {
        "min_notional": "invalid",
    }

    with pytest.raises((ValueError, ArithmeticError)):
        R._raydium_ladder_constraints(row)


def test_raw_constraint_mismatch_rejected():
    row = metadata()

    row["_ladder_raw_constraints"] = {
        "quote_tick": "0.25",
    }

    with pytest.raises(ValueError):
        R._raydium_ladder_constraints(row)


def test_zero_decimal_precision():
    row = metadata()
    row["price_precision"] = 0
    row["quote_tick"] = D("1")

    constraints = R._raydium_ladder_constraints(row)

    assert constraints["price_decimals"] == 0
    assert constraints["price_increment"] == D("1")


def confirmed_test_request(**overrides):
    """Simulate central preparation and user confirmation."""
    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
    )

    req = request(**overrides)
    req.setdefault("account", "offline-test")
    req.setdefault("exchange", R.name)
    req["operation"] = "ladder"

    instrument = R._raydium_ladder_constraint_snapshot(metadata())

    req["confirmed_plan"] = prepare_futures_ladder_plan(
        req, instrument
    )

    return req


def request(**overrides):
    args = {
        "account": "offline-test",
        "symbol": "SOL",
        "side": "buy",
        "distribution": "uniform",
        "order_count": 10,
        "total_volume": "100",
        "start_price": "100",
        "end_price": "90",
        "dry_run": False,
        "submission_mode": "sequential",
    }

    args.update(overrides)

    return args


@pytest.fixture
def offline_agent(monkeypatch):
    row = metadata()
    orders = []

    monkeypatch.setattr(
        R,
        "_private_get",
        lambda *args, **kwargs: {
            "success": True,
            "data": None,
        },
    )

    monkeypatch.setattr(
        R,
        "_lookup_credentials",
        lambda account: {"account": account},
    )

    monkeypatch.setattr(
        R,
        "_resolve_symbol_metadata",
        lambda symbol: row,
    )

    def fake_submit(credentials, metadata, **kwargs):
        order_id = len(orders) + 1

        orders.append({
            "order_id": order_id,
            "symbol": metadata["symbol"],
            "side": kwargs["side"],
            "price": kwargs["requested_price"],
            "quantity": kwargs["requested_volume"],
        })

        return {
            "exchange_order_id": order_id,
            "submitted_price": str(
                kwargs["requested_price"]
            ),
            "submitted_volume": str(
                kwargs["requested_volume"]
            ),
        }

    submit = Mock(side_effect=fake_submit)

    monkeypatch.setattr(R, "_submit_order", submit)

    fetch = Mock(side_effect=lambda credentials: list(orders))

    monkeypatch.setattr(R, "_fetch_open_orders", fetch)

    def fake_verify(
        rows, *,
        symbol,
        side,
        submitted_price,
        submitted_volume,
    ):
        for item in rows:
            if (
                item["symbol"] == symbol
                and item["side"] == side
                and D(item["price"]) == D(submitted_price)
                and D(item["quantity"]) == D(submitted_volume)
            ):
                return True, item["order_id"]

        return False, None

    verify = Mock(side_effect=fake_verify)

    monkeypatch.setattr(R, "_verify_order", verify)

    return row, orders, submit, fetch, verify


@pytest.mark.parametrize("distribution", DISTRIBUTIONS)
def test_successful_submission(
    offline_agent, distribution
):
    row, orders, submit, fetch, verify = offline_agent

    result = R._execute_ladder(
        confirmed_test_request(
            distribution=distribution,
            total_volume="10.0009",
        )
    )

    assert result.error is None
    assert result.ladder.verified
    assert result.ladder.requested_order_count == 10
    assert result.ladder.submitted_order_count == 10
    assert result.ladder.accepted_child_count == 10
    assert result.ladder.omitted_order_count == 0
    assert result.ladder.omitted_below_minimum == 0

    assert D(result.ladder.requested_volume) == D("10.0009")
    assert D(result.ladder.submitted_volume) == D("10")

    assert submit.call_count == 10
    assert verify.call_count == 10

    assert len(set(result.ladder.child_order_ids)) == 10

    assert ladder_shape_valid(
        [int(o["quantity"] / D("0.001")) for o in orders],
        distribution,
    )


def test_duplicate_children_have_unique_ids(offline_agent):
    row, orders, submit, fetch, verify = offline_agent

    result = R._execute_ladder(
        confirmed_test_request(
            order_count=100,
            start_price="100.01",
            end_price="100",
        )
    )

    assert result.error is None
    assert result.ladder.verified
    assert submit.call_count == 100
    assert len(set(result.ladder.child_order_ids)) == 100

    assert len({o["price"] for o in orders}) == 2


def test_missing_duplicate_child_not_verified(offline_agent):
    row, orders, submit, fetch, verify = offline_agent

    fetch.side_effect = lambda credentials: orders[:1]

    result = R._execute_ladder(
        confirmed_test_request(
            order_count=3,
            total_volume="3",
            start_price="100.009",
            end_price="99.991",
        )
    )

    assert result.error is not None
    assert not result.ladder.verified
    assert result.ladder.partial
    assert result.ladder.accepted_child_count == 3
    assert len(result.ladder.child_order_ids) == 3


def test_duplicate_submitted_ids_rejected(offline_agent):
    row, orders, submit, fetch, verify = offline_agent

    original = submit.side_effect

    def duplicate_id(*args, **kwargs):
        result = original(*args, **kwargs)
        result["exchange_order_id"] = 1
        return result

    submit.side_effect = duplicate_id

    result = R._execute_ladder(
        confirmed_test_request(order_count=3, total_volume="3")
    )

    assert result.error is not None
    assert not result.ladder.verified


def test_missing_submission_id_not_verified(offline_agent):
    row, orders, submit, fetch, verify = offline_agent

    original = submit.side_effect

    def missing_id(*args, **kwargs):
        result = original(*args, **kwargs)
        result["exchange_order_id"] = None
        return result

    submit.side_effect = missing_id

    result = R._execute_ladder(
        confirmed_test_request(order_count=3, total_volume="3")
    )

    assert result.error is not None
    assert not result.ladder.verified
    assert result.ladder.accepted_child_count == 0
    assert result.ladder.uncertain_child_count == 3
    assert result.ladder.not_attempted_child_count == 0
    assert submit.call_count == 3


def test_verification_exception_preserves_ids(offline_agent):
    row, orders, submit, fetch, verify = offline_agent

    fetch.side_effect = RuntimeError(
        "Offline verification unavailable"
    )

    result = R._execute_ladder(
        confirmed_test_request(order_count=3, total_volume="3")
    )

    assert result.error is not None
    assert result.ladder.partial
    assert not result.ladder.verified
    assert result.ladder.accepted_child_count == 3
    assert len(result.ladder.child_order_ids) == 3


def test_serial_continues_after_submission_failure(offline_agent):
    row, orders, submit, fetch, verify = offline_agent

    original = submit.side_effect

    def fail_second(*args, **kwargs):
        if submit.call_count == 2:
            raise RuntimeError("Offline submission rejection")

        return original(*args, **kwargs)

    submit.side_effect = fail_second

    result = R._execute_ladder(
        confirmed_test_request(order_count=3, total_volume="3")
    )

    assert result.error is not None
    assert result.ladder.partial
    assert not result.ladder.verified
    assert result.ladder.submitted_order_count == 2
    assert D(result.ladder.submitted_volume) == D("2")
    assert submit.call_count == 3
    assert result.ladder.uncertain_child_count == 1
    assert result.ladder.not_attempted_child_count == 0

    fetch.assert_called_once()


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
    {"side": "sell"},
    {"distribution": "unsupported"},
    {
        "start_price": "100.009",
        "end_price": "100.001",
    },
])
def test_invalid_request_never_submits(
    offline_agent, overrides
):
    row, orders, submit, fetch, verify = offline_agent

    result = R._execute_ladder(
        request(**overrides)
    )

    assert result.error is not None

    submit.assert_not_called()
    fetch.assert_not_called()


@pytest.mark.parametrize("key", [
    "quote_tick",
    "base_tick",
    "price_precision",
    "size_precision",
])
def test_missing_metadata_never_submits(
    offline_agent, key
):
    row, orders, submit, fetch, verify = offline_agent

    del row[key]

    result = R._execute_ladder(request())

    assert result.error is not None
    assert result.error.code == "LADDER_PREFLIGHT_FAILED"

    submit.assert_not_called()


def test_impossible_notional_never_submits(offline_agent):
    row, orders, submit, fetch, verify = offline_agent

    row["min_notional"] = D("1000")

    result = R._execute_ladder(
        request(total_volume="1")
    )

    assert result.error is not None
    assert result.error.code == "LADDER_PREFLIGHT_FAILED"

    submit.assert_not_called()


def test_single_child_submission(offline_agent):
    row, orders, submit, fetch, verify = offline_agent

    result = R._execute_ladder(
        confirmed_test_request(
            order_count=1,
            total_volume="1",
            distribution="gaussian",
        )
    )

    assert result.error is None
    assert result.ladder.verified

    submit.assert_called_once()

    assert submit.call_args.kwargs[
        "requested_price"
    ] == D("95")

    assert submit.call_args.kwargs[
        "requested_volume"
    ] == D("1")


@pytest.fixture
def native_batch_agent(offline_agent, monkeypatch):
    row, orders, submit, fetch, verify = offline_agent

    monkeypatch.setattr(R, "_combined_env", lambda prefix: {})
    monkeypatch.setattr(R.time, "sleep", lambda seconds: None)

    def fake_post(credentials, path, payload):
        assert path == "/v1/batch-order"
        assert 1 <= len(payload["orders"]) <= 10

        rows = []

        for item in payload["orders"]:
            order_id = len(orders) + 1

            orders.append({
                "order_id": order_id,
                "symbol": item["symbol"],
                "side": item["side"].lower(),
                "price": str(item["order_price"]),
                "quantity": str(item["order_quantity"]),
            })

            rows.append({
                "client_order_id": item["client_order_id"],
                "order_id": order_id,
                "error_message": "none",
            })

        # Correlation must not depend on response ordering.
        return {"success": True, "data": {"rows": rows[::-1]}}

    post = Mock(side_effect=fake_post)
    monkeypatch.setattr(R, "_signed_post", post)

    return post, submit, orders


@pytest.mark.parametrize("count", [2, 10, 11, 50, 100])
def test_native_batch_default(native_batch_agent, count):
    post, submit, orders = native_batch_agent
    frames = []

    req = confirmed_test_request(
        order_count=count,
        total_volume=str(count),
        on_progress=frames.append,
    )
    req.pop("submission_mode")

    result = R._execute_ladder(req)

    assert result.error is None
    assert result.ladder.verified
    assert result.ladder.accepted_child_count == count
    assert post.call_count == (count + 9) // 10
    assert len(set(result.ladder.child_order_ids)) == count
    assert D(result.ladder.submitted_volume) == D(count)
    assert frames[-1]["placed"] == count

    submit.assert_not_called()


def test_native_batch_timeout_never_replayed(native_batch_agent):
    post, submit, orders = native_batch_agent

    post.side_effect = TimeoutError("Offline timeout")

    result = R._execute_ladder(confirmed_test_request(
        order_count=20,
        submission_mode="batch",
    ))

    assert result.error.code == "BATCH_OUTCOME_UNCERTAIN"
    assert result.ladder.uncertain_child_count == 20
    assert result.ladder.not_attempted_child_count == 0
    assert result.ladder.accepted_child_count == 0
    assert post.call_count == 2

    ids = [
        row["client_order_id"]
        for call in post.call_args_list
        for row in call.args[2]["orders"]
    ]

    assert len(ids) == len(set(ids)) == 20
    submit.assert_not_called()


def test_native_batch_partial_rejection(native_batch_agent):
    post, submit, orders = native_batch_agent
    original = post.side_effect

    def partial(credentials, path, payload):
        response = original(credentials, path, payload)
        row = response["data"]["rows"][0]
        row["order_id"] = 0
        row["error_message"] = "Insufficient margin"
        orders.pop()
        return response

    post.side_effect = partial

    result = R._execute_ladder(confirmed_test_request(
        order_count=20,
        submission_mode="batch",
    ))

    assert result.error is not None
    assert result.ladder.accepted_child_count == 18
    assert result.ladder.rejected_child_count == 2
    assert result.ladder.not_attempted_child_count == 0
    assert result.ladder.partial
    assert post.call_count == 2


def test_native_batch_missing_acknowledgement(native_batch_agent):
    post, submit, orders = native_batch_agent
    original = post.side_effect

    def incomplete(*args):
        response = original(*args)
        response["data"]["rows"].pop()
        return response

    post.side_effect = incomplete

    result = R._execute_ladder(confirmed_test_request(
        order_count=20,
        submission_mode="batch",
    ))

    assert result.error.code == "BATCH_OUTCOME_UNCERTAIN"
    assert result.ladder.accepted_child_count == 18
    assert result.ladder.uncertain_child_count == 2
    assert post.call_count == 2
    assert result.ladder.not_attempted_child_count == 0


def test_native_batch_duplicate_exchange_ids(native_batch_agent):
    post, submit, orders = native_batch_agent
    original = post.side_effect

    def duplicate(*args):
        response = original(*args)
        rows = response["data"]["rows"]
        rows[1]["order_id"] = rows[0]["order_id"]
        return response

    post.side_effect = duplicate

    result = R._execute_ladder(confirmed_test_request(
        order_count=20,
        submission_mode="batch",
    ))

    assert result.error is not None
    assert result.ladder.accepted_child_count == 16
    assert result.ladder.uncertain_child_count == 4
    assert post.call_count == 2
    assert result.ladder.not_attempted_child_count == 0


def test_unconfirmed_ladder_never_submits(offline_agent):
    row, orders, submit, fetch, verify = offline_agent

    result = R._execute_ladder(request())

    assert result.error is not None
    submit.assert_not_called()



def test_native_ladder_recovers_immediate_fill(
    native_batch_agent, monkeypatch
):
    post, submit, orders = native_batch_agent
    original = post.side_effect

    filled = {}

    def placement(credentials, path, payload):
        response = original(credentials, path, payload)

        if not filled:
            item = payload["orders"][0]
            cid = item["client_order_id"]

            ack = next(
                r for r in response["data"]["rows"]
                if r["client_order_id"] == cid
            )

            filled.update({
                "order_id": ack["order_id"],
                "client_order_id": cid,
                "symbol": item["symbol"],
                "side": item["side"],
                "type": "LIMIT",
                "price": item["order_price"],
                "quantity": item["order_quantity"],
                "status": "FILLED",
                "reduce_only": False,
            })

        return response

    def open_snapshot(credentials):
        assert post.call_count == 2

        return [
            row for row in orders
            if row["order_id"] != filled["order_id"]
        ]

    def exact_lookup(credentials, path, *args, **kwargs):
        assert post.call_count == 2

        assert path == (
            "/v1/client/order/"
            + filled["client_order_id"]
        )

        return {
            "success": True,
            "data": dict(filled),
        }

    post.side_effect = placement

    monkeypatch.setattr(
        R, "_fetch_open_orders", open_snapshot
    )

    monkeypatch.setattr(
        R, "_private_get", exact_lookup
    )

    result = R._execute_ladder(
        confirmed_test_request(
            order_count=20,
            submission_mode="batch",
        )
    )

    assert result.success
    assert result.ladder.verified
    assert result.ladder.accepted_child_count == 20
    assert result.ladder.uncertain_child_count == 0
    assert result.ladder.not_attempted_child_count == 0
    assert post.call_count == 2
    submit.assert_not_called()
