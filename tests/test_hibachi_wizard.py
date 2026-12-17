"""Offline Hibachi wizard rendering and submission-state tests."""

from unittest.mock import Mock
from dataclasses import replace

import pytest

from plugins.trade.wizard import TradeWizard
from plugins.trade.canonical import (
    CanonicalLadderResult,
    make_success,
    make_failure,
)


CHAT = (12345, 67890)


@pytest.fixture
def setup_wizard(monkeypatch):
    import socket

    def blocked(*args, **kwargs):
        raise AssertionError("Network access prohibited")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)

    desk = Mock()
    wizard = TradeWizard(tradedesk=desk)

    state = wizard._state_for(CHAT)
    state.state = "ladder_confirm"
    state.exchange = "hibachi"
    state.account = "test"
    state.symbol = "BTC"
    state.ladder = {
        "symbol": "BTC",
        "side": "buy",
        "distribution": "uniform",
        "order_count": 100,
        "total_volume": "10",
        "start_price": "60000",
        "end_price": "50000",
    }


    from plugins.trade.ladder_math import (
        prepare_futures_ladder_plan,
    )

    request = {
        **state.ladder,
        "operation": "ladder",
        "exchange": state.exchange,
        "account": state.account,
    }

    instrument = {
        "symbol": "BTC",
        "price_increment": "0.1",
        "size_increment": "0.001",
        "minimum_size": "0.001",
        "maximum_size": "0",
        "minimum_notional": "0",
        "price_rounding": "nearest",
        "allow_duplicate_prices": True,
    }

    state.ladder["confirmed_plan"] = (
        prepare_futures_ladder_plan(
            request, instrument
        )
    )

    return wizard, desk, state


def response(status, accepted, uncertain=0,
             rejected=0, verified=False,
             rate_limited=False):

    ladder = CanonicalLadderResult(
        symbol="BTC",
        side="buy",
        distribution="uniform",
        requested_order_count=100,
        submitted_order_count=accepted,
        requested_volume="10",
        submitted_volume=str(accepted / 10),
        batch_count=4,
        verified=verified,
        partial=0 < accepted < 100,
        status=status,
        accepted_child_count=accepted,
        uncertain_child_count=uncertain,
        rejected_child_count=rejected,
        not_attempted_child_count=(
            100 - accepted - uncertain - rejected
        ),
        rate_limited=rate_limited,
    )

    if status in {"success", "submitted"}:
        return make_success(
            operation="ladder",
            exchange="hibachi",
            account="test",
            ladder=ladder,
        )

    return make_failure(
        operation="ladder",
        exchange="hibachi",
        account="test",
        code="TEST_LADDER_ERROR",
        message="Synthetic execution error",
        ladder=ladder,
    )


@pytest.mark.parametrize(
    "status,accepted,uncertain,rejected,verified,headline",
    [
        (
            "success", 100, 0, 0, True,
            "Ladder Successfully Placed",
        ),
        (
            "submitted", 100, 0, 0, False,
            "Verification Incomplete",
        ),
        (
            "uncertain", 49, 1, 0, False,
            "Submission Outcome Uncertain",
        ),
        (
            "uncertain", 0, 1, 0, False,
            "Submission Outcome Uncertain",
        ),
        (
            "partial", 49, 0, 1, False,
            "Ladder Partially Placed",
        ),
        (
            "rate_limited", 0, 0, 1, False,
            "Ladder Submission Stopped",
        ),
        (
            "failed", 0, 0, 1, False,
            "Ladder Submission Stopped",
        ),
    ],
)
def test_rendering(
    setup_wizard, status, accepted, uncertain,
    rejected, verified, headline
):
    wizard, desk, state = setup_wizard

    desk.execute.return_value = response(
        status, accepted, uncertain, rejected,
        verified, status == "rate_limited",
    )

    screen = wizard.handle_callback(CHAT, "confirm")
    text = screen.text

    assert headline in text
    assert f"Status: {status}" in text
    assert "Requested orders: 100" in text
    assert f"Acknowledged orders: {accepted}" in text
    assert f"Rejected orders: {rejected}" in text
    assert f"Uncertain orders: {uncertain}" in text

    remaining = 100 - accepted - uncertain - rejected
    assert f"Not attempted: {remaining}" in text

    assert f"Verified: {'Yes' if verified else 'No'}" in text

    if not verified and (accepted or uncertain):
        assert "Do not resubmit the entire ladder" in text
        assert "Check existing orders and fills first" in text

    if not verified:
        assert "Ladder Successfully Placed" not in text

    if status == "rate_limited":
        assert "Exchange rate limit reached" in text

    if status not in {"success", "submitted"}:
        assert "TEST_LADDER_ERROR" in text

    assert screen.state == "ladder_result"
    assert state.state == "ladder_result"

    assert desk.execute.call_count == 1

    req = desk.execute.call_args.args[0]

    assert req["exchange"] == "hibachi"
    assert req["operation"] == "ladder"
    assert req["dry_run"] is False
    assert req["order_count"] == 100
    assert req["execution_id"]
    assert isinstance(req["confirmed_plan"], dict)
    assert len(req["confirmed_plan"]["children"]) == 100

    buttons = [
        button["text"].lower()
        for row in screen.buttons
        for button in row
    ]

    assert not any("resume" in b for b in buttons)
    assert not any("retry" in b for b in buttons)


def test_duplicate_confirm_during_submission(setup_wizard):
    wizard, desk, state = setup_wizard

    def execute(req):
        assert state.state == "ladder_submitting"

        duplicate = wizard.handle_callback(CHAT, "confirm")

        assert "Hibachi ladder already submitting" in duplicate.text
        assert duplicate.state == "ladder_submitting"
        assert duplicate.buttons == []
        assert desk.execute.call_count == 1

        return response("success", 100, verified=True)

    desk.execute.side_effect = execute

    result = wizard.handle_callback(CHAT, "confirm")

    assert desk.execute.call_count == 1
    assert result.state == "ladder_result"
    assert state.state == "ladder_result"


def test_execution_exception_clears_submitting(setup_wizard):
    wizard, desk, state = setup_wizard

    def execute(req):
        assert state.state == "ladder_submitting"
        raise RuntimeError("Synthetic desk exception")

    desk.execute.side_effect = execute

    screen = wizard.handle_callback(CHAT, "confirm")

    assert "submission outcome is unknown" in screen.text
    assert "Do not resubmit the entire ladder" in screen.text
    assert "Check existing orders and fills first" in screen.text
    assert screen.state == "ladder_result"
    assert state.state == "ladder_result"
    assert desk.execute.call_count == 1


@pytest.mark.parametrize(
    "code",
    [
        "LADDER_PREFLIGHT_FAILED",
        "LADDER_OPEN_ORDER_CAP",
        "LADDER_FAILED",
    ],
)
def test_pre_submission_failure(setup_wizard, code):
    wizard, desk, state = setup_wizard

    desk.execute.return_value = make_failure(
        operation="ladder",
        exchange="hibachi",
        account="test",
        code=code,
        message="No ladder children submitted.",
    )

    screen = wizard.handle_callback(CHAT, "confirm")

    assert code in screen.text
    assert "No ladder children submitted" in screen.text
    assert "Successfully Placed" not in screen.text
    assert state.state == "ladder_result"
    assert desk.execute.call_count == 1


@pytest.mark.parametrize(
    "initial_state",
    ["ladder_confirm", "ladder_result"],
)
def test_unsupported_resume_blocked(setup_wizard, initial_state):
    wizard, desk, state = setup_wizard
    state.state = initial_state

    screen = wizard.handle_callback(CHAT, "resume")

    assert "Hibachi ladder resume is not supported" in screen.text
    assert "Check existing orders and fills" in screen.text
    assert desk.execute.call_count == 0
    assert state.state == initial_state



def test_matched_volume_label(setup_wizard):
    wizard, desk, state = setup_wizard

    result = response("submitted", 100)
    result = replace(
        result,
        ladder=replace(
            result.ladder,
            submitted_volume="2.5",
        ),
    )

    desk.execute.return_value = result

    screen = wizard.handle_callback(CHAT, "confirm")

    assert "Acknowledged orders: 100" in screen.text
    assert "Independently matched volume: 2.5" in screen.text
    assert "Acknowledged volume:" not in screen.text
    assert "Verified: No" in screen.text


def test_zero_matched_volume_is_not_acknowledged_volume(setup_wizard):
    wizard, desk, state = setup_wizard

    result = response("submitted", 100)
    result = replace(
        result,
        ladder=replace(
            result.ladder,
            submitted_volume="0",
        ),
    )

    desk.execute.return_value = result

    screen = wizard.handle_callback(CHAT, "confirm")

    assert "Acknowledged orders: 100" in screen.text
    assert "Independently matched volume: 0" in screen.text
    assert "Verification Incomplete" in screen.text
    assert "Do not resubmit the entire ladder" in screen.text
