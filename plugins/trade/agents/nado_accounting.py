"""Nado indexer-based perpetual position accounting."""

from decimal import Decimal
from typing import Mapping

X18 = Decimal(10**18)


def _integer(value):
    if isinstance(value, bool):
        raise ValueError("Invalid x18 value")
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("Non-finite x18 value")
    if number != number.to_integral_value():
        raise ValueError("Non-integer x18 value")
    return number


def position_accounting(
    event: Mapping,
    *,
    sender: str,
    product_id: int,
    gateway_balance: Mapping,
    mark,
):
    """Return (entry, USD PnL), or None for unreconciled data."""

    try:
        if str(event["subaccount"]).lower() != sender.lower():
            return None

        if int(event["product_id"]) != product_id:
            return None

        if event.get("isolated") is not False:
            return None

        perp = event["post_balance"]["perp"]

        if int(perp["product_id"]) != product_id:
            return None

        balance = perp["balance"]

        # Signed size alone is insufficient. Also reconcile
        # virtual quote and the last funding checkpoint.
        for key in (
            "amount",
            "v_quote_balance",
            "last_cumulative_funding_x18",
        ):
            if _integer(balance[key]) != _integer(
                gateway_balance[key]
            ):
                return None

        amount = _integer(balance["amount"]) / X18
        cost = _integer(event["net_entry_unrealized"]) / X18

        if not amount or not cost:
            return None

        if (amount > 0) != (cost > 0):
            return None

        entry = abs(cost / amount)

        mark = Decimal(str(mark))

        pnl = (
            amount * mark - cost
            if mark.is_finite() and mark > 0
            else None
        )

        return entry, pnl

    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None
