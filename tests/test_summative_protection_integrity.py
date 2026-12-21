from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest
import paths

from plugins.trade.summative_protection import (
    classify_write_result,
    OUTCOME_CONFIRMED,
    OUTCOME_UNCERTAIN,
    OUTCOME_FAILED,
    OUTCOME_UNSUPPORTED,
)


def response(
    success=False,
    code="",
    status="",
    verified=False,
    removed=False,
    price="54",
    has_action=True,
):
    return NS(
        success=success,
        error=NS(
            code=code,
            message=code,
        ) if code else None,
        position_action=NS(
            status=status,
            verified=verified,
            removed=removed,
            price=price,
            message="test action",
        ) if has_action else None,
    )


def classify(result, removal=False):
    return classify_write_result(
        response=result,
        operation="set_tp",
        leg="tp",
        expected_price=None if removal else D("54"),
        removal=removal,
    )


def test_acknowledged_pending_is_uncertain():
    result = response(
        code="PROTECTION_VERIFICATION_PENDING",
        status="accepted_pending",
    )

    outcome, message, verified = classify(result)

    assert outcome == OUTCOME_UNCERTAIN
    assert not verified


def test_pending_code_without_acknowledgement():
    result = response(
        code="PROTECTION_VERIFICATION_PENDING",
        status="unknown",
    )

    outcome, _, verified = classify(result)

    assert outcome == OUTCOME_FAILED
    assert not verified


def test_pending_code_without_action():
    result = response(
        code="PROTECTION_VERIFICATION_PENDING",
        has_action=False,
    )

    outcome, _, verified = classify(result)

    assert outcome == OUTCOME_FAILED
    assert not verified


def test_explicit_rejection():
    result = response(code="INVALID_PRICE")

    outcome, _, verified = classify(result)

    assert outcome == OUTCOME_FAILED
    assert not verified


def test_rate_limit_remains_uncertain():
    result = response(code="RATE_LIMITED")

    outcome, _, verified = classify(result)

    assert outcome == OUTCOME_UNCERTAIN
    assert not verified


@pytest.mark.parametrize(
    "code",
    [
        "NOT_IMPLEMENTED",
        "UNSUPPORTED",
        "OPERATION_UNSUPPORTED",
    ],
)
def test_unsupported_operation(code):
    outcome, _, verified = classify(
        response(code=code)
    )

    assert outcome == OUTCOME_UNSUPPORTED
    assert not verified


def test_verified_price_confirmed():
    result = response(
        success=True,
        status="success",
        verified=True,
        price="54",
    )

    outcome, _, verified = classify(result)

    assert outcome == OUTCOME_CONFIRMED
    assert verified


def test_wrong_price_uncertain():
    result = response(
        success=True,
        status="success",
        verified=True,
        price="53",
    )

    outcome, _, verified = classify(result)

    assert outcome == OUTCOME_UNCERTAIN
    assert not verified


def test_unverified_success_uncertain():
    result = response(
        success=True,
        status="success",
        verified=False,
    )

    outcome, _, verified = classify(result)

    assert outcome == OUTCOME_UNCERTAIN
    assert not verified


def test_success_without_action_uncertain():
    result = response(
        success=True,
        has_action=False,
    )

    outcome, _, verified = classify(result)

    assert outcome == OUTCOME_UNCERTAIN
    assert not verified


@pytest.mark.parametrize(
    "removed,verified,expected",
    [
        (True, True, OUTCOME_CONFIRMED),
        (False, True, OUTCOME_CONFIRMED),
        (True, False, OUTCOME_UNCERTAIN),
        (False, False, OUTCOME_UNCERTAIN),
    ],
)
def test_removal_requires_verification(
    removed, verified, expected
):
    result = response(
        success=True,
        status="success",
        verified=verified,
        removed=removed,
        price=None,
    )

    outcome, _, confirmed = classify(
        result, removal=True
    )

    assert outcome == expected
    assert confirmed is (
        expected == OUTCOME_CONFIRMED
    )


# ===== SHARED OUTCOME RECONCILIATION =====

from dataclasses import dataclass

from plugins.trade.summative_protection_exec import (
    _reconcile_protection_outcomes,
)


@dataclass
class Outcome:
    outcome: str
    target_identity: str = "azverse|test|hype_usdt|sell|"
    code: str = ""
    message: str = ""
    verified: bool = False


def pending():
    return Outcome(
        outcome=OUTCOME_UNCERTAIN,
        code="PROTECTION_VERIFICATION_PENDING",
        message="Accepted; verification pending",
    )


def confirmed():
    return Outcome(
        outcome=OUTCOME_CONFIRMED,
        message="TP is 54; opposite leg intact",
        verified=True,
    )


def test_acknowledged_pending_can_be_confirmed():
    actual = _reconcile_protection_outcomes(
        [pending()], [confirmed()]
    )

    assert len(actual) == 1
    assert actual[0].outcome == OUTCOME_CONFIRMED
    assert actual[0].verified


@pytest.mark.parametrize(
    "code",
    ["TIMEOUT", "RATE_LIMITED", "", "UNKNOWN"],
)
def test_unknown_submission_cannot_be_upgraded(code):
    original = Outcome(
        outcome=OUTCOME_UNCERTAIN,
        code=code,
        message="Submission outcome unknown",
    )

    actual = _reconcile_protection_outcomes(
        [original], [confirmed()]
    )

    assert actual == [original]
    assert not actual[0].verified


@pytest.mark.parametrize(
    "message",
    [
        "TP is 53, expected 54",
        "TP was not found after the write",
        "verification read failed",
        "TP is 54; opposite SL disappeared",
    ],
)
def test_pending_preserves_verification_evidence(message):
    observed = Outcome(
        outcome=OUTCOME_FAILED,
        message=message,
    )

    actual = _reconcile_protection_outcomes(
        [pending()], [observed]
    )

    assert len(actual) == 1
    assert actual[0].outcome == OUTCOME_UNCERTAIN
    assert actual[0].code == "PROTECTION_VERIFICATION_PENDING"
    assert message in actual[0].message
    assert not actual[0].verified


def test_confirmed_write_failed_read_single_outcome():
    observed = Outcome(
        outcome=OUTCOME_UNCERTAIN,
        message="verification read failed",
    )

    actual = _reconcile_protection_outcomes(
        [confirmed()], [observed]
    )

    assert actual == [observed]


def test_explicit_rejection_not_overwritten():
    original = Outcome(
        outcome=OUTCOME_FAILED,
        code="INVALID_PRICE",
    )

    actual = _reconcile_protection_outcomes(
        [original], [confirmed()]
    )

    assert actual == [original]


def test_unrelated_verification_not_added():
    observed = confirmed()
    observed.target_identity = "different-position"

    original = pending()

    actual = _reconcile_protection_outcomes(
        [original], [observed]
    )

    assert actual == [original]


def test_multiple_positions_reconcile_independently():
    first = pending()
    second = pending()
    second.target_identity = "second-position"

    observed = confirmed()

    actual = _reconcile_protection_outcomes(
        [first, second], [observed]
    )

    assert len(actual) == 2
    assert actual[0].outcome == OUTCOME_CONFIRMED
    assert actual[1].outcome == OUTCOME_UNCERTAIN


def test_unknown_protection_submission_classification():
    result = response(
        code="PROTECTION_SUBMISSION_UNKNOWN",
        status="submission_unknown",
    )

    outcome, _, verified = classify(result)

    assert outcome == OUTCOME_UNCERTAIN
    assert not verified


def test_unknown_protection_submission_not_upgraded():
    original = Outcome(
        outcome=OUTCOME_UNCERTAIN,
        code="PROTECTION_SUBMISSION_UNKNOWN",
        message="Submission outcome unknown",
    )

    actual = _reconcile_protection_outcomes(
        [original], [confirmed()]
    )

    assert actual == [original]
    assert not actual[0].verified
