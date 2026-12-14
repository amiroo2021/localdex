"""Offline Spot ladder execution ID contract tests."""

import re

import pytest

import webtrade as W

from plugins.trade.agents import (
    x_hyperliquid_spot_agent as HL,
    x_mexc_spot_agent as MEXC,
)


@pytest.mark.parametrize("module", [HL, MEXC])
def test_execution_id_matches_adapter(module):

    execution_id = W.spot_ladder_execution_id(
        module.name
    )

    assert len(execution_id) == (
        module._LADDER_EXEC_ID_HEX_LEN
    )

    assert re.fullmatch(
        r"[0-9a-f]+",
        execution_id,
    )


@pytest.mark.parametrize("module", [HL, MEXC])
def test_registered_execution_id_contract(module):

    assert W.SPOT_LADDER_EXECUTION_ID_LENGTHS[
        module.name
    ] == module._LADDER_EXEC_ID_HEX_LEN


@pytest.mark.parametrize("module", [HL, MEXC])
def test_child_order_ids_fit_venue_limit(module):

    execution_id = W.spot_ladder_execution_id(
        module.name
    )

    children = [
        f"ws_{execution_id}_{index:03d}"
        for index in range(500)
    ]

    assert len(children) == 500
    assert len(set(children)) == 500

    assert all(
        len(value) <= 32
        for value in children
    )


def test_legacy_synthetic_exchange_id_format():

    execution_id = W.spot_ladder_execution_id(
        "example"
    )

    assert len(execution_id) == 24

    assert re.fullmatch(
        r"[0-9a-f]+",
        execution_id,
    )


from types import SimpleNamespace


def submission(
    accepted=5,
    rejected=0,
    unknown=0,
    not_attempted=0,
):
    expected = 5

    execution_id = "1234abcd"

    complete = accepted == expected and not (
        rejected or unknown or not_attempted
    )

    result = SimpleNamespace(
        requested_order_count=expected,
        submitted_order_count=accepted,
        accepted_child_count=accepted,
        omitted_order_count=expected - accepted,
        partial=not complete,
        verified=complete,
        status="success" if complete else "partial",
    )

    response = SimpleNamespace(
        success=True,
        ladder=result,
        data={
            "execution_id": execution_id,
            "accepted": accepted,
            "rejected": rejected,
            "unknown": unknown,
            "not_attempted": not_attempted,
        },
    )

    return response, result, execution_id, expected


@pytest.mark.parametrize(
    "counts,expected_outcome",
    [
        ((5, 0, 0, 0), "verified"),
        ((4, 1, 0, 0), "partial"),
        ((3, 0, 0, 2), "partial"),
        ((0, 5, 0, 0), "partial"),
        ((0, 0, 0, 5), "partial"),
        ((4, 0, 1, 0), "uncertain"),
        ((2, 1, 1, 1), "uncertain"),
        ((0, 0, 5, 0), "uncertain"),
    ],
)
def test_actual_submission_outcome(
    counts, expected_outcome
):
    args = submission(*counts)

    assert W.spot_ladder_submission_outcome(
        *args
    ) == expected_outcome


def test_hyperliquid_count_aliases():
    args = submission(3, 1, 0, 1)

    response = args[0]

    for key in (
        "accepted",
        "rejected",
        "unknown",
        "not_attempted",
    ):
        response.data[key + "_count"] = (
            response.data[key]
        )

    assert W.spot_ladder_submission_outcome(
        *args
    ) == "partial"


def test_mexc_planned_count():
    args = submission()

    args[0].data["planned_child_count"] = 5

    assert W.spot_ladder_submission_outcome(
        *args
    ) == "verified"


@pytest.mark.parametrize(
    "defect",
    [
        "missing_data",
        "missing_execution_id",
        "different_execution_id",
        "missing_unknown_count",
        "boolean_count",
        "negative_count",
        "excessive_count",
        "string_count",
        "incomplete_accounting",
        "conflicting_alias",
        "boolean_alias",
        "requested_mismatch",
        "submitted_mismatch",
        "accepted_mismatch",
        "omitted_mismatch",
        "unknown_mismatch",
        "rejected_mismatch",
        "not_attempted_mismatch",
        "planned_count_mismatch",
        "response_failure",
    ],
)
def test_inconsistent_submission_is_uncertain(defect):
    args = submission()

    response, result, execution_id, expected = args

    if defect == "missing_data":
        response.data = None
    elif defect == "missing_execution_id":
        response.data.pop("execution_id")
    elif defect == "different_execution_id":
        response.data["execution_id"] = "deadbeef"
    elif defect == "missing_unknown_count":
        response.data.pop("unknown")
    elif defect == "boolean_count":
        response.data["unknown"] = False
    elif defect == "negative_count":
        response.data["unknown"] = -1
    elif defect == "excessive_count":
        response.data["unknown"] = 6
    elif defect == "string_count":
        response.data["accepted"] = "5"
    elif defect == "incomplete_accounting":
        response.data["accepted"] = 4
    elif defect == "conflicting_alias":
        response.data["unknown_count"] = 1
    elif defect == "boolean_alias":
        response.data["unknown_count"] = False
    elif defect == "requested_mismatch":
        result.requested_order_count = 6
    elif defect == "submitted_mismatch":
        result.submitted_order_count = 4
    elif defect == "accepted_mismatch":
        result.accepted_child_count = 4
    elif defect == "omitted_mismatch":
        result.omitted_order_count = 1
    elif defect == "unknown_mismatch":
        result.uncertain_child_count = 1
    elif defect == "rejected_mismatch":
        result.rejected_child_count = 1
    elif defect == "not_attempted_mismatch":
        result.not_attempted_child_count = 1
    elif defect == "planned_count_mismatch":
        response.data["planned_child_count"] = 4
    elif defect == "response_failure":
        response.success = False

    assert W.spot_ladder_submission_outcome(
        *args
    ) == "uncertain"


@pytest.mark.parametrize(
    "status",
    [
        "",
        "unknown",
        "timeout",
        "serialization_failed",
        "dry_run",
        "preview",
        "built",
        "simulated",
    ],
)
def test_invalid_submission_status(status):
    args = submission()

    args[1].status = status

    assert W.spot_ladder_submission_outcome(
        *args
    ) == "uncertain"


def test_unverified_submission_not_reported_as_success():
    args = submission()

    args[1].verified = False

    assert W.spot_ladder_submission_outcome(
        *args
    ) == "unconfirmed"


def test_unknown_takes_priority_over_partial():
    args = submission(2, 1, 1, 1)

    args[1].partial = True
    args[1].rate_limited = True

    assert W.spot_ladder_submission_outcome(
        *args
    ) == "uncertain"


from unittest.mock import Mock
from dataclasses import dataclass


@pytest.mark.parametrize(
    "counts",
    [
        (5, 0, 0, 0),
        (4, 1, 0, 0),
        (4, 0, 1, 0),
        (3, 0, 0, 2),
        (2, 1, 1, 1),
        (0, 0, 5, 0),
    ],
)
def test_display_uses_validated_submission_counts(counts):
    args = submission(*counts)

    response, result, execution_id, expected = args

    display = W.spot_ladder_display_result(*args)

    assert display.accepted_child_count == counts[0]
    assert display.rejected_child_count == counts[1]
    assert display.uncertain_child_count == counts[2]
    assert display.not_attempted_child_count == counts[3]

    assert display.requested_order_count == expected
    assert display.status == result.status
    assert display.verified == result.verified

    assert not hasattr(result, "uncertain_child_count")


@pytest.mark.parametrize(
    "defect",
    [
        "missing_data",
        "wrong_execution_id",
        "inconsistent_counts",
    ],
)
def test_display_does_not_invent_counts(defect):
    args = submission()

    response, result, execution_id, expected = args

    if defect == "missing_data":
        response.data = None

    elif defect == "wrong_execution_id":
        response.data["execution_id"] = "deadbeef"

    elif defect == "inconsistent_counts":
        response.data["unknown"] = 2

    display = W.spot_ladder_display_result(*args)

    assert display.accepted_child_count is None
    assert display.rejected_child_count is None
    assert display.uncertain_child_count is None
    assert display.not_attempted_child_count is None


def test_display_preserves_frozen_result():

    @dataclass(frozen=True)
    class FrozenResult:
        requested_order_count: int = 5
        submitted_order_count: int = 4
        accepted_child_count: int = 4
        omitted_order_count: int = 1
        verified: bool = False
        partial: bool = True
        status: str = "partial"

    result = FrozenResult()

    response = SimpleNamespace(
        success=True,
        ladder=result,
        data={
            "execution_id": "1234abcd",
            "accepted": 4,
            "rejected": 0,
            "unknown": 1,
            "not_attempted": 0,
        },
    )

    display = W.spot_ladder_display_result(
        response,
        result,
        "1234abcd",
        5,
    )

    assert display.uncertain_child_count == 1
    assert display.accepted_child_count == 4
    assert display.status == "partial"

    assert not hasattr(result, "uncertain_child_count")


@pytest.mark.parametrize("module", [HL, MEXC])
def test_actual_adapter_rejects_501_children(
    module, monkeypatch
):
    if module is HL:

        monkeypatch.setattr(
            module,
            "_lookup_credentials",
            lambda account: (
                "synthetic-wallet",
                "synthetic-secret",
            ),
        )

        guard = Mock(
            side_effect=AssertionError(
                "Market lookup must not occur"
            )
        )

        monkeypatch.setattr(
            module, "_market", guard
        )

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

        guard = Mock(
            side_effect=AssertionError(
                "Balance lookup must not occur"
            )
        )

        monkeypatch.setattr(
            module, "_balance", guard
        )

    response = module._ladder(
        "TEST",
        {
            "children": [{} for _ in range(501)],
            "distribution": "uniform",
        },
    )

    assert response.success is False
    assert response.error.code == "LADDER_TOO_LARGE"

    guard.assert_not_called()


@pytest.mark.parametrize("module", [HL, MEXC])
def test_actual_adapter_500_children_passes_size_gate(
    module, monkeypatch
):
    guard = Mock(
        return_value="INVALID_TEST_CHILD"
    )

    monkeypatch.setattr(
        module,
        "_ladder_validate_child",
        guard,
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
            lambda account, symbol: {},
        )

        balance_guard = Mock(
            side_effect=AssertionError(
                "Balance lookup must not occur"
            )
        )

        monkeypatch.setattr(
            module,
            "_fetch_spot_balances",
            balance_guard,
        )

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

        balance_guard = Mock(
            side_effect=AssertionError(
                "Balance lookup must not occur"
            )
        )

        monkeypatch.setattr(
            module,
            "_balance",
            balance_guard,
        )

    response = module._ladder(
        "TEST",
        {
            "children": [
                {
                    "symbol": "BTCUSDT",
                    "side": "BUY",
                    "quantity": "0.01",
                    "price": "40000",
                }
                for _ in range(500)
            ],
            "distribution": "uniform",
        },
    )

    assert response.success is False
    assert response.error.code == "INVALID_TEST_CHILD"

    guard.assert_called_once()
    balance_guard.assert_not_called()
