from decimal import Decimal as D
from unittest.mock import Mock

import pytest
import paths

from plugins.trade.agents import x_azverse_agent as az

CREDENTIALS = {"account": "test"}

INSTRUMENT = {
    "price_increment": "0.01",
    "size_increment": "0.01",
    "minimum_size": "0.01",
    "minimum_notional": "2",
    "max_open_orders": 200,
}



def _central_native_children(
    *, native, side, distribution, order_count,
    total_volume, start_price, end_price, instrument
):
    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
    )

    request = {
        "exchange": "azverse",
        "account": "test",
        "symbol": native,
        "side": side,
        "distribution": distribution,
        "order_count": order_count,
        "total_volume": total_volume,
        "start_price": start_price,
        "end_price": end_price,
    }

    snapshot = az._azverse_ladder_constraint_snapshot(
        native, instrument, {"account": "test"}
    )

    plan = prepare_futures_ladder_plan(
        request, snapshot
    )

    return [
        {
            "symbol": native,
            "orderSide": (
                "BUY" if side == "buy" else "SELL"
            ),
            "orderType": "LIMIT",
            "origQty": az._format_decimal(D(child["size"])),
            "positionSide": (
                "LONG" if side == "buy" else "SHORT"
            ),
            "price": az._format_decimal(D(child["price"])),
            "timeInForce": "GTC",
        }
        for child in plan["children"]
    ]


def _confirmed_azverse_request(request):
    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
    )

    request = dict(
        request,
        operation="ladder",
        exchange="azverse",
        account="test",
    )

    snapshot = az._azverse_ladder_constraint_snapshot(
        "sol_usdt", INSTRUMENT, {"account": "test"}
    )

    request["confirmed_plan"] = (
        prepare_futures_ladder_plan(
            request, snapshot
        )
    )

    return request


def prepare(distribution="uniform", side="buy", count=200):
    start, end = (
        ("50", "49.90") if side == "buy"
        else ("49.90", "50")
    )

    children = _central_native_children(
        native="sol_usdt",
        side=side,
        distribution=distribution,
        order_count=count,
        total_volume=D("1000"),
        start_price=D(start),
        end_price=D(end),
        instrument=INSTRUMENT,
    )

    for index, child in enumerate(children):
        child["clientOrderId"] = az._client_order_id(
            account="test",
            exec_id="offline-test",
            index=index,
            price=child["price"],
            qty=child["origQty"],
        )

    return children


@pytest.fixture(autouse=True)
def network_guard(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("REAL NETWORK FORBIDDEN")

    monkeypatch.setattr(
        az.urllib.request, "urlopen", forbidden
    )


@pytest.fixture
def clock(monkeypatch):
    state = {"now": 100.0}

    def sleep(seconds):
        state["now"] += seconds

    monkeypatch.setattr(
        az.time, "monotonic", lambda: state["now"]
    )
    monkeypatch.setattr(az.time, "sleep", sleep)

    return state


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_sequential_execution(
    monkeypatch, clock, distribution, side
):
    children = prepare(distribution, side)
    submitted = []
    timestamps = []
    rows = {}

    def submit(credentials, method, path, **kwargs):
        assert method == "POST"
        assert path == az.ORDER_CREATE_PATH

        child = dict(kwargs["body"])
        submitted.append(child)
        timestamps.append(clock["now"])

        oid = str(len(submitted))

        rows[oid] = {
            **child,
            "orderId": oid,
            "state": "NEW",
        }

        return oid

    monkeypatch.setattr(az, "_signed_request", submit)

    monkeypatch.setattr(
        az,
        "_get_order_by_id",
        lambda credentials, oid: rows.get(str(oid)),
    )

    reports = az._place_sequential(
        CREDENTIALS, children, "sol_usdt"
    )

    assert len(submitted) == 200
    assert submitted == children
    assert len(reports) == 200

    assert all(
        r["status"] == "accepted" for r in reports
    )

    assert len({
        r["order_id"] for r in reports
    }) == 200

    assert len({
        c["clientOrderId"] for c in submitted
    }) == 200

    assert len({
        c["price"] for c in submitted
    }) == 11

    assert sum(
        D(c["origQty"]) for c in submitted
    ) == D("1000")

    assert all(
        b - a >= 0.499999
        for a, b in zip(timestamps, timestamps[1:])
    )


@pytest.mark.parametrize(
    "failure,expected",
    [
        ("missing_id", "unknown"),
        ("not_visible", "unknown"),
        ("rejected", "rejected"),
        ("cancelled", "unknown"),
        ("unknown_state", "unknown"),
        ("timeout", "unknown"),
    ],
)
def test_stop_after_failure(
    monkeypatch, clock, failure, expected
):
    children = prepare(count=10)
    submitted = []

    def submit(credentials, method, path, **kwargs):
        submitted.append(dict(kwargs["body"]))
        index = len(submitted)

        if index == 3:
            if failure == "missing_id":
                return None

            if failure == "timeout":
                raise TimeoutError("Synthetic timeout")

        return str(index)

    def lookup(credentials, oid):
        if str(oid) == "3":
            if failure == "not_visible":
                return None

            states = {
                "rejected": "REJECTED",
                "cancelled": "CANCELED",
                "unknown_state": "UNRECOGNIZED",
            }

            return {
                "orderId": oid,
                "state": states.get(failure, "NEW"),
            }

        return {"orderId": oid, "state": "NEW"}

    monkeypatch.setattr(az, "_signed_request", submit)
    monkeypatch.setattr(az, "_get_order_by_id", lookup)

    monkeypatch.setattr(
        az, "_fetch_open_orders", lambda credentials: []
    )

    reports = az._place_sequential(
        CREDENTIALS, children, "sol_usdt"
    )

    assert len(submitted) == 3
    assert len(reports) == 10

    assert [r["status"] for r in reports] == (
        ["accepted", "accepted", expected]
        + ["unsubmitted"] * 7
    )


@pytest.mark.parametrize(
    "existing,count,expected",
    [
        (0, 200, None),
        (100, 100, None),
        (1, 200, "MAX_OPEN_ORDERS"),
        (199, 2, "MAX_OPEN_ORDERS"),
        (200, 1, "MAX_OPEN_ORDERS"),
    ],
)
def test_capacity(
    monkeypatch, existing, count, expected
):
    monkeypatch.setattr(
        az,
        "_find_symbol_row",
        lambda native: {"maxOpenOrders": 200},
    )

    monkeypatch.setattr(
        az,
        "_open_count_for_market",
        lambda credentials, native: existing,
    )

    submit = Mock(
        side_effect=AssertionError("Submission forbidden")
    )

    monkeypatch.setattr(az, "_signed_request", submit)

    result = az._preflight_ladder(
        CREDENTIALS,
        native="sol_usdt",
        instrument=INSTRUMENT,
        children=[{} for _ in range(count)],
    )

    assert result == expected
    submit.assert_not_called()


MARKET_ROW = {
    "symbol": "sol_usdt",
    "baseCoin": "SOL",
    "quoteCoin": "USDT",
    "minStepPrice": "0.01",
    "quantityPrecision": 2,
    "pricePrecision": 2,
    "minQty": "0.01",
    "minNotional": "2",
    "maxOpenOrders": 200,
    "maxEntrusts": 100,
}


@pytest.fixture
def workflow(monkeypatch, tmp_path, clock):
    monkeypatch.setattr(
        az, "_lookup_credentials",
        lambda account: CREDENTIALS,
    )

    monkeypatch.setattr(
        az, "_find_symbol_row",
        lambda symbol: dict(MARKET_ROW),
    )

    monkeypatch.setattr(
        az, "_open_count_for_market",
        lambda credentials, native: 0,
    )

    monkeypatch.setattr(
        paths, "installation_root", lambda: tmp_path
    )

    monkeypatch.setattr(
        az, "_LADDER_IN_FLIGHT", {}
    )

    state = {
        "submitted": [],
        "rows": {},
        "journal": None,
        "failure": None,
    }

    def submit(credentials, method, path, **kwargs):
        import json

        assert method == "POST"
        assert path == az.ORDER_CREATE_PATH

        journals = list(
            (tmp_path / "journals" / "azverse").glob("*.json")
        )

        assert len(journals) == 1

        journal = json.loads(journals[0].read_text())
        state["journal"] = journal

        child = dict(kwargs["body"])
        index = len(state["submitted"])

        assert child == journal["children"][index]

        state["submitted"].append(child)

        if state["failure"] == "timeout" and index == 2:
            raise TimeoutError("Synthetic timeout")

        oid = str(index + 1)

        status = (
            "REJECTED"
            if state["failure"] == "rejected" and index == 2
            else "NEW"
        )

        state["rows"][oid] = {
            **child,
            "orderId": oid,
            "state": status,
        }

        return oid

    monkeypatch.setattr(az, "_signed_request", submit)

    monkeypatch.setattr(
        az, "_get_order_by_id",
        lambda credentials, oid: state["rows"].get(str(oid)),
    )

    return state


def ladder_request(
    distribution="uniform",
    side="buy",
    count=200,
    volume="1000",
):
    return {
        "symbol": "SOL",
        "side": side,
        "distribution": distribution,
        "order_count": count,
        "total_volume": volume,
        "start_price": "50" if side == "buy" else "49.90",
        "end_price": "49.90" if side == "buy" else "50",
        "dry_run": False,
    }


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_complete_workflow(workflow, distribution, side):
    request = ladder_request(distribution, side)

    result = az._handle_ladder("test", _confirmed_azverse_request(request))

    assert result.success, result
    ladder = result.ladder

    assert ladder.status == "success"
    assert ladder.verified is True
    assert ladder.partial is False
    assert ladder.distribution == distribution
    assert ladder.side == side

    assert ladder.requested_order_count == 200
    assert ladder.submitted_order_count == 200
    assert ladder.accepted_child_count == 200
    assert ladder.batch_count == 200

    assert D(ladder.requested_volume) == D("1000")
    assert D(ladder.submitted_volume) == D("1000")

    assert len(set(ladder.child_order_ids)) == 200

    children = workflow["submitted"]
    journal = workflow["journal"]

    assert len(children) == 200
    assert journal["children"] == children

    assert journal["client_ids"] == [
        c["clientOrderId"] for c in children
    ]

    assert len(set(journal["client_ids"])) == 200

    expected = prepare(distribution, side)

    for actual, planned in zip(children, expected):
        assert {
            k: v for k, v in actual.items()
            if k != "clientOrderId"
        } == {
            k: v for k, v in planned.items()
            if k != "clientOrderId"
        }

    assert not az._LADDER_IN_FLIGHT


@pytest.mark.parametrize(
    "failure,status,rejected,unknown",
    [
        ("rejected", "partial", 1, 0),
        ("timeout", "unknown", 0, 1),
    ],
)
def test_complete_partial_workflow(
    workflow, failure, status, rejected, unknown
):
    workflow["failure"] = failure

    result = az._handle_ladder(
        "test",
        _confirmed_azverse_request(ladder_request(count=10, volume="100")),
    )

    assert not result.success

    ladder = result.ladder

    assert ladder.status == status
    assert ladder.verified is False
    assert ladder.partial is True

    assert ladder.accepted_child_count == 2
    assert ladder.submitted_order_count == 2
    assert ladder.rejected_child_count == rejected
    assert ladder.uncertain_child_count == unknown
    assert ladder.not_attempted_child_count == 7

    assert len(workflow["submitted"]) == 3
    assert len(workflow["journal"]["children"]) == 10

    accepted_volume = sum(
        D(c["origQty"])
        for c in workflow["submitted"][:2]
    )

    assert D(ladder.submitted_volume) == accepted_volume
    assert not az._LADDER_IN_FLIGHT


def test_capacity_blocks_submission(
    workflow, monkeypatch, tmp_path
):
    monkeypatch.setattr(
        az, "_open_count_for_market",
        lambda credentials, native: 1,
    )

    result = az._handle_ladder(
        "test", ladder_request()
    )

    assert not result.success
    assert not workflow["submitted"]
    assert not list(tmp_path.rglob("*.json"))
    assert not az._LADDER_IN_FLIGHT


def test_impossible_math_blocks_submission(
    workflow, tmp_path
):
    result = az._handle_ladder(
        "test", ladder_request(volume="0.1")
    )

    assert not result.success
    assert not workflow["submitted"]
    assert not list(tmp_path.rglob("*.json"))
    assert not az._LADDER_IN_FLIGHT


def test_journal_failure_blocks_submission(
    workflow, monkeypatch
):
    def fail(record):
        raise OSError("Synthetic journal failure")

    monkeypatch.setattr(az, "_write_journal", fail)

    result = az._handle_ladder(
        "test", ladder_request()
    )

    assert not result.success
    assert not workflow["submitted"]
    assert not az._LADDER_IN_FLIGHT


@pytest.mark.parametrize("count", [2, 20, 21, 100, 200])
def test_native_batch_transport(monkeypatch, clock, count):
    import json

    children = prepare(count=count)
    calls = []
    rows = []
    frames = []

    def submit(credentials, method, path, **kwargs):
        assert method == "POST"
        assert path == az.ORDER_CREATE_BATCH_PATH

        chunk = json.loads(kwargs["body"]["list"])
        assert 1 <= len(chunk) <= 20

        calls.append(chunk)
        response = []

        for child in chunk:
            oid = str(len(rows) + 1)

            row = {
                **child,
                "orderId": oid,
                "state": "NEW",
            }

            rows.append(row)

            response.append({
                "clientOrderId": child["clientOrderId"],
                "orderId": oid,
                "createState": "SUCCESS",
            })

        return {"createOrdersResponse": response[::-1]}

    monkeypatch.setattr(az, "_signed_request", submit)
    monkeypatch.setattr(
        az, "_fetch_open_orders", lambda credentials: list(rows)
    )
    monkeypatch.setattr(
        az, "_fetch_symbol_history", lambda *args: []
    )
    monkeypatch.setattr(
        az, "_get_order_by_id", lambda *args: None
    )

    reports, batches = az._place_native_batches(
        CREDENTIALS,
        children,
        "sol_usdt",
        on_progress=frames.append,
    )

    assert batches == (count + 19) // 20
    assert len(calls) == batches
    assert len(reports) == count
    assert all(r["status"] == "accepted" for r in reports)
    assert len({r["order_id"] for r in reports}) == count
    assert [c for chunk in calls for c in chunk] == children
    assert frames[-1]["placed"] == count


def test_native_batch_timeout_no_replay(monkeypatch, clock):
    children = prepare(count=50)
    submit = Mock(side_effect=TimeoutError("Synthetic timeout"))

    monkeypatch.setattr(az, "_signed_request", submit)
    monkeypatch.setattr(
        az, "_fetch_open_orders", lambda *args: []
    )
    monkeypatch.setattr(
        az, "_fetch_symbol_history", lambda *args: []
    )

    reports, batches = az._place_native_batches(
        CREDENTIALS, children, "sol_usdt"
    )

    import json

    transmitted = [
        child
        for call in submit.call_args_list
        for child in json.loads(
            call.kwargs["body"]["list"]
        )
    ]

    assert transmitted == children

    assert batches == 3
    assert submit.call_count == 3
    assert [r["status"] for r in reports] == (
        ["unknown"] * 50
    )


def test_native_batch_envelope_not_acceptance(monkeypatch, clock):
    children = prepare(count=50)

    submit = Mock(return_value=True)

    monkeypatch.setattr(az, "_signed_request", submit)
    monkeypatch.setattr(
        az, "_fetch_open_orders", lambda *args: []
    )
    monkeypatch.setattr(
        az, "_fetch_symbol_history", lambda *args: []
    )

    reports, batches = az._place_native_batches(
        CREDENTIALS, children, "sol_usdt"
    )

    assert batches == 3
    assert submit.call_count == 3
    assert reports[0]["status"] == "unknown"
    assert all(r["status"] == "unknown" for r in reports)


@pytest.mark.parametrize("failure", [False, True])
def test_native_batch_complete_workflow(
    workflow, monkeypatch, tmp_path, failure
):
    import json

    calls = []
    rows = []
    frames = []

    def submit(credentials, method, path, **kwargs):
        assert method == "POST"
        assert path == az.ORDER_CREATE_BATCH_PATH

        chunk = json.loads(kwargs["body"]["list"])
        calls.append(chunk)

        journals = list(
            (tmp_path / "journals" / "azverse").glob("*.json")
        )

        assert len(journals) == 1

        journal = json.loads(journals[0].read_text())
        start = (len(calls) - 1) * 20

        assert chunk == journal["children"][
            start:start + len(chunk)
        ]

        if failure and len(calls) == 2:
            raise TimeoutError("Synthetic batch timeout")

        response = []

        for child in chunk:
            oid = str(len(rows) + 1)

            rows.append({
                **child,
                "orderId": oid,
                "state": "NEW",
            })

            response.append({
                "clientOrderId": child["clientOrderId"],
                "orderId": oid,
                "createState": "SUCCESS",
            })

        return {"createOrdersResponse": response[::-1]}

    monkeypatch.setattr(az, "_signed_request", submit)

    def final_open_orders(*args):
        assert len(calls) in {0, 3}
        return list(rows)

    def final_history(*args):
        assert len(calls) in {0, 3}
        return []

    monkeypatch.setattr(
        az, "_fetch_open_orders", final_open_orders
    )

    monkeypatch.setattr(
        az, "_fetch_symbol_history", final_history
    )

    detail = Mock(return_value=None)

    monkeypatch.setattr(az, "_get_order_by_id", detail)

    request = ladder_request(count=50, volume="1000")

    request.update(
        submission_mode="batch",
        on_progress=frames.append,
    )

    result = az._handle_ladder("test", _confirmed_azverse_request(request))
    ladder = result.ladder

    assert ladder is not None, result

    if failure:
        assert not result.success
        assert ladder.accepted_child_count == 30
        assert ladder.uncertain_child_count == 20
        assert ladder.exchange_reason
        assert "Synthetic batch timeout" in ladder.exchange_reason

        assert ladder.not_attempted_child_count == 0
        assert ladder.batch_count == 3
        assert len(calls) == 3
        assert not ladder.verified
    else:
        assert result.success, result
        assert ladder.verified
        assert ladder.accepted_child_count == 50
        assert ladder.batch_count == 3
        assert len(calls) == 3
        assert D(ladder.submitted_volume) == D("1000")

    assert max(
        frame["placed"] for frame in frames
        if frame["status"] == "submitting"
    ) == 50

    sent_ids = [
        child["clientOrderId"]
        for chunk in calls
        for child in chunk
    ]

    assert len(sent_ids) == len(set(sent_ids)) == 50

    detail.assert_not_called()

    assert not az._LADDER_IN_FLIGHT
