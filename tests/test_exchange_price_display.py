from decimal import Decimal
from types import SimpleNamespace

import pytest

from plugins.exchange.exchange_aggregates import (
    display_price,
    display_number,
    weighted_statistics,
)


@pytest.mark.parametrize("raw, expected", [
    ("43568.12026848065530985742618", "43568.12"),
    ("70.10324081946082330033184324", "70.1032"),
    ("25.98646124966478948779833736", "25.9865"),
    ("669.0204612622565943930396354", "669.02"),
    ("39794.36603335441258615867881", "39794.37"),
    ("58.48252158510389577444123497", "58.4825"),
    ("33.91640017794832840545587154", "33.9164"),
    ("1094.872643405849342986247417", "1094.87"),
    ("0.123456789", "0.123457"),
    ("0.0000123456789", "0.0000123457"),
    ("0.000000000123456789", "0.000000000123457"),
    ("62000", "62000"),
    ("64.5000", "64.5"),
    ("0", "0"),
])
def test_adaptive_price_display(raw, expected):
    assert display_price(Decimal(raw)) == expected


def test_missing_price():
    assert display_price(None) == display_number(None)


def test_weighted_statistics_remain_exact():
    members = [
        ("a", SimpleNamespace(size="1", entry_price="100")),
        ("b", SimpleNamespace(size="2", entry_price="101")),
    ]

    size, entry = weighted_statistics(
        members, "size", "entry_price"
    )

    assert size == Decimal("3")
    assert entry == Decimal("302") / Decimal("3")
    assert display_price(entry) == "100.67"
    assert entry != Decimal("100.67")


def test_size_and_range_precision_unchanged():
    assert display_number(
        Decimal("0.0000123456789")
    ) == "0.0000123456789"
