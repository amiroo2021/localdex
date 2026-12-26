"""Shared presentation of authoritative position funding."""

from collections.abc import Mapping
from decimal import Decimal


def format_position_funding(position):
    def field(name):
        if isinstance(position, Mapping):
            return position.get(name)
        return getattr(position, name, None)

    raw = field("funding_amount")

    if raw is None or raw == "":
        return "—"

    try:
        amount = Decimal(str(raw))
    except (ArithmeticError, TypeError, ValueError):
        return "—"

    if not amount.is_finite():
        return "—"

    if amount == 0:
        text = "0.00"
    else:
        text = format(amount, "+.2f")

        # Do not present small nonzero funding as verified zero.
        if Decimal(text) == 0:
            text = format(amount, "+f").rstrip("0").rstrip(".")

    currency = field("funding_currency")

    if currency:
        text += " " + str(currency).strip()

    return text
