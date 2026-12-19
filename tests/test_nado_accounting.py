from copy import deepcopy
from decimal import Decimal

import pytest

from plugins.trade.agents.nado_accounting import (
    position_accounting,
)


BALANCE = {
    "amount": "120500000000000000",
    "v_quote_balance": "-5644682215560640880323",
    "last_cumulative_funding_x18":
        "2792408808534401840955",
}

EVENT = {
    "subaccount": "test-sender",
    "product_id": 2,
    "isolated": False,
    "post_balance": {
        "perp": {
            "product_id": 2,
            "balance": BALANCE.copy(),
        }
    },
    "net_entry_unrealized":
        "5321542600000000000000",
}


def calculate(event=None, balance=None, mark="47007"):
    return position_accounting(
        EVENT if event is None else event,
        sender="test-sender",
        product_id=2,
        gateway_balance=(
            BALANCE if balance is None else balance
        ),
        mark=mark,
    )


def test_real_btc_cost_basis():
    entry, pnl = calculate()
    assert entry.quantize(
        Decimal("0.01")
    ) == Decimal("44162.18")
    assert pnl == Decimal("342.8009")


def test_short_profit():
    event = deepcopy(EVENT)
    balance = BALANCE.copy()

    balance["amount"] = "-2000000000000000000"
    event["post_balance"]["perp"]["balance"] = balance.copy()
    event["net_entry_unrealized"] = "-200000000000000000000"

    assert calculate(
        event, balance, "90"
    ) == (Decimal("100"), Decimal("20"))


@pytest.mark.parametrize("key", [
    "amount",
    "v_quote_balance",
    "last_cumulative_funding_x18",
])
def test_stale_balance_rejected(key):
    balance = BALANCE.copy()
    balance[key] = "1"
    assert calculate(balance=balance) is None


@pytest.mark.parametrize("key,value", [
    ("subaccount", "wrong-sender"),
    ("product_id", 99),
    ("isolated", True),
    ("net_entry_unrealized", None),
    ("net_entry_unrealized", "0"),
    ("net_entry_unrealized", "NaN"),
    ("net_entry_unrealized", "-100"),
])
def test_invalid_event_rejected(key, value):
    event = deepcopy(EVENT)
    event[key] = value
    assert calculate(event=event) is None


def test_missing_cost_basis():
    event = deepcopy(EVENT)
    del event["net_entry_unrealized"]
    assert calculate(event=event) is None


def test_missing_mark():
    entry, pnl = calculate(mark="0")
    assert entry > 0
    assert pnl is None


def test_break_even_is_valid_zero():
    event = deepcopy(EVENT)
    event["net_entry_unrealized"] = (
        "5664343500000000000000"
    )
    entry, pnl = calculate(event=event)
    assert entry == Decimal("47007")
    assert pnl == Decimal("0")
