import pytest

from plugins.trade.agents import x_lighter_agent as lighter


def make_budget():
    return lighter._LighterTierBudget(
        safe_limit=100,
        window_seconds=60,
        kind="create",
    )


def test_owned_rollback():
    budget = make_budget()
    budget.wait_for_capacity(10, reservation_id="A")
    budget.wait_for_capacity(20, reservation_id="B")

    assert budget.current_usage() == 30

    budget.rollback(10, reservation_id="A")
    assert budget.current_usage() == 20


def test_idempotent_rollback():
    budget = make_budget()
    budget.wait_for_capacity(10, reservation_id="A")
    budget.wait_for_capacity(20, reservation_id="B")

    budget.rollback(10, reservation_id="A")
    budget.rollback(10, reservation_id="A")

    assert budget.current_usage() == 20


def test_unknown_owner():
    budget = make_budget()
    budget.wait_for_capacity(10, reservation_id="A")

    budget.rollback(100, reservation_id="unknown")

    assert budget.current_usage() == 10


def test_legacy_rollback_isolation():
    budget = make_budget()
    budget.wait_for_capacity(10, reservation_id="A")
    budget.wait_for_capacity(5)

    budget.rollback(100)

    assert budget.current_usage() == 10


def test_duplicate_identity():
    budget = make_budget()
    budget.wait_for_capacity(10, reservation_id="A")

    with pytest.raises(ValueError):
        budget.wait_for_capacity(10, reservation_id="A")

    assert budget.current_usage() == 10


def test_expired_reservation_cannot_release_new_one(monkeypatch):
    now = [100.0]

    monkeypatch.setattr(
        lighter.time, "monotonic", lambda: now[0]
    )

    budget = make_budget()
    budget.wait_for_capacity(10, reservation_id="A")

    now[0] += 61
    budget.wait_for_capacity(20, reservation_id="B")

    budget.rollback(10, reservation_id="A")

    assert budget.current_usage() == 20
