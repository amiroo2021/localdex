"""Shared Hyperliquid Spot confirmation constraints."""

from decimal import Decimal, InvalidOperation
from collections.abc import Mapping


NUMERIC_FIELDS = (
    "size_step",
    "price_tick",
    "min_notional",
    "min_qty",
    "max_qty",
    "max_significant_figures",
    "max_decimal_places",
    "size_increment",
    "price_increment",
    "minimum_size",
    "minimum_notional",
)

IDENTITY_FIELDS = (
    "asset_id",
    "coin",
    "native_symbol",
    "base",
    "quote",
)

RULE_FIELDS = (
    "allow_integer_prices",
    "allow_duplicate_prices",
    "price_rounding",
)


def hyperliquid_spot_metadata(info, data):
    """Consume authoritative flat resolution metadata."""
    result = dict(info)

    if isinstance(data, Mapping):
        for key in (
            NUMERIC_FIELDS
            + IDENTITY_FIELDS
            + RULE_FIELDS
            + ("base_token", "quote_token", "display_symbol")
        ):
            if key in data:
                result[key] = data[key]

    return result


def same_hyperliquid_spot_constraints(before, after):
    """Compare execution fields, not display metadata."""
    if not isinstance(before, Mapping):
        return False
    if not isinstance(after, Mapping):
        return False

    for key in ("asset_id", "coin", "base", "quote"):
        if before.get(key) is None or after.get(key) is None:
            return False

    for key in (
        "size_step", "price_tick", "min_qty", "min_notional"
    ):
        if before.get(key) is None or after.get(key) is None:
            return False

    try:
        for key in NUMERIC_FIELDS:
            left = before.get(key)
            right = after.get(key)

            if left is None or right is None:
                if left is not None or right is not None:
                    return False
                continue

            a = Decimal(str(left))
            b = Decimal(str(right))

            if not a.is_finite() or not b.is_finite():
                return False

            if a != b:
                return False

        for key in IDENTITY_FIELDS:
            left = before.get(key)
            right = after.get(key)

            if left is None or right is None:
                if left is not None or right is not None:
                    return False
                continue

            if str(left).strip().upper() != str(right).strip().upper():
                return False

        for key in RULE_FIELDS:
            if before.get(key) != after.get(key):
                return False

    except (InvalidOperation, ValueError, TypeError):
        return False

    return True
