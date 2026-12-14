from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import webtrade as W


@pytest.fixture
def selection():
    return {
        "exchange": "example",
        "account": "account1",
        "chain": "",
    }


@pytest.fixture
def session():
    return SimpleNamespace(csrf="synthetic-csrf")


@pytest.fixture
def desk():
    d = Mock()
    d.list_exchanges.return_value = ["example"]
    d.list_accounts.return_value = ["account1"]
    d.capabilities.return_value = [
        "balance", "new_order",
        "resolve_instrument", "ladder",
    ]

    def execute(request):
        op = request["operation"]

        response = SimpleNamespace(
            success=True,
            operation=op,
            exchange=request["exchange"],
            account=request["account"],
            data={},
        )

        if op == "resolve_instrument":
            response.instrument = {
                "symbol": "BTCUSDT",
                "base": "BTC",
                "quote": "USDT",
                "market_type": "spot",
                "size_step": "0.001",
                "price_tick": "0.1",
                "minimum_notional": "5",
            }

        elif op == "balance":
            response.data = {
                "assets": [
                    {"asset": "BTC", "free": "10"},
                    {"asset": "USDT", "free": "100000"},
                ]
            }

        else:
            raise AssertionError("Unexpected execution")

        return response

    d.execute.side_effect = execute

    def planner(request):
        count = request["order_count"]
        start = request["start_price"]
        end = request["end_price"]

        prices = [
            start + (end-start)*i/max(count-1, 1)
            for i in range(count)
        ]

        children = [
            {"price": str(price), "size": "0.01"}
            for price in prices
        ]

        return SimpleNamespace(
            success=True,
            operation="plan_ladder",
            exchange=request["exchange"],
            account=request["account"],
            data={
                "plan": {
                    "distribution": request["distribution"],
                    "children": children,
                    "total_size": str(
                        Decimal("0.01") * count
                    ),
                    "total_notional": str(
                        sum(prices) * Decimal("0.01")
                    ),
                }
            },
        )

    d.plan_ladder.side_effect = planner
    return d


def form(selection, **changes):
    return {
        **selection,
        "symbol": "BTCUSDT",
        "side": "BUY",
        "distribution": "uniform",
        "start_price": "50000",
        "end_price": "40000",
        "order_count": "3",
        "total_amount": "1500",
        **changes,
    }


@pytest.mark.parametrize(
    "distribution",
    ["uniform", "half_gaussian", "gaussian"],
)
def test_distribution_forwarded(
    desk, selection, distribution
):
    request, preview = W.prepare_spot_ladder(
        desk, form(selection, distribution=distribution)
    )

    sent = desk.plan_ladder.call_args.args[0]

    assert sent["distribution"] == distribution
    assert sent["total_quote_budget"] == Decimal("1500")
    assert sent["total_volume"] is None
    assert preview["total_size"] == "0.03"
    assert preview["total_notional"] == "1350"
    assert preview["unused_amount"] == "150"
    assert preview["vwap"] == "45000"

    assert all(
        call.args[0]["operation"] in {
            "balance", "resolve_instrument"
        }
        for call in desk.execute.call_args_list
    )


def test_sell_budget(desk, selection):
    request, preview = W.prepare_spot_ladder(
        desk, form(
            selection,
            side="SELL",
            total_amount="0.05",
        )
    )

    sent = desk.plan_ladder.call_args.args[0]

    assert sent["total_volume"] == Decimal("0.05")
    assert sent["total_quote_budget"] is None
    assert preview["required_asset"] == "BTC"
    assert preview["required"] == "0.03"
    assert preview["unused_amount"] == "0.02"


@pytest.mark.parametrize("changes", [
    {"order_count": "0"},
    {"order_count": "1001"},
    {"order_count": "1.5"},
    {"distribution": "invalid"},
    {"side": "LONG"},
    {"total_amount": "0"},
    {"total_amount": "100"},
    {"start_price": "NaN"},
    {"end_price": "-1"},
    {"symbol": "BTC"},
])
def test_invalid_ladder(desk, selection, changes):
    with pytest.raises((ValueError, ArithmeticError)):
        W.prepare_spot_ladder(
            desk, form(selection, **changes)
        )


def test_wrong_child_count(desk, selection):
    original = desk.plan_ladder.side_effect

    def planner(request):
        response = original(request)
        response.data["plan"]["children"].pop()
        return response

    desk.plan_ladder.side_effect = planner

    with pytest.raises(ValueError):
        W.prepare_spot_ladder(desk, form(selection))


def test_wrong_distribution(desk, selection):
    original = desk.plan_ladder.side_effect

    def planner(request):
        response = original(request)
        response.data["plan"]["distribution"] = "gaussian"
        return response

    desk.plan_ladder.side_effect = planner

    with pytest.raises(ValueError):
        W.prepare_spot_ladder(desk, form(selection))


def test_outside_price_range(desk, selection):
    original = desk.plan_ladder.side_effect

    def planner(request):
        response = original(request)
        response.data["plan"]["children"][0]["price"] = "60000"
        return response

    desk.plan_ladder.side_effect = planner

    with pytest.raises(ValueError):
        W.prepare_spot_ladder(desk, form(selection))


def test_inconsistent_notional(desk, selection):
    original = desk.plan_ladder.side_effect

    def planner(request):
        response = original(request)
        response.data["plan"]["total_notional"] = "1"
        return response

    desk.plan_ladder.side_effect = planner

    with pytest.raises(ValueError):
        W.prepare_spot_ladder(desk, form(selection))


def test_insufficient_available_balance(desk, selection):
    original = desk.execute.side_effect

    def execute(request):
        response = original(request)

        if request["operation"] == "balance":
            response.data["assets"][1]["free"] = "100"

        return response

    desk.execute.side_effect = execute

    with pytest.raises(ValueError):
        W.prepare_spot_ladder(desk, form(selection))


def test_ladder_review(desk, selection, session):
    request, preview = W.prepare_spot_ladder(
        desk, form(selection)
    )

    body = W.spot_ladder_review(
        session, request, preview
    )

    assert "Review Spot Ladder" in body
    assert "1350 USDT" in body
    assert "45000 USDT" in body
    assert "<svg" in body
    assert body.count("<rect ") == 3
    assert "View individual orders" in body
    assert "<button disabled>Confirm Live Ladder" in body


def test_ladder_instrument_page(desk, selection, session):
    body = W.spot_instrument_page(
        session, desk, selection, "BTC",
        flow="ladder",
    )

    assert 'action="/spot/ladder-preview"' in body
    assert 'action="/spot/ladder-resolve"' in body
    assert "Half Gaussian" in body
    assert "Full Gaussian" in body
    assert "/spot/order-preview" not in body


def test_ladder_menu(desk, session):
    status, body = W.discovery_page(
        session, "/spot", desk,
        "exchange=example&account=account1",
    )

    assert status == 200
    assert "operation=ladder" in body
    desk.execute.assert_not_called()


def test_ladder_picker(desk, session):
    status, body = W.discovery_page(
        session, "/spot", desk,
        "exchange=example&account=account1&operation=ladder",
    )

    assert status == 200
    assert "/spot/ladder-resolve" in body
    desk.execute.assert_not_called()


def test_balance_only_no_ladder(desk, session):
    desk.capabilities.return_value = ["balance"]

    status, body = W.discovery_page(
        session, "/spot", desk,
        "exchange=example&account=account1",
    )

    assert status == 200
    assert "operation=ladder" not in body


@pytest.fixture
def live_desk(desk):
    original = desk.execute.side_effect

    state = {
        "writes": [],
        "available": "100000",
        "tick": "0.1",
        "submitted": 3,
        "accepted": 3,
        "verified": True,
        "partial": False,
        "uncertain": 0,
        "rejected": 0,
        "status": "success",
        "timeout": False,
    }

    def execute(request):
        op = request["operation"]

        if op == "ladder":
            state["writes"].append(dict(request))

            if state["timeout"]:
                raise TimeoutError("synthetic timeout")

            return SimpleNamespace(
                success=True,
                operation=op,
                exchange=request["exchange"],
                account=request["account"],
                ladder=SimpleNamespace(
                    symbol=request["children"][0]["symbol"],
                    side=request["children"][0]["side"],
                    distribution=request["distribution"],
                    requested_order_count=len(
                        request["children"]
                    ),
                    submitted_order_count=state["submitted"],
                    accepted_child_count=state["accepted"],
                    submitted_volume="0.03",
                    verified=state["verified"],
                    partial=state["partial"],
                    uncertain_child_count=state["uncertain"],
                    rejected_child_count=state["rejected"],
                    status=state["status"],
                ),
            )

        response = original(request)

        if op == "balance":
            response.data["assets"][1]["free"] = (
                state["available"]
            )

        if op == "resolve_instrument":
            response.instrument["price_tick"] = state["tick"]

        return response

    desk.execute.side_effect = execute

    return desk, state


def stored_ladder(desk, selection, **changes):
    request, preview = W.prepare_spot_ladder(
        desk, form(selection, **changes)
    )

    return {
        "operation": "spot_ladder",
        "_web_spot_ladder_request": request,
        "_web_spot_ladder_preview": preview,
    }


def test_spot_live_ladder(live_desk, selection):
    desk, state = live_desk
    stored = stored_ladder(desk, selection)

    outcome, result, execution_id = (
        W.execute_confirmed_spot_ladder(desk, stored)
    )

    assert outcome == "verified"
    assert len(state["writes"]) == 1

    sent = state["writes"][0]

    assert sent["operation"] == "ladder"
    assert sent["dry_run"] is False
    assert sent["execution_id"] == execution_id
    assert sent["distribution"] == "uniform"
    assert len(sent["children"]) == 3

    approved = stored["_web_spot_ladder_preview"]["children"]

    for child, expected in zip(
        sent["children"], approved
    ):
        assert child["quantity"] == expected["size"]
        assert child["price"] == expected["price"]
        assert child["symbol"] == "BTCUSDT"
        assert child["side"] == "BUY"
        assert len(child["client_order_id"]) <= 32

    assert len({
        child["client_order_id"]
        for child in sent["children"]
    }) == 3

    assert not any(
        key.startswith("_web_") for key in sent
    )


def test_spot_live_sell_ladder(live_desk, selection):
    desk, state = live_desk

    stored = stored_ladder(
        desk, selection,
        side="SELL", total_amount="0.05",
    )

    outcome, _, _ = W.execute_confirmed_spot_ladder(
        desk, stored
    )

    assert outcome == "verified"

    assert all(
        child["side"] == "SELL"
        for child in state["writes"][0]["children"]
    )


def test_spot_ladder_changed_constraints(
    live_desk, selection
):
    desk, state = live_desk
    stored = stored_ladder(desk, selection)

    state["tick"] = "0.2"

    outcome, _, _ = W.execute_confirmed_spot_ladder(
        desk, stored
    )

    assert outcome == "changed"
    assert state["writes"] == []


def test_spot_ladder_changed_children(
    live_desk, selection
):
    desk, state = live_desk
    stored = stored_ladder(desk, selection)

    original = desk.plan_ladder.side_effect

    def planner(request):
        response = original(request)
        plan = response.data["plan"]

        plan["children"][0]["size"] = "0.011"
        plan["total_size"] = "0.031"
        plan["total_notional"] = "1400"

        return response

    desk.plan_ladder.side_effect = planner

    outcome, _, _ = W.execute_confirmed_spot_ladder(
        desk, stored
    )

    assert outcome == "changed"
    assert state["writes"] == []


def test_spot_ladder_insufficient_fresh_balance(
    live_desk, selection
):
    desk, state = live_desk
    stored = stored_ladder(desk, selection)

    state["available"] = "100"

    outcome, _, _ = W.execute_confirmed_spot_ladder(
        desk, stored
    )

    assert outcome == "unavailable"
    assert state["writes"] == []


def test_spot_ladder_sufficient_changed_balance(
    live_desk, selection
):
    desk, state = live_desk
    stored = stored_ladder(desk, selection)

    state["available"] = "2000"

    outcome, _, _ = W.execute_confirmed_spot_ladder(
        desk, stored
    )

    assert outcome == "verified"
    assert len(state["writes"]) == 1


def test_spot_ladder_capability_removed(
    live_desk, selection
):
    desk, state = live_desk
    stored = stored_ladder(desk, selection)

    desk.capabilities.return_value.remove("ladder")

    outcome, _, _ = W.execute_confirmed_spot_ladder(
        desk, stored
    )

    assert outcome == "unavailable"
    assert state["writes"] == []


@pytest.mark.parametrize("changes,expected", [
    (
        {"submitted": 2, "accepted": 2, "partial": True},
        "partial",
    ),
    (
        {"submitted": 2, "accepted": 2, "rejected": 1},
        "partial",
    ),
    (
        {"verified": False},
        "unconfirmed",
    ),
    (
        {"accepted": None},
        "unconfirmed",
    ),
    (
        {"uncertain": 1},
        "uncertain",
    ),
    (
        {"submitted": 4},
        "uncertain",
    ),
    (
        {"accepted": 4},
        "uncertain",
    ),
    (
        {"status": "dry_run"},
        "uncertain",
    ),
    (
        {"timeout": True},
        "uncertain",
    ),
])
def test_spot_ladder_result_classification(
    live_desk, selection, changes, expected
):
    desk, state = live_desk
    stored = stored_ladder(desk, selection)

    state.update(changes)

    outcome, _, execution_id = (
        W.execute_confirmed_spot_ladder(desk, stored)
    )

    assert outcome == expected
    assert execution_id
    assert len(state["writes"]) == 1


def test_spot_ladder_wrong_confirmation(live_desk):
    desk, state = live_desk

    outcome, _, _ = W.execute_confirmed_spot_ladder(
        desk, {"operation": "spot_new_order"}
    )

    assert outcome == "wrong_type"
    assert state["writes"] == []


def test_spot_ladder_confirmation_form(
    desk, selection, session
):
    request, preview = W.prepare_spot_ladder(
        desk, form(selection)
    )

    body = W.spot_ladder_review(
        session, request, preview,
        confirmation="synthetic-token",
    )

    assert 'action="/spot/ladder-confirm"' in body
    assert "synthetic-token" in body
    assert "Confirm Live Ladder" in body
    assert "<button disabled>Confirm Live Ladder" not in body


def test_spot_ladder_result_page(
    live_desk, selection, session
):
    desk, state = live_desk
    stored = stored_ladder(desk, selection)

    outcome, result, execution_id = (
        W.execute_confirmed_spot_ladder(desk, stored)
    )

    body = W.spot_ladder_result(
        session, stored, outcome,
        result, execution_id,
    )

    assert "Spot ladder accepted" in body
    assert execution_id in body
    assert "Submitted orders" in body
    assert "Accepted orders" in body
    assert "No automatic retry" in body


def test_spot_ladder_token_single_use():
    auth = W.AuthStore()
    token, session = auth.create(authenticated=True)

    auth.order_previews[token] = (
        "synthetic-confirmation",
        auth.clock() + W.ORDER_PREVIEW_TTL,
        {"operation": "spot_ladder"},
    )

    status, _, stored = W.consume_order_preview(
        auth, token, session.csrf,
        "synthetic-confirmation",
    )

    assert status == 200
    assert stored["operation"] == "spot_ladder"

    status, _, _ = W.consume_order_preview(
        auth, token, session.csrf,
        "synthetic-confirmation",
    )

    assert status == 409
