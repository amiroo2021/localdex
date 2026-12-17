"""Actual Spot adapter ladder response integration.

No real exchange transport, credentials or durable storage.
"""

from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import webtrade as W

from plugins.trade.agents import (
    x_hyperliquid_spot_agent as HL,
    x_mexc_spot_agent as MEXC,
)


@pytest.fixture(params=[HL, MEXC], ids=["hyperliquid", "mexc"])
def venue(request, monkeypatch, tmp_path):

    module = request.param

    account = "TEST"

    execution_id = "a" * module._LADDER_EXEC_ID_HEX_LEN

    symbol = (
        "UBTCUSDC" if module is HL else "BTCUSDT"
    )

    instrument = {
        "symbol": symbol,
        "base": "UBTC" if module is HL else "BTC",
        "quote": "USDC" if module is HL else "USDT",
        "coin": "@107",
        "asset_id": 10107,
        "size_step": "0.001",
        "price_tick": "0.1",
        "min_qty": "0.001",
        "min_notional": "5",
    }

    children = [
        {
            "instrument": dict(instrument),
            "symbol": symbol,
            "side": "BUY",
            "quantity": "0.01",
            "price": str(40000 - index * 100),
            "client_order_id": "upstream-placeholder",
        }
        for index in range(5)
    ]

    ladder_request = {
        "operation": "ladder",
        "exchange": module.name,
        "account": account,
        "instrument": instrument,
        "children": children,
        "distribution": "uniform",
        "execution_id": execution_id,
        "dry_run": False,
    }

    persisted = {}
    events = []

    def persist(path, record):
        events.append(
            ("persist", record["submission_state"])
        )
        persisted.clear()
        persisted.update(deepcopy(record))

    monkeypatch.setattr(
        module,
        "_ladder_record_path",
        lambda *args: tmp_path / "execution.json",
    )

    monkeypatch.setattr(
        module,
        "_ladder_persist_atomic",
        persist,
    )

    monkeypatch.setattr(
        module,
        "_ladder_load_record",
        lambda *args: deepcopy(persisted) or None,
    )

    # Child validation is separately qualified.
    # These tests focus on submission accounting.
    monkeypatch.setattr(
        module,
        "_ladder_validate_child",
        lambda *args, **kwargs: None,
    )

    # Force deterministic batches of 3 + 2.
    monkeypatch.setattr(
        module,
        "_ladder_plan_batches",
        lambda rows: [rows[:3], rows[3:]],
    )

    if module is HL:

        monkeypatch.setattr(
            module,
            "_lookup_credentials",
            lambda account: (
                "synthetic-wallet",
                "synthetic-secret",
            ),
        )

        monkeypatch.setattr(
            module,
            "_market",
            lambda *args: dict(instrument),
        )

        monkeypatch.setattr(
            module,
            "_fetch_spot_balances",
            lambda *args: [],
        )

        monkeypatch.setattr(
            module,
            "_available",
            lambda *args: Decimal("1000000"),
        )

        monkeypatch.setattr(
            module,
            "_build_exchange_client",
            lambda *args: (
                object(),
                "synthetic-wallet",
                "synthetic-secret",
            ),
        )

        transport_name = "_submit_batch"

    else:

        monkeypatch.setattr(
            module,
            "_lookup_credentials",
            lambda account: {
                "account": account,
                "api_key": "synthetic-key",
                "api_secret": "synthetic-secret",
            },
        )

        monkeypatch.setattr(
            module,
            "_balance",
            lambda *args: SimpleNamespace(
                success=True,
                data={
                    "assets": [
                        {
                            "asset": "USDT",
                            "free": "1000000",
                        }
                    ]
                },
            ),
        )

        def signed_read(credentials, method, path, params):

            assert method == "GET"
            assert path == "/api/v3/openOrders"

            return []

        monkeypatch.setattr(
            module,
            "_signed_request",
            signed_read,
        )

        transport_name = "_submit_batch_orders"

    return SimpleNamespace(
        module=module,
        account=account,
        execution_id=execution_id,
        request=ladder_request,
        persisted=persisted,
        events=events,
        transport_name=transport_name,
    )


def install_transport(venue, monkeypatch, scenario):

    submitted_ids = []
    calls = []

    def submit(*args):

        module = venue.module

        rows = args[1]

        assert venue.persisted
        assert venue.events[0] == (
            "persist", "PREPARED"
        )

        venue.events.append(("submit", len(rows)))

        batch_index = len(calls)

        calls.append(deepcopy(rows))

        if module is HL:
            ids = [
                row["client_order_id"]
                for row in rows
            ]
        else:
            ids = [
                row["newClientOrderId"]
                for row in rows
            ]

        assert len(set(ids)) == len(ids)
        assert not set(ids).intersection(submitted_ids)

        submitted_ids.extend(ids)

        if scenario == "timeout" and batch_index == 0:

            if module is HL:

                return {
                    "kind": "AMBIGUOUS_TIMEOUT",
                    "error_code": "TIMEOUT",
                    "message": "Synthetic timeout",
                }

            return SimpleNamespace(
                kind="AMBIGUOUS_TIMEOUT",
                http_status=None,
                mexc_code=None,
                mexc_message="Synthetic timeout",
                payload=None,
            )

        statuses = []

        for index, cid in enumerate(ids):

            oid = str(
                1000 + batch_index * 100 + index
            )

            if module is HL:
                statuses.append(
                    {"resting": {"oid": int(oid)}}
                )
            else:
                statuses.append({
                    "orderId": oid,
                    "clientOrderId": cid,
                    "code": 0,
                })

        if scenario == "rejected_child" and batch_index == 0:

            if module is HL:
                statuses[1] = {
                    "error": "Synthetic rejection"
                }
            else:
                statuses[1] = {
                    "code": 30002,
                    "msg": "Synthetic rejection",
                }

        if scenario == "missing_child" and batch_index == 0:

            statuses = statuses[:-1]

        if module is HL:
            return {
                "kind": "OK",
                "statuses": statuses,
            }

        return SimpleNamespace(
            kind="OK",
            http_status=200,
            mexc_code=None,
            mexc_message=None,
            payload=statuses,
        )

    transport = Mock(side_effect=submit)

    monkeypatch.setattr(
        venue.module,
        venue.transport_name,
        transport,
    )

    return transport, submitted_ids, calls


@pytest.mark.parametrize(
    "scenario",
    [
        "complete",
        "rejected_child",
        "missing_child",
        "timeout",
    ],
)
def test_actual_adapter_submission(
    venue, monkeypatch, scenario
):

    transport, submitted_ids, calls = install_transport(
        venue, monkeypatch, scenario
    )

    response = venue.module._ladder(
        venue.account,
        deepcopy(venue.request),
    )

    assert response.success is True
    assert response.operation == "ladder"
    assert response.exchange == venue.module.name
    assert response.account == venue.account

    result = response.ladder

    assert result is not None

    assert response.data["execution_id"] == (
        venue.execution_id
    )

    assert venue.persisted["execution_id"] == (
        venue.execution_id
    )

    counts = W.spot_ladder_submission_counts(
        response,
        result,
        venue.execution_id,
        5,
    )

    outcome = W.spot_ladder_submission_outcome(
        response,
        result,
        venue.execution_id,
        5,
    )

    if scenario == "complete":

        expected = (5, 0, 0, 0)
        expected_outcome = "verified"
        expected_calls = 2

    elif scenario == "timeout":

        expected = (0, 0, 3, 2)
        expected_outcome = "uncertain"
        expected_calls = 1

    elif scenario == "rejected_child":

        expected = (
            (2, 1, 0, 2)
            if venue.module is HL
            else (4, 1, 0, 0)
        )

        expected_outcome = "partial"

        expected_calls = (
            1 if venue.module is HL else 2
        )

    else:

        expected = (
            (2, 0, 1, 2)
            if venue.module is HL
            else (4, 0, 1, 0)
        )

        expected_outcome = "uncertain"

        expected_calls = (
            1 if venue.module is HL else 2
        )

    assert tuple(
        counts[key]
        for key in (
            "accepted",
            "rejected",
            "unknown",
            "not_attempted",
        )
    ) == expected

    assert outcome == expected_outcome

    assert transport.call_count == expected_calls

    assert len(calls) == expected_calls

    assert len(submitted_ids) == (
        5 - expected[3]
    )

    durable_children = venue.persisted["children"]

    assert len(durable_children) == 5

    durable_ids = [
        child["client_order_id"]
        for child in durable_children
    ]

    assert len(set(durable_ids)) == 5

    assert submitted_ids == (
        durable_ids[:len(submitted_ids)]
    )

    assert all(
        cid != "upstream-placeholder"
        for cid in durable_ids
    )

    durable_states = [
        child["submission_classification"]
        for child in durable_children
    ]

    assert tuple(
        durable_states.count(state)
        for state in (
            "ACCEPTED",
            "REJECTED",
            "UNKNOWN",
            "NOT_ATTEMPTED",
        )
    ) == expected

    display = W.spot_ladder_display_result(
        response,
        result,
        venue.execution_id,
        5,
    )

    assert display.accepted_child_count == expected[0]
    assert display.rejected_child_count == expected[1]
    assert display.uncertain_child_count == expected[2]
    assert display.not_attempted_child_count == expected[3]


def test_actual_adapter_execution_id_mismatch(
    venue, monkeypatch
):

    transport, _, _ = install_transport(
        venue, monkeypatch, "complete"
    )

    response = venue.module._ladder(
        venue.account,
        deepcopy(venue.request),
    )

    assert response.success is True

    wrong_id = "b" * (
        venue.module._LADDER_EXEC_ID_HEX_LEN
    )

    assert W.spot_ladder_submission_outcome(
        response,
        response.ladder,
        wrong_id,
        5,
    ) == "uncertain"

    display = W.spot_ladder_display_result(
        response,
        response.ladder,
        wrong_id,
        5,
    )

    assert display.accepted_child_count is None
    assert display.uncertain_child_count is None

    assert transport.call_count == 2


@pytest.mark.parametrize(
    "scenario",
    [
        "complete",
        "rejected_child",
        "missing_child",
        "timeout",
    ],
)
def test_webtrade_confirm_actual_adapter(
    venue, monkeypatch, scenario
):

    transport, submitted_ids, calls = install_transport(
        venue, monkeypatch, scenario
    )

    request = {
        "operation": "spot_ladder",
        "exchange": venue.module.name,
        "account": venue.account,
        "chain": "",
        "symbol": venue.request["children"][0]["symbol"],
        "side": "BUY",
        "distribution": "uniform",
        "start_price": "40000",
        "end_price": "39600",
        "total_amount": "1990",
        "order_count": "5",
    }

    instrument = venue.request["instrument"]

    preview = {
        "instrument": deepcopy(instrument),
        "children": [
            {
                "size": child["quantity"],
                "price": child["price"],
            }
            for child in venue.request["children"]
        ],
        "base": instrument["base"],
        "quote": instrument["quote"],
        "required_asset": instrument["quote"],
        "required": "1990",
        "available": "1000000",
        "unused_amount": "0",
        "total_size": "0.05",
        "total_notional": "1990",
        "vwap": "39800",
    }

    stored = {
        "operation": "spot_ladder",
        "_web_spot_ladder_request": deepcopy(request),
        "_web_spot_ladder_preview": deepcopy(preview),
    }

    monkeypatch.setattr(
        W,
        "prepare_spot_ladder",
        lambda desk, form: (
            deepcopy(request),
            deepcopy(preview),
        ),
    )

    monkeypatch.setattr(
        W,
        "spot_ladder_execution_id",
        lambda exchange: venue.execution_id,
    )

    def execute(live):

        assert live["operation"] == "ladder"
        assert live["exchange"] == venue.module.name
        assert live["account"] == venue.account
        assert live["dry_run"] is False

        assert live["execution_id"] == venue.execution_id

        assert live["instrument"] == instrument

        assert len(live["children"]) == 5

        assert [
            (
                Decimal(str(child["price"])),
                Decimal(str(child["quantity"])),
            )
            for child in live["children"]
        ] == [
            (
                Decimal(str(child["price"])),
                Decimal(str(child["size"])),
            )
            for child in preview["children"]
        ]

        assert all(
            child["instrument"] == instrument
            for child in live["children"]
        )

        return venue.module._ladder(
            venue.account,
            live,
        )

    desk = Mock()
    desk.execute.side_effect = execute

    if venue.module is HL:
        desk.capabilities.return_value = [
            "new_order",
            "resolve_instrument",
            "balance",
            "ladder",
        ]

        resolve = Mock(
            return_value=deepcopy(instrument)
        )

        monkeypatch.setattr(
            W, "resolve_spot_instrument", resolve
        )

        balance_read = Mock(
            return_value=SimpleNamespace(
                success=True,
                operation="balance",
                exchange=venue.module.name,
                account=venue.account,
                data={
                    "assets": [{
                        "asset": instrument["quote"],
                        "free": "1000000",
                    }]
                },
            )
        )

        monkeypatch.setattr(
            W, "spot_checked_read", balance_read
        )

        planner = Mock(
            side_effect=AssertionError(
                "Confirmed Hyperliquid ladder "
                "must not be recalculated"
            )
        )

        monkeypatch.setattr(
            W, "prepare_spot_ladder", planner
        )

    outcome, result, execution_id = (
        W.execute_confirmed_spot_ladder(
            desk,
            stored,
        )
    )

    desk.execute.assert_called_once()

    if venue.module is HL:
        planner.assert_not_called()
        resolve.assert_called_once()
        balance_read.assert_called_once()

        assert (
            balance_read.call_args.args[1]["operation"]
            == "balance"
        )

    assert execution_id == venue.execution_id
    assert result is not None

    if scenario == "complete":

        assert outcome == "verified"

        assert result.accepted_child_count == 5
        assert result.uncertain_child_count == 0

    elif scenario == "rejected_child":

        assert outcome == "partial"

        assert result.rejected_child_count == 1

        assert result.accepted_child_count == (
            2 if venue.module is HL else 4
        )

    elif scenario == "missing_child":

        assert outcome == "uncertain"

        assert result.uncertain_child_count == 1

    else:

        assert outcome == "uncertain"

        assert result.accepted_child_count == 0
        assert result.uncertain_child_count == 3
        assert result.not_attempted_child_count == 2

        transport.assert_called_once()

    session = SimpleNamespace(
        authenticated=True,
        csrf="synthetic-csrf",
        expires=999999999,
    )

    html = W.spot_ladder_result(
        session,
        stored,
        outcome,
        result,
        execution_id,
    )

    assert isinstance(html, str)

    assert execution_id in html

    rendered = html.lower()

    assert "accepted" in rendered
    assert "rejected" in rendered

    assert (
        "uncertain" in rendered
        or "unknown" in rendered
    )

    assert "not attempted" in rendered

    if outcome == "uncertain":

        assert (
            "uncertain" in rendered
            or "unknown" in rendered
        )

        assert (
            "retry" in rendered
            or "resubmit" in rendered
            or "reconcile" in rendered
        )

    # Rendering must not trigger another submission.
    desk.execute.assert_called_once()


@pytest.mark.parametrize(
    "scenario",
    ["changed_constraints", "insufficient_balance"],
)
def test_confirmed_hyperliquid_spot_rejects_changes(
    venue, monkeypatch, scenario
):
    if venue.module is not HL:
        pytest.skip("Hyperliquid-specific confirmation")

    instrument = deepcopy(venue.request["instrument"])

    request = {
        "operation": "spot_ladder",
        "exchange": venue.module.name,
        "account": venue.account,
        "chain": "",
        "symbol": instrument["symbol"],
        "side": "BUY",
        "distribution": "uniform",
        "start_price": "40000",
        "end_price": "39600",
        "total_amount": "1990",
        "order_count": "5",
    }

    preview = {
        "instrument": deepcopy(instrument),
        "children": [
            {
                "price": child["price"],
                "size": child["quantity"],
            }
            for child in venue.request["children"]
        ],
        "base": instrument["base"],
        "quote": instrument["quote"],
        "required_asset": instrument["quote"],
        "required": "1990",
        "available": "1000000",
        "unused_amount": "0",
        "total_size": "0.05",
        "total_notional": "1990",
        "vwap": "39800",
    }

    stored = {
        "operation": "spot_ladder",
        "_web_spot_ladder_request": deepcopy(request),
        "_web_spot_ladder_preview": deepcopy(preview),
    }

    fresh = deepcopy(instrument)

    if scenario == "changed_constraints":
        fresh["price_tick"] = "1"

    desk = Mock()

    desk.capabilities.return_value = [
        "new_order",
        "resolve_instrument",
        "balance",
        "ladder",
    ]

    monkeypatch.setattr(
        W,
        "resolve_spot_instrument",
        Mock(return_value=fresh),
    )

    monkeypatch.setattr(
        W,
        "spot_checked_read",
        Mock(return_value=SimpleNamespace(
            success=True,
            operation="balance",
            exchange=venue.module.name,
            account=venue.account,
            data={
                "assets": [{
                    "asset": instrument["quote"],
                    "free": "1",
                }]
            },
        )),
    )

    planner = Mock(
        side_effect=AssertionError(
            "Confirmation must not recalculate"
        )
    )

    monkeypatch.setattr(
        W, "prepare_spot_ladder", planner
    )

    W.execute_confirmed_spot_ladder(desk, stored)

    desk.execute.assert_not_called()
    planner.assert_not_called()
