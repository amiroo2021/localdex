"""Regression tests for canonical spot cancellation responses."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import webtrade as W


def group(symbol, side, count):
    return SimpleNamespace(
        symbol=symbol,
        side=side,
        order_count=count,
        total_size="0.02",
        vwap="45000",
        min_price="40000",
        max_price="50000",
        display_type="LIMIT",
    )


def row(symbol, side, order_id):
    return {
        "display_symbol": symbol,
        "side": side,
        "order_id": order_id,
        "quantity": "0.01",
        "remaining_qty": "0.01",
        "price": "45000",
    }


def response():
    return SimpleNamespace(
        success=True,
        operation="orders",
        exchange="example",
        account="account1",
        open_order_count=4,
        order_groups=[
            group("BTCUSDT", "BUY", 2),
            group("BTCUSDT", "SELL", 1),
            group("ETHUSDT", "BUY", 1),
        ],
        data={
            "orders": [
                row("BTCUSDT", "buy", 101),
                row("BTC/USDT", "BUY", "102"),
                row("BTCUSDT", "SELL", 103),
                row("ETHUSDT", "BUY", 201),
            ],
        },
    )


def desk_for(result):
    desk = Mock()

    desk.list_exchanges.return_value = ["example"]
    desk.list_accounts.return_value = ["account1"]

    desk.capabilities.return_value = [
        "orders", "cancel_orders"
    ]

    desk.execute.return_value = result

    return desk


def selection():
    return {
        "exchange": "example",
        "account": "account1",
        "chain": "",
    }


def test_canonical_count_preferred():
    g = group("BTCUSDT", "BUY", 2)
    g.count = 999

    assert W.spot_canonical_group_count(g) == 2


def test_raw_ids_grouped_by_symbol_and_side():
    assert W.spot_canonical_order_ids(response()) == {
        ("BTCUSDT", "BUY"): ("101", "102"),
        ("BTCUSDT", "SELL"): ("103",),
        ("ETHUSDT", "BUY"): ("201",),
    }


@pytest.mark.parametrize(
    "symbol_field",
    ["display_symbol", "pair", "symbol"],
)
def test_supported_raw_symbol_fields(symbol_field):
    result = response()

    for record in result.data["orders"]:
        symbol = record.pop("display_symbol")
        record[symbol_field] = symbol

    ids = W.spot_canonical_order_ids(result)

    assert ids[("BTCUSDT", "BUY")] == ("101", "102")


def test_canonical_snapshot_exact_ids():
    desk = desk_for(response())

    snapshot = W.spot_cancel_snapshot(
        desk, selection()
    )

    assert snapshot[("BTCUSDT", "BUY")]["count"] == 2

    assert snapshot[("BTCUSDT", "BUY")]["order_ids"] == (
        "101", "102"
    )

    assert snapshot[("BTCUSDT", "SELL")]["order_ids"] == (
        "103",
    )

    desk.execute.assert_called_once()


def test_canonical_open_orders_display():
    html = W.spot_open_orders_table(response())

    assert "BTCUSDT" in html
    assert "ETHUSDT" in html
    assert "Open orders: 4" in html


def test_canonical_ids_override_embedded_ids():
    result = response()

    result.order_groups[0].order_ids = (
        "wrong1", "wrong2"
    )

    snapshot = W.spot_cancel_snapshot(
        desk_for(result), selection()
    )

    assert snapshot[("BTCUSDT", "BUY")]["order_ids"] == (
        "101", "102"
    )


def test_same_id_on_different_instruments():
    result = response()

    result.data["orders"][3]["order_id"] = 101

    ids = W.spot_canonical_order_ids(result)

    assert ids[("BTCUSDT", "BUY")] == ("101", "102")
    assert ids[("ETHUSDT", "BUY")] == ("101",)


@pytest.mark.parametrize(
    "defect",
    [
        "missing_rows",
        "missing_id",
        "null_id",
        "boolean_id",
        "blank_id",
        "negative_id",
        "control_character",
        "duplicate_id",
        "opposite_side_duplicate",
        "unknown_symbol",
        "invalid_side",
        "extra_row",
        "missing_row",
        "reported_count",
        "group_count",
        "duplicate_group",
        "normalized_duplicate_group",
        "mixed_group_contract",
    ],
)
def test_inconsistent_raw_records_block_cancellation(defect):
    result = response()
    rows = result.data["orders"]

    if defect == "missing_rows":
        result.data.pop("orders")
    elif defect == "missing_id":
        rows[0].pop("order_id")
    elif defect == "null_id":
        rows[0]["order_id"] = None
    elif defect == "boolean_id":
        rows[0]["order_id"] = True
    elif defect == "blank_id":
        rows[0]["order_id"] = " "
    elif defect == "negative_id":
        rows[0]["order_id"] = -1
    elif defect == "control_character":
        rows[0]["order_id"] = "10\n1"
    elif defect == "duplicate_id":
        rows[1]["order_id"] = rows[0]["order_id"]
    elif defect == "opposite_side_duplicate":
        rows[2]["order_id"] = rows[0]["order_id"]
    elif defect == "unknown_symbol":
        rows[0]["display_symbol"] = "UNKNOWN"
    elif defect == "invalid_side":
        rows[0]["side"] = "UNKNOWN"
    elif defect == "extra_row":
        rows.append(row("BTCUSDT", "BUY", 999))
    elif defect == "missing_row":
        rows.pop()
    elif defect == "reported_count":
        result.open_order_count = 99
    elif defect == "group_count":
        result.order_groups[0].order_count = 3
    elif defect == "duplicate_group":
        result.order_groups.append(
            group("BTCUSDT", "BUY", 1)
        )
    elif defect == "normalized_duplicate_group":
        result.order_groups.append(
            group("BTC/USDT", "BUY", 1)
        )
    elif defect == "mixed_group_contract":
        del result.order_groups[1].order_count
        result.order_groups[1].count = 1

    desk = desk_for(result)

    with pytest.raises(ValueError):
        W.spot_cancel_snapshot(desk, selection())

    desk.execute.assert_called_once()

    assert (
        desk.execute.call_args.args[0]["operation"]
        == "orders"
    )


def test_empty_canonical_orders():
    result = response()
    result.open_order_count = 0
    result.order_groups = []
    result.data["orders"] = []

    assert W.spot_canonical_order_ids(result) == {}

    assert W.spot_cancel_snapshot(
        desk_for(result), selection()
    ) == {}


def test_empty_groups_with_raw_orders_rejected():
    result = response()
    result.open_order_count = 0
    result.order_groups = []

    with pytest.raises(ValueError):
        W.spot_cancel_snapshot(
            desk_for(result), selection()
        )


def test_canonical_cancellation_exact_scope():
    desk = desk_for(response())

    form = {
        **selection(),
        "symbol": "BTCUSDT",
        "side": "BUY",
    }

    prepared = W.prepare_spot_cancellation(
        desk, form
    )

    target = prepared["_web_spot_cancel_snapshot"]

    assert W.spot_cancel_exact_ids(target) == (
        "101", "102"
    )

    assert "103" not in target["order_ids"]
    assert "201" not in target["order_ids"]


def test_confirmed_canonical_cancellation():
    before = response()
    after = response()

    after.order_groups = after.order_groups[1:]
    after.data["orders"] = after.data["orders"][2:]
    after.open_order_count = 2

    cancelled = SimpleNamespace(
        success=True,
        operation="cancel_orders",
        exchange="example",
        account="account1",
        cancel_group=SimpleNamespace(
            symbol="BTCUSDT",
            side="BUY",
            verified=True,
            partial=False,
            targeted_order_count=2,
            cancelled_order_count=2,
            confirmed_absent_count=2,
            remaining_target_count=0,
            status="success",
        ),
    )

    desk = desk_for(before)

    desk.execute.side_effect = [
        before,
        before,
        cancelled,
        after,
    ]

    prepared = W.prepare_spot_cancellation(
        desk,
        {
            **selection(),
            "symbol": "BTCUSDT",
            "side": "BUY",
        },
    )

    outcome, result, verification = (
        W.execute_confirmed_spot_cancellation(
            desk, prepared
        )
    )

    assert outcome == "verified"
    assert result is cancelled.cancel_group

    assert verification == {
        "targeted": 2,
        "remaining": 0,
        "absent": 2,
        "other_orders_missing": 0,
    }

    writes = [
        call.args[0]
        for call in desk.execute.call_args_list
        if call.args[0]["operation"] == "cancel_orders"
    ]

    assert len(writes) == 1
    assert writes[0]["order_ids"] == ["101", "102"]
    assert writes[0]["side"] == "BUY"
    assert writes[0]["dry_run"] is False


def test_changed_raw_ids_prevent_confirmed_write():
    before = response()
    changed = response()

    changed.data["orders"][0]["order_id"] = 999

    desk = desk_for(before)
    desk.execute.side_effect = [before, changed]

    prepared = W.prepare_spot_cancellation(
        desk,
        {
            **selection(),
            "symbol": "BTCUSDT",
            "side": "BUY",
        },
    )

    outcome, _, _ = W.execute_confirmed_spot_cancellation(
        desk, prepared
    )

    assert outcome == "changed"

    assert all(
        call.args[0]["operation"] == "orders"
        for call in desk.execute.call_args_list
    )
