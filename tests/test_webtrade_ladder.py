from confirmed_ladder_helper import (
    install_mt5_test_planner,
    mt5_test_execution_rejection,
)
"""WebTrade ladder frontend qualification."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import webtrade as W


@pytest.fixture
def session():
    return SimpleNamespace(
        csrf="synthetic-csrf",
        authenticated=True,
    )


@pytest.fixture
def selection():
    return {
        "exchange": "example",
        "account": "account1",
        "chain": "",
    }


@pytest.fixture
def desk():
    d = Mock()

    d.list_exchanges.return_value = ["example"]
    d.list_accounts.return_value = ["account1"]
    d.capabilities.return_value = [
        "ladder", "resolve_instrument",
    ]

    d.ladder_max_orders_per_instrument.return_value = 200

    d.execute.return_value = SimpleNamespace(
        operation="resolve_instrument",
        exchange="example",
        account="account1",
        success=True,
        instrument={
            "symbol": "BTCUSD",
            "price_increment": "0.1",
            "size_increment": "0.001",
        },
        data={},
    )

    return d


def test_ladder_selector(session, selection):
    body = W.instrument_selection(
        session, selection, flow="ladder"
    )

    assert "/futures/ladder-resolve" in body
    assert "<h3>Ladder</h3>" in body

    for symbol in ("BTC", "ETH", "SOL", "HYPE"):
        assert f'value="{symbol}"' in body


def test_new_order_selector_unchanged(session, selection):
    body = W.instrument_selection(session, selection)

    assert "/futures/resolve" in body
    assert "/futures/ladder-resolve" not in body
    assert "<h3>New Order</h3>" in body


def test_ladder_only_agent_resolves(desk, selection):
    status, response = W.resolve_futures_instrument(
        desk, selection, "BTC", flow="ladder"
    )

    assert status == 200
    assert response.success

    desk.execute.assert_called_once_with({
        "operation": "resolve_instrument",
        "exchange": "example",
        "account": "account1",
        "symbol": "BTC",
    })


def test_ladder_capability_required(desk, selection):
    desk.capabilities.return_value = ["new_order"]

    status, response = W.resolve_futures_instrument(
        desk, selection, "BTC", flow="ladder"
    )

    assert status == 404
    assert response is None
    desk.execute.assert_not_called()


def test_new_order_not_enabled_for_ladder_only_agent(
    desk, selection
):
    status, response = W.resolve_futures_instrument(
        desk, selection, "BTC"
    )

    assert status == 404
    assert response is None
    desk.execute.assert_not_called()


def test_ladder_entry_form(session, desk, selection):
    body = W.ladder_entry_form(
        session, desk, selection,
        {"symbol": "BTCUSD"},
    )

    for name in (
        "csrf", "exchange", "account", "chain",
        "symbol", "side", "start_price", "end_price",
        "total_volume", "order_count", "distribution",
    ):
        assert f'name="{name}"' in body

    for label in (
        "Uniform", "Half Gaussian", "Full Gaussian",
        "BUY / LONG", "SELL / SHORT",
    ):
        assert label in body

    assert "200" in body
    assert 'type="submit">Review Ladder' in body
    desk.execute.assert_not_called()


def test_ladder_resolution_page(session, desk, selection):
    status, body = W.instrument_resolution_page(
        session, desk, selection, "BTC", flow="ladder"
    )

    assert status == 200
    assert "BTCUSD" in body
    assert "/futures/ladder-preview" in body
    assert "/futures/order-preview" not in body

    assert desk.execute.call_count == 1


def test_ladder_candidates(session, desk, selection):
    desk.execute.return_value.instrument = {
        "candidates": [
            {"symbol": "BTCUSD"},
            {"symbol": "BTCUSDT"},
        ],
    }

    status, body = W.instrument_resolution_page(
        session, desk, selection, "BTC", flow="ladder"
    )

    assert status == 200
    assert "Matching instruments" in body
    assert "/futures/ladder-resolve" in body
    assert "/futures/ladder-preview" not in body


def test_ladder_menu_enabled(session, desk):
    status, body = W.discovery_page(
        session, "/futures", desk,
        "exchange=example&account=account1&chain=",
    )

    assert status == 200
    assert "operation=ladder" in body
    desk.execute.assert_not_called()


def test_ladder_menu_opens_selector(session, desk):
    status, body = W.discovery_page(
        session, "/futures", desk,
        "exchange=example&account=account1"
        "&chain=&operation=ladder",
    )

    assert status == 200
    assert "/futures/ladder-resolve" in body
    desk.execute.assert_not_called()


def test_unsupported_ladder_menu(session, desk):
    desk.capabilities.return_value = ["balance"]

    status, body = W.discovery_page(
        session, "/futures", desk,
        "exchange=example&account=account1"
        "&chain=&operation=ladder",
    )

    assert status == 404
    desk.execute.assert_not_called()


def test_mt5_volume_label(session, desk, selection):
    selection["exchange"] = "mt5"

    body = W.ladder_entry_form(
        session, desk, selection,
        {"symbol": "BTCUSD"},
    )

    assert "underlying asset quantity, not lots" in body
    desk.execute.assert_not_called()


def test_unknown_order_limit(session, desk, selection):
    desk.ladder_max_orders_per_instrument.return_value = None

    body = W.ladder_entry_form(
        session, desk, selection,
        {"symbol": "BTCUSD"},
    )

    assert "Unknown" in body


def test_ladder_form_missing_instrument(
    session, desk, selection
):
    body = W.ladder_entry_form(
        session, desk, selection, {}
    )

    assert "Instrument unavailable" in body
    assert "<form" not in body
    desk.execute.assert_not_called()


def ladder_form(selection, **changes):
    form = {
        **selection,
        "csrf": "synthetic-csrf",
        "symbol": "BTCUSD",
        "side": "buy",
        "start_price": "46500",
        "end_price": "38000",
        "total_volume": "10",
        "order_count": "10",
        "distribution": "uniform",
    }

    form.update(changes)

    return form


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_shared_ladder_preview(
    desk, selection, distribution, side
):
    from decimal import Decimal

    request, preview = W.prepare_futures_ladder(
        desk,
        ladder_form(
            selection,
            distribution=distribution,
            side=side,
        ),
    )

    children = preview["children"]

    assert len(children) == 10
    assert request["distribution"] == distribution
    assert request["side"] == side
    assert request["operation"] == "ladder"
    assert "dry_run" not in request

    prices = [
        Decimal(c["price"]) for c in children
    ]

    sizes = [
        Decimal(c["size"]) for c in children
    ]

    assert prices[0] == Decimal("46500")
    assert prices[-1] == Decimal("38000")
    assert all(p > 0 for p in prices)
    assert all(q > 0 for q in sizes)
    assert sum(sizes) == Decimal("10")

    if distribution == "uniform":
        assert len(set(sizes)) == 1

    elif distribution == "half_gaussian":
        assert sizes == sorted(sizes)
        assert sizes[0] < sizes[-1]

    else:
        assert sizes[4] > sizes[0]
        assert sizes[5] > sizes[-1]

    assert desk.execute.call_count == 1
    assert (
        desk.execute.call_args.args[0]["operation"]
        == "resolve_instrument"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"side": "invalid"},
        {"distribution": "custom"},
        {"order_count": "0"},
        {"order_count": "1001"},
        {"order_count": "1.5"},
        {"start_price": "0"},
        {"end_price": "-1"},
        {"total_volume": "NaN"},
        {"total_volume": "0"},
    ],
)
def test_invalid_ladder_inputs(
    desk, selection, changes
):
    with pytest.raises(ValueError):
        W.prepare_futures_ladder(
            desk, ladder_form(selection, **changes)
        )

    desk.execute.assert_not_called()


def test_ladder_preview_missing_increment(
    desk, selection
):
    desk.execute.return_value.instrument.pop(
        "size_increment"
    )

    with pytest.raises(ValueError):
        W.prepare_futures_ladder(
            desk, ladder_form(selection)
        )


def test_ladder_preview_missing_tick(
    desk, selection
):
    desk.execute.return_value.instrument.pop(
        "price_increment"
    )

    with pytest.raises(ValueError):
        W.prepare_futures_ladder(
            desk, ladder_form(selection)
        )


def test_ladder_preview_changed_instrument(
    desk, selection
):
    desk.execute.return_value.instrument["symbol"] = "ETHUSD"

    with pytest.raises(ValueError):
        W.prepare_futures_ladder(
            desk, ladder_form(selection)
        )


def test_ladder_preview_mt5_units(desk, selection):
    from decimal import Decimal

    selection["exchange"] = "mt5"

    desk.list_exchanges.return_value = ["mt5"]
    desk.execute.return_value.exchange = "mt5"

    desk.execute.return_value.instrument.update({
        "contract_size": "100",
        "volume_step": "0.01",
        "volume_min": "0.01",
        "volume_max": "100",
    })

    install_mt5_test_planner(
        desk, desk.execute.return_value.instrument
    )

    request, preview = W.prepare_futures_ladder(
        desk,
        ladder_form(selection, total_volume="100"),
    )

    assert preview["is_mt5"] is True
    assert request["total_volume"] == "100"

    assert Decimal(
        preview["native_volume"]
    ) == Decimal("1")

    assert Decimal(
        preview["allocated_volume"]
    ) == Decimal("100")

    assert all(
        Decimal(c["size"])
        == Decimal(c["native_size"]) * 100
        for c in preview["children"]
    )


def test_ladder_review_chart(
    session, desk, selection
):
    request, preview = W.prepare_futures_ladder(
        desk, ladder_form(selection)
    )

    body = W.futures_ladder_review(
        session, request, preview
    )

    assert "Review Ladder" in body
    assert "<svg" in body
    assert body.count("<rect ") == 10
    assert "Estimated VWAP" in body
    assert "Estimated notional" in body
    assert "Estimated child orders" in body
    assert "No orders have been submitted" in body
    assert "disabled>Confirm Live Ladder" in body
    assert "/futures/ladder-confirm" not in body


def test_ladder_preview_cap_warning(
    session, desk, selection
):
    desk.ladder_max_orders_per_instrument.return_value = 5

    request, preview = W.prepare_futures_ladder(
        desk, ladder_form(selection)
    )

    body = W.futures_ladder_review(
        session, request, preview
    )

    assert "exceeds the advertised" in body


def test_ladder_preview_ascending_prices(
    desk, selection
):
    from decimal import Decimal

    request, preview = W.prepare_futures_ladder(
        desk,
        ladder_form(
            selection,
            side="sell",
            start_price="60000",
            end_price="70000",
        ),
    )

    prices = [
        Decimal(c["price"])
        for c in preview["children"]
    ]

    assert prices == sorted(prices)
    assert prices[0] == Decimal("60000")
    assert prices[-1] == Decimal("70000")


def test_ladder_preview_minimum_quantity(
    desk, selection
):
    desk.execute.return_value.instrument[
        "minimum_size"
    ] = "2"

    with pytest.raises(ValueError):
        W.prepare_futures_ladder(
            desk, ladder_form(selection)
        )


def test_ladder_preview_maximum_quantity(
    desk, selection
):
    desk.execute.return_value.instrument[
        "maximum_size"
    ] = "0.5"

    with pytest.raises(ValueError):
        W.prepare_futures_ladder(
            desk, ladder_form(selection)
        )


def test_ladder_preview_totals(desk, selection):
    from decimal import Decimal

    request, preview = W.prepare_futures_ladder(
        desk, ladder_form(selection)
    )

    allocated = sum(
        Decimal(c["size"])
        for c in preview["children"]
    )

    notional = sum(
        Decimal(c["price"]) * Decimal(c["size"])
        for c in preview["children"]
    )

    assert Decimal(
        preview["allocated_volume"]
    ) == allocated

    assert Decimal(
        preview["estimated_notional"]
    ) == notional

    assert Decimal(
        preview["vwap"]
    ) == notional / allocated


def reviewed_ladder(desk, selection, **changes):
    request, preview = W.prepare_futures_ladder(
        desk, ladder_form(selection, **changes)
    )

    stored = dict(request)
    stored["_web_ladder_preview"] = preview

    return stored


def synthetic_ladder_response(**changes):
    result = {
        "status": "success",
        "verified": True,
        "requested_order_count": 10,
        "submitted_order_count": 10,
        "accepted_child_count": 10,
        "rejected_child_count": 0,
        "uncertain_child_count": 0,
        "not_attempted_child_count": 0,
        "submitted_volume": "10",
        "partial": False,
    }

    result.update(changes)

    return SimpleNamespace(
        operation="ladder",
        exchange="example",
        account="account1",
        success=True,
        ladder=SimpleNamespace(**result),
    )


def install_ladder_response(desk, response):
    resolution = desk.execute.return_value

    def execute(request):
        if request["operation"] == "resolve_instrument":
            return resolution

        if request["operation"] == "ladder":
            if isinstance(response, Exception):
                raise response
            return response

        raise AssertionError("Unexpected operation")

    desk.execute.side_effect = execute


def ladder_writes(desk):
    return [
        call.args[0]
        for call in desk.execute.call_args_list
        if call.args[0]["operation"] == "ladder"
    ]


def test_live_ladder_confirmation_form(
    session, desk, selection
):
    request, preview = W.prepare_futures_ladder(
        desk, ladder_form(selection)
    )

    body = W.futures_ladder_review(
        session, request, preview, "synthetic-confirmation"
    )

    assert "/futures/ladder-confirm" in body
    assert 'value="synthetic-confirmation"' in body
    assert "Confirmation submits real limit orders" in body
    assert "disabled>Confirm Live Ladder" not in body
    assert ladder_writes(desk) == []


def test_live_ladder_execution_contract(desk, selection):
    stored = reviewed_ladder(desk, selection)

    install_ladder_response(
        desk, synthetic_ladder_response()
    )

    outcome, response = W.execute_confirmed_futures_ladder(
        desk, stored
    )

    assert outcome == "verified"

    writes = ladder_writes(desk)

    assert len(writes) == 1

    live = writes[0]

    assert live["dry_run"] is False
    assert live["operation"] == "ladder"
    assert live["exchange"] == "example"
    assert live["account"] == "account1"
    assert live["symbol"] == "BTCUSD"
    assert live["side"] == "buy"
    assert live["distribution"] == "uniform"
    assert live["order_count"] == "10"
    assert live["total_volume"] == "10"
    assert live["start_price"] == "46500"
    assert live["end_price"] == "38000"

    assert len(live["execution_id"]) == 32

    assert set(live) == {
        "operation", "exchange", "account", "symbol",
        "side", "distribution", "order_count",
        "total_volume", "start_price", "end_price",
        "execution_id", "dry_run",
    }


def test_ladder_confirmation_changed_preview(
    desk, selection
):
    stored = reviewed_ladder(desk, selection)

    desk.execute.return_value.instrument[
        "price_increment"
    ] = "100"

    outcome, response = W.execute_confirmed_futures_ladder(
        desk, stored
    )

    assert outcome == "changed"
    assert response is None
    assert ladder_writes(desk) == []


def test_ladder_confirmation_lost_capability(
    desk, selection
):
    stored = reviewed_ladder(desk, selection)

    desk.capabilities.return_value = ["balance"]

    outcome, response = W.execute_confirmed_futures_ladder(
        desk, stored
    )

    assert outcome == "unavailable"
    assert ladder_writes(desk) == []


def test_ladder_confirmation_missing_preview(
    desk, selection
):
    request, preview = W.prepare_futures_ladder(
        desk, ladder_form(selection)
    )

    outcome, response = W.execute_confirmed_futures_ladder(
        desk, request
    )

    assert outcome == "unavailable"
    assert ladder_writes(desk) == []


def test_ladder_confirmation_wrong_operation(
    desk, selection
):
    outcome, response = W.execute_confirmed_futures_ladder(
        desk, {"operation": "new_order"}
    )

    assert outcome == "wrong_type"
    desk.execute.assert_not_called()


def test_ladder_confirmation_mt5_live(
    session, desk, selection
):
    from decimal import Decimal

    selection["exchange"] = "mt5"

    desk.list_exchanges.return_value = ["mt5"]
    desk.execute.return_value.exchange = "mt5"

    desk.execute.return_value.instrument.update({
        "contract_size": "100",
        "volume_step": "0.01",
        "volume_min": "0.01",
        "volume_max": "100",
        "base_asset": "BTC",
    })

    install_mt5_test_planner(
        desk, desk.execute.return_value.instrument
    )

    stored = reviewed_ladder(
        desk, selection, total_volume="100"
    )

    body = W.futures_ladder_review(
        session,
        stored,
        stored["_web_ladder_preview"],
        "synthetic-confirmation",
    )

    assert "/futures/ladder-confirm" in body
    assert "Allocated lots" in body
    assert "Broker lot increment" in body

    response = synthetic_ladder_response(
        submitted_volume="1"
    )

    response.exchange = "mt5"

    install_ladder_response(desk, response)

    outcome, response = W.execute_confirmed_futures_ladder(
        desk, stored
    )

    assert outcome == "verified"

    writes = ladder_writes(desk)

    assert len(writes) == 1

    live = writes[0]

    assert live["exchange"] == "mt5"
    assert live["operation"] == "ladder"
    assert live["dry_run"] is False


    assert Decimal(live["total_volume"]) == Decimal("100")
    assert live["confirmed_plan"] == (
        stored["_web_ladder_preview"]["_agent_ladder_plan"]
    )
    assert Decimal(
        live["confirmed_plan"]["instrument"]["contract_size"]
    ) == Decimal("100")

    assert "_web_ladder_preview" not in live
    desk.plan_ladder.assert_called_once()


def test_ladder_confirmation_exceeds_cap(
    session, desk, selection
):
    desk.ladder_max_orders_per_instrument.return_value = 5

    stored = reviewed_ladder(desk, selection)

    body = W.futures_ladder_review(
        session,
        stored,
        stored["_web_ladder_preview"],
        "synthetic-confirmation",
    )

    assert "/futures/ladder-confirm" not in body

    outcome, response = W.execute_confirmed_futures_ladder(
        desk, stored
    )

    assert outcome == "unavailable"
    assert ladder_writes(desk) == []


@pytest.mark.parametrize(
    "changes, expected",
    [
        ({"verified": False}, "unconfirmed"),
        ({"status": "dry_run"}, "unconfirmed"),
        ({"status": "unknown"}, "unconfirmed"),
        ({"uncertain_child_count": 1}, "uncertain"),
        ({"submitted_order_count": 5}, "partial"),
        ({"partial": True}, "partial"),
        ({"rejected_child_count": 1}, "unconfirmed"),
        ({"not_attempted_child_count": 1}, "unconfirmed"),
        ({"requested_order_count": 11}, "unconfirmed"),
    ],
)
def test_ladder_result_classification(
    desk, selection, changes, expected
):
    stored = reviewed_ladder(desk, selection)

    install_ladder_response(
        desk, synthetic_ladder_response(**changes)
    )

    outcome, response = W.execute_confirmed_futures_ladder(
        desk, stored
    )

    assert outcome == expected
    assert len(ladder_writes(desk)) == 1


def test_ladder_timeout_no_retry(desk, selection):
    stored = reviewed_ladder(desk, selection)

    install_ladder_response(
        desk, TimeoutError("synthetic timeout")
    )

    outcome, response = W.execute_confirmed_futures_ladder(
        desk, stored
    )

    assert outcome == "uncertain"
    assert response is None
    assert len(ladder_writes(desk)) == 1


def test_ladder_response_identity_mismatch(
    desk, selection
):
    stored = reviewed_ladder(desk, selection)

    response = synthetic_ladder_response()
    response.account = "other-account"

    install_ladder_response(desk, response)

    outcome, result = W.execute_confirmed_futures_ladder(
        desk, stored
    )

    assert outcome == "uncertain"
    assert result is None
    assert len(ladder_writes(desk)) == 1


def test_ladder_result_missing_canonical_result(
    desk, selection
):
    stored = reviewed_ladder(desk, selection)

    response = synthetic_ladder_response()
    response.ladder = None

    install_ladder_response(desk, response)

    outcome, result = W.execute_confirmed_futures_ladder(
        desk, stored
    )

    assert outcome == "uncertain"
    assert len(ladder_writes(desk)) == 1


def test_ladder_uncertain_result_page(
    session, desk, selection
):
    stored = reviewed_ladder(desk, selection)

    body = W.futures_ladder_result_page(
        session, stored, "uncertain", None
    )

    assert "Ladder submission outcome uncertain" in body
    assert "Do not resubmit the entire ladder" in body
    assert "Open Positions &amp; Orders" in body


def test_ladder_changed_result_page(
    session, desk, selection
):
    stored = reviewed_ladder(desk, selection)

    body = W.futures_ladder_result_page(
        session, stored, "changed", None
    )

    assert "review again" in body
    assert "No ladder was submitted" in body


def configure_mt5_ladder(desk, selection, **changes):
    selection["exchange"] = "mt5"

    desk.list_exchanges.return_value = ["mt5"]
    desk.execute.return_value.exchange = "mt5"

    metadata = {
        "contract_size": "100",
        "volume_step": "0.01",
        "volume_min": "0.01",
        "volume_max": "100",
        "base_asset": "BTC",
    }

    metadata.update(changes)

    desk.execute.return_value.instrument.update(
        metadata
    )

    install_mt5_test_planner(
        desk, desk.execute.return_value.instrument
    )


@pytest.mark.parametrize(
    "contract, underlying, expected_lots",
    [
        ("1", "10", "10"),
        ("10", "100", "10"),
        ("100", "100", "1"),
        ("1000", "100", "0.1"),
    ],
)
def test_mt5_ladder_contract_conversion(
    desk, selection, contract, underlying, expected_lots
):
    from decimal import Decimal

    configure_mt5_ladder(
        desk, selection, contract_size=contract
    )

    stored = reviewed_ladder(
        desk, selection, total_volume=underlying
    )

    response = synthetic_ladder_response(
        submitted_volume=expected_lots
    )

    response.exchange = "mt5"

    install_ladder_response(desk, response)

    outcome, _ = W.execute_confirmed_futures_ladder(
        desk, stored
    )

    assert outcome == "verified"

    writes = ladder_writes(desk)

    assert len(writes) == 1

    live = writes[0]


    preview = stored["_web_ladder_preview"]

    assert Decimal(live["total_volume"]) == Decimal(underlying)
    assert Decimal(preview["native_volume"]) == Decimal(expected_lots)
    assert Decimal(preview["contract_size"]) == Decimal(contract)

    assert live["confirmed_plan"] == preview["_agent_ladder_plan"]

    for child in preview["children"]:
        assert Decimal(child["native_size"]) * Decimal(contract) == (
            Decimal(child["size"])
        )

    desk.plan_ladder.assert_called_once()


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_mt5_ladder_distribution_preserved(
    desk, selection, distribution
):
    configure_mt5_ladder(desk, selection)

    stored = reviewed_ladder(
        desk,
        selection,
        total_volume="1000",
        distribution=distribution,
    )

    response = synthetic_ladder_response()
    response.exchange = "mt5"

    install_ladder_response(desk, response)

    outcome, _ = W.execute_confirmed_futures_ladder(
        desk, stored
    )

    assert outcome == "verified"
    assert len(ladder_writes(desk)) == 1

    assert ladder_writes(desk)[0]["distribution"] == (
        distribution
    )


@pytest.mark.parametrize(
    "field, value",
    [
        ("contract_size", "10"),
        ("volume_step", "0.02"),
        ("volume_min", "0.02"),
        ("volume_max", "200"),
        ("price_increment", "0.01"),
    ],
)
def test_mt5_ladder_changed_constraints(
    desk, selection, field, value
):
    configure_mt5_ladder(desk, selection)

    stored = reviewed_ladder(
        desk, selection, total_volume="100"
    )

    desk.execute.return_value.instrument[field] = value


    metadata = desk.execute.return_value.instrument
    broker_writes = []

    def execute(request):
        assert request["operation"] == "ladder"

        rejected = mt5_test_execution_rejection(
            request, metadata
        )

        if rejected is not None:
            return rejected

        broker_writes.append(request)
        raise AssertionError("Changed constraints reached broker")

    desk.execute.side_effect = execute

    outcome, _ = W.execute_confirmed_futures_ladder(
        desk, stored
    )

    assert outcome == "changed"
    assert broker_writes == []
    desk.plan_ladder.assert_called_once()


def test_mt5_ladder_fractional_lot_remainder(
    session, desk, selection
):
    configure_mt5_ladder(desk, selection)


    from decimal import Decimal

    # A 0.05% remainder is within the central engine's
    # allocation tolerance. Confirm allocated quantity,
    # not an unrepresentable requested quantity.
    stored = reviewed_ladder(
        desk, selection, total_volume="100.05"
    )

    preview = stored["_web_ladder_preview"]

    assert Decimal(preview["allocated_volume"]) == Decimal("100")
    assert Decimal(preview["native_volume"]) == Decimal("1")

    assert W.ladder_confirmation_allowed(stored, preview)

    body = W.futures_ladder_review(
        session, stored, preview, "synthetic-token"
    )

    assert "/futures/ladder-confirm" in body
    assert ladder_writes(desk) == []

    # Tampering with the displayed native representation
    # must block execution.
    preview["children"][0]["native_size"] = "999"

    outcome, _ = W.execute_confirmed_futures_ladder(
        desk, stored
    )

    assert outcome in {"changed", "unavailable"}
    assert ladder_writes(desk) == []


def test_mt5_ladder_timeout_no_retry(
    desk, selection
):
    configure_mt5_ladder(desk, selection)

    stored = reviewed_ladder(
        desk, selection, total_volume="100"
    )

    install_ladder_response(
        desk, TimeoutError("synthetic MT5 timeout")
    )

    outcome, response = W.execute_confirmed_futures_ladder(
        desk, stored
    )

    assert outcome == "uncertain"
    assert response is None
    assert len(ladder_writes(desk)) == 1


def test_mt5_ladder_result_volume_units(
    session, desk, selection
):
    configure_mt5_ladder(desk, selection)

    stored = reviewed_ladder(
        desk, selection, total_volume="100"
    )

    response = synthetic_ladder_response(
        submitted_volume="100"
    )

    response.exchange = "mt5"

    body = W.futures_ladder_result_page(
        session, stored, "verified", response
    )

    assert "Submitted volume (underlying units)" in body
    assert response.ladder.submitted_volume == "100"
