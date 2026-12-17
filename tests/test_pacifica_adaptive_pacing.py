"""Regression tests for Pacifica quota-aware batch pacing."""

from decimal import Decimal
from unittest.mock import patch

import pytest

from plugins.trade.agents import x_pacifica_agent as p


@pytest.fixture(autouse=True)
def reset_rate_state():
    p.reset_pacifica_rate_limit_state()
    yield
    p.reset_pacifica_rate_limit_state()


@pytest.mark.parametrize(
    "remaining,floor,adaptive,age,expected",
    [
        (100, 0, True, 0, 0),
        (12, 0, True, 0, 0),
        (100, 8, True, 0, 8),
        (100, 8, False, 0, 8),
        (None, 8, True, 0, 8),
        (5, 0, True, 0, 60),
        (100, 8, True, 20, 8),
    ],
)
def test_credit_wait(remaining, floor, adaptive, age, expected):
    actual = p.pacifica_batch_credit_wait_seconds(
        action_count=10,
        floor_seconds=floor,
        adaptive=adaptive,
        remaining=(
            Decimal(str(remaining))
            if remaining is not None else None
        ),
        reset_seconds=10,
        header_age_seconds=age,
        get_cost=Decimal("1"),
        now=100.0,
    )
    assert actual == expected


def test_known_local_credit_recovery():
    p.record_pacifica_credit_spend(12, now=70.0)

    assert p.pacifica_batch_credit_wait_seconds(
        action_count=10,
        floor_seconds=0,
        adaptive=True,
        remaining=Decimal("5"),
        get_cost=Decimal("1"),
        now=100.0,
    ) == 30.0


def snapshot(remaining):
    return {
        "reliable": remaining is not None,
        "remaining": (
            Decimal(str(remaining))
            if remaining is not None else None
        ),
        "quota": Decimal("100"),
        "get_cost": Decimal("1"),
    }


def run(first=False, adaptive=True, explicit=False):
    return p._pacifica_wait_before_batch(
        {"address": "synthetic-test-address"},
        10,
        8.0,
        adaptive,
        explicit,
        first,
    )


def test_sufficient_credits_no_delay():
    with patch.object(
        p, "pacifica_effective_rate_limit",
        return_value=snapshot(100),
    ), patch.object(p.time, "sleep") as sleep, \
       patch.object(p, "_http_get_json") as get:
        assert run(first=True)
        assert run()
        sleep.assert_not_called()
        get.assert_not_called()


def test_explicit_interval_preserved():
    with patch.object(
        p, "pacifica_effective_rate_limit",
        return_value=snapshot(100),
    ), patch.object(p.time, "sleep") as sleep:
        assert run(explicit=True)
        sleep.assert_called_once_with(8.0)


def test_fixed_pacing_compatibility():
    with patch.object(p.time, "sleep") as sleep:
        assert run(first=True, adaptive=False)
        sleep.assert_not_called()
        assert run(adaptive=False)
        sleep.assert_called_once_with(8.0)


def test_first_batch_shortage_refreshes():
    with patch.object(
        p, "pacifica_effective_rate_limit",
        side_effect=[
            snapshot(5),
            snapshot(100),
            snapshot(100),
        ],
    ), patch.object(p.time, "sleep") as sleep, \
       patch.object(p, "_http_get_json", return_value={}) as get:
        assert run(first=True)
        assert sleep.call_count == 1
        assert get.call_count == 1


def test_persistent_shortage_halts():
    with patch.object(
        p, "pacifica_effective_rate_limit",
        return_value=snapshot(5),
    ), patch.object(p.time, "sleep") as sleep, \
       patch.object(p, "_http_get_json", return_value={}) as get:
        assert not run()
        assert sleep.call_count == 2
        assert get.call_count == 2


def test_failed_refresh_halts():
    with patch.object(
        p, "pacifica_effective_rate_limit",
        return_value=snapshot(5),
    ), patch.object(p.time, "sleep"), \
       patch.object(
           p, "_http_get_json",
           side_effect=RuntimeError("Synthetic network failure"),
       ):
        assert not run()


def test_missing_headers_conservative_fallback():
    with patch.object(
        p, "pacifica_effective_rate_limit",
        return_value=snapshot(None),
    ), patch.object(p.time, "sleep") as sleep, \
       patch.object(p, "_http_get_json", return_value={}):
        assert run()
        sleep.assert_called_once_with(8.0)
