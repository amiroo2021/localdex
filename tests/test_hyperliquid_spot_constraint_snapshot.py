from copy import deepcopy
from decimal import Decimal

import pytest

from plugins.tradespot.instrument_constraints import (
    hyperliquid_spot_metadata,
    same_hyperliquid_spot_constraints,
)


def snapshot():
    return {
        "symbol": "SOLUSDC",
        "base": "USOL",
        "quote": "USDC",
        "native_symbol": "USOL/USDC",
        "coin": "@123",
        "asset_id": 10123,
        "size_step": "0.001",
        "price_tick": "0.00001",
        "min_qty": "0.001",
        "min_notional": "10",
        "max_qty": "0",
        "size_increment": "0.001",
        "price_increment": "0.00001",
        "minimum_size": "0.001",
        "minimum_notional": "10",
        "max_significant_figures": 5,
        "max_decimal_places": 5,
        "allow_integer_prices": True,
        "allow_duplicate_prices": True,
        "price_rounding": "nearest",
    }


def test_realistic_list_and_resolve_metadata():
    listed = snapshot()
    canonical = {
        "symbol": "SOL/USDC",
        "base": "SOL",
        "quote": "USDC",
        "display_name": "SOL/USDC",
    }

    flat = snapshot()
    flat.pop("symbol")

    flat["size_step"] = Decimal("0.0010")
    flat["min_notional"] = "10.000"

    resolved = hyperliquid_spot_metadata(canonical, flat)

    assert resolved["base"] == "USOL"
    assert resolved["symbol"] == "SOL/USDC"

    assert same_hyperliquid_spot_constraints(
        listed, resolved
    )


@pytest.mark.parametrize("key,value", [
    ("asset_id", 10124),
    ("coin", "@124"),
    ("base", "UETH"),
    ("quote", "USDT"),
    ("native_symbol", "UETH/USDC"),
    ("size_step", "0.01"),
    ("price_tick", "0.001"),
    ("min_notional", "20"),
    ("max_qty", "100"),
    ("max_significant_figures", 4),
    ("max_decimal_places", 4),
    ("allow_integer_prices", False),
    ("allow_duplicate_prices", False),
    ("price_rounding", "down"),
])
def test_material_change_rejected(key, value):
    before = snapshot()
    after = deepcopy(before)
    after[key] = value

    assert not same_hyperliquid_spot_constraints(
        before, after
    )


@pytest.mark.parametrize("key", [
    "asset_id",
    "coin",
    "base",
    "quote",
    "size_step",
    "price_tick",
    "min_notional",
])
def test_missing_metadata_rejected(key):
    before = snapshot()
    after = deepcopy(before)
    after.pop(key)

    assert not same_hyperliquid_spot_constraints(
        before, after
    )


def test_invalid_decimal_rejected():
    before = snapshot()
    after = deepcopy(before)
    after["size_step"] = "NaN"

    assert not same_hyperliquid_spot_constraints(
        before, after
    )
