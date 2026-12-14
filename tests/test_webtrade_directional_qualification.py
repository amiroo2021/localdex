"""Fail-closed operation-specific directional qualification."""

import pytest
import webtrade as W


OPERATIONS = [
    "close_position",
    "set_tp",
    "set_sl",
    "cancel_order_group",
]


def test_initial_registry_has_no_unverified_permissions():
    assert W.DIRECTIONAL_SCOPE_QUALIFICATIONS == frozenset()


@pytest.mark.parametrize("exchange", [
    "aftermath",
    "mexc",
    "hibachi",
    "nado",
    "phemex",
    "qfex",
    "ondoperps",
    "reya",
    "unknown",
])
@pytest.mark.parametrize("operation", OPERATIONS)
def test_unqualified_operation_is_denied(exchange, operation):
    assert not W.directional_scope_qualified(
        exchange, operation
    )


@pytest.mark.parametrize("operation", OPERATIONS)
def test_qualification_does_not_transfer_between_operations(
    monkeypatch, operation
):
    monkeypatch.setattr(
        W,
        "DIRECTIONAL_SCOPE_QUALIFICATIONS",
        frozenset({("example", operation)}),
    )

    for candidate in OPERATIONS:
        assert W.directional_scope_qualified(
            "example", candidate
        ) is (candidate == operation)


def test_qualification_does_not_transfer_between_exchanges(
    monkeypatch
):
    monkeypatch.setattr(
        W,
        "DIRECTIONAL_SCOPE_QUALIFICATIONS",
        frozenset({("example", "close_position")}),
    )

    assert W.directional_scope_qualified(
        "example", "close_position"
    )

    assert not W.directional_scope_qualified(
        "other", "close_position"
    )


@pytest.mark.parametrize("exchange", [
    None, "", 123, [], {}, " example",
    "example ", "EXAMPLE",
])
def test_invalid_or_nonexact_exchange_denied(
    monkeypatch, exchange
):
    monkeypatch.setattr(
        W,
        "DIRECTIONAL_SCOPE_QUALIFICATIONS",
        frozenset({("example", "close_position")}),
    )

    assert not W.directional_scope_qualified(
        exchange, "close_position"
    )


@pytest.mark.parametrize("operation", [
    None, "", 123, [], {}, "new_order",
    "ladder", "balance", "SET_TP",
])
def test_unknown_operation_denied(monkeypatch, operation):
    monkeypatch.setattr(
        W,
        "DIRECTIONAL_SCOPE_QUALIFICATIONS",
        frozenset({("example", "new_order")}),
    )

    assert not W.directional_scope_qualified(
        "example", operation
    )


@pytest.mark.parametrize("operation", OPERATIONS)
def test_mt5_remains_separate_ticket_path(
    monkeypatch, operation
):
    monkeypatch.setattr(
        W,
        "DIRECTIONAL_SCOPE_QUALIFICATIONS",
        frozenset({("mt5", operation)}),
    )

    assert not W.directional_scope_qualified(
        "mt5", operation
    )
