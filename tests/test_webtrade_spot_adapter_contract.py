"""Offline integration with actual spot adapter response builders."""

from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock

import pytest

import webtrade as W

from plugins.trade.agents import (
    x_hyperliquid_spot_agent as HL,
    x_mexc_spot_agent as MEXC,
)


ACCOUNT = "contract-test"


def hl_rows():
    return [
        {
            "display_symbol": symbol,
            "symbol": symbol,
            "side": side,
            "order_id": oid,
            "quantity": quantity,
            "remaining_qty": quantity,
            "price": price,
            "status": "OPEN",
        }
        for symbol, side, oid, quantity, price in [
            ("UBTC/USDC", "buy", 101, "0.01", "45000"),
            ("UBTC/USDC", "buy", 102, "0.02", "44000"),
            ("UBTC/USDC", "sell", 103, "0.03", "50000"),
            ("UETH/USDC", "buy", 201, "0.10", "2000"),
        ]
    ]


def mexc_rows():
    return [
        {
            "symbol": symbol,
            "orderId": str(oid),
            "clientOrderId": f"contract-{oid}",
            "price": price,
            "origQty": quantity,
            "executedQty": "0",
            "cummulativeQuoteQty": "0",
            "status": "NEW",
            "timeInForce": "GTC",
            "type": "LIMIT",
            "side": side,
            "time": 1700000000000,
            "updateTime": 1700000000000,
            "isWorking": True,
        }
        for symbol, side, oid, quantity, price in [
            ("BTCUSDT", "BUY", 101, "0.01", "45000"),
            ("BTCUSDT", "BUY", 102, "0.02", "44000"),
            ("BTCUSDT", "SELL", 103, "0.03", "50000"),
            ("ETHUSDT", "BUY", 201, "0.10", "2000"),
        ]
    ]


@pytest.fixture(params=["hyperliquid", "mexc"])
def venue(request, monkeypatch):
    if request.param == "hyperliquid":
        module = HL
        rows = hl_rows()

        monkeypatch.setattr(
            HL,
            "_lookup_credentials",
            lambda account: (
                "0x" + "1" * 40,
                "synthetic-secret",
            ),
        )

        fetch = Mock(
            side_effect=lambda *a, **kw: deepcopy(rows)
        )

        monkeypatch.setattr(HL, "_fetch_orders", fetch)

        def read():
            return HL._orders(
                ACCOUNT,
                history=False,
                operation="orders",
            )

    else:
        module = MEXC
        rows = mexc_rows()

        monkeypatch.setattr(
            MEXC,
            "_lookup_credentials",
            lambda account: {
                "account": ACCOUNT,
                "api_key": "synthetic-key",
                "api_secret": "synthetic-secret",
            },
        )

        fetch = Mock(
            side_effect=lambda *a, **kw: deepcopy(rows)
        )

        monkeypatch.setattr(MEXC, "_signed_request", fetch)

        def read():
            return MEXC._orders(
                ACCOUNT,
                operation="orders",
            )

    return module, rows, read, fetch


def checked_response(venue):
    module, rows, read, fetch = venue

    result = read()

    assert result.success is True, repr(result)

    assert result.exchange == module.name
    assert result.account == ACCOUNT
    assert result.operation == "orders"
    assert result.open_order_count == len(rows)

    assert isinstance(result.data, dict)
    assert isinstance(result.data["orders"], list)

    assert all(
        hasattr(group, "order_count")
        for group in result.order_groups
    )

    return result


def make_desk(venue):
    module, rows, read, fetch = venue

    desk = Mock()

    desk.list_exchanges.return_value = [module.name]
    desk.list_accounts.return_value = [ACCOUNT]
    desk.capabilities.return_value = [
        "orders", "cancel_orders"
    ]

    def execute(request):
        assert request["operation"] == "orders"
        assert request["exchange"] == module.name
        assert request["account"] == ACCOUNT

        return checked_response(venue)

    desk.execute.side_effect = execute

    return desk


def selection(venue):
    return {
        "exchange": venue[0].name,
        "account": ACCOUNT,
        "chain": "",
    }


def target_group(snapshot):
    matches = [
        group for group in snapshot.values()
        if group["side"] == "BUY"
        and group["count"] == 2
    ]

    assert len(matches) == 1

    return matches[0]


def test_actual_adapter_canonical_response(venue):
    result = checked_response(venue)

    assert len(result.order_groups) == 3

    assert sorted(
        group.order_count
        for group in result.order_groups
    ) == [1, 1, 2]


def test_actual_adapter_open_order_display(venue):
    result = checked_response(venue)

    html = W.spot_open_orders_table(result)

    assert "Open orders: 4" in html
    assert "BUY" in html
    assert "SELL" in html


def test_actual_adapter_raw_id_reconciliation(venue):
    result = checked_response(venue)

    groups = W.spot_canonical_order_ids(result)

    assert sorted(groups.values()) == [
        ("101", "102"),
        ("103",),
        ("201",),
    ]


def test_actual_adapter_cancellation_snapshot(venue):
    desk = make_desk(venue)

    snapshot = W.spot_cancel_snapshot(
        desk, selection(venue)
    )

    assert len(snapshot) == 3

    target = target_group(snapshot)

    assert target["order_ids"] == ("101", "102")

    assert W.spot_cancel_exact_ids(target) == (
        "101", "102"
    )

    assert desk.execute.call_count == 1


def test_actual_adapter_cancellation_preview(venue):
    desk = make_desk(venue)

    snapshot = W.spot_cancel_snapshot(
        desk, selection(venue)
    )

    target = target_group(snapshot)

    prepared = W.prepare_spot_cancellation(
        desk,
        {
            **selection(venue),
            "symbol": target["symbol"],
            "side": target["side"],
        },
    )

    assert prepared["operation"] == "spot_cancel_orders"

    assert prepared["_web_spot_cancel_snapshot"][
        "order_ids"
    ] == ("101", "102")

    assert all(
        call.args[0]["operation"] == "orders"
        for call in desk.execute.call_args_list
    )


def test_actual_adapter_changed_ids_block_write(venue):
    module, rows, read, fetch = venue

    desk = make_desk(venue)

    snapshot = W.spot_cancel_snapshot(
        desk, selection(venue)
    )

    target = target_group(snapshot)

    prepared = W.prepare_spot_cancellation(
        desk,
        {
            **selection(venue),
            "symbol": target["symbol"],
            "side": target["side"],
        },
    )

    if module is HL:
        rows[0]["order_id"] = 999
    else:
        rows[0]["orderId"] = "999"

    outcome, result, verification = (
        W.execute_confirmed_spot_cancellation(
            desk, prepared
        )
    )

    assert outcome == "changed"
    assert result is None
    assert verification is None

    assert all(
        call.args[0]["operation"] == "orders"
        for call in desk.execute.call_args_list
    )


def test_actual_adapter_duplicate_ids_rejected(venue):
    module, rows, read, fetch = venue

    if module is HL:
        rows[2]["order_id"] = rows[0]["order_id"]
    else:
        rows[2]["orderId"] = rows[0]["orderId"]

    desk = make_desk(venue)

    with pytest.raises(ValueError):
        W.spot_cancel_snapshot(
            desk, selection(venue)
        )

    desk.execute.assert_called_once()


def test_actual_adapter_empty_orders(venue):
    module, rows, read, fetch = venue

    rows.clear()

    result = checked_response(venue)

    assert result.open_order_count == 0
    assert W.spot_canonical_order_ids(result) == {}

    assert W.spot_cancel_snapshot(
        make_desk(venue),
        selection(venue),
    ) == {}


def test_actual_adapter_preserves_other_order_groups(venue):
    module, rows, read, fetch = venue

    desk = make_desk(venue)

    before = W.spot_cancel_snapshot(
        desk, selection(venue)
    )

    target = target_group(before)

    protected = {
        key: group
        for key, group in before.items()
        if key != (target["symbol"], target["side"])
    }

    # Simulate the exchange removing only the selected
    # orders. No cancellation endpoint is invoked.
    del rows[:2]

    after = W.spot_cancel_snapshot(
        desk, selection(venue)
    )

    assert after == protected


def test_actual_adapter_missing_raw_record_blocks_scope(venue):
    result = checked_response(venue)

    result.data["orders"].pop()

    desk = make_desk(venue)
    desk.execute.side_effect = None
    desk.execute.return_value = result

    with pytest.raises(ValueError):
        W.spot_cancel_snapshot(
            desk, selection(venue)
        )

    desk.execute.assert_called_once()


def test_actual_adapter_missing_raw_id_blocks_scope(venue):
    result = checked_response(venue)

    result.data["orders"][0].pop("order_id")

    desk = make_desk(venue)
    desk.execute.side_effect = None
    desk.execute.return_value = result

    with pytest.raises(ValueError):
        W.spot_cancel_snapshot(
            desk, selection(venue)
        )

    desk.execute.assert_called_once()


@pytest.mark.parametrize(
    "defect",
    [
        "legacy_groups",
        "legacy_groups_with_raw_records",
        "empty_missing_data",
        "empty_missing_orders",
        "empty_hidden_orders",
        "embedded_ids_without_raw_records",
    ],
)
def test_real_exchange_never_uses_legacy_fallback(
    venue, defect
):
    from types import SimpleNamespace

    result = checked_response(venue)

    if defect in {
        "legacy_groups",
        "legacy_groups_with_raw_records",
    }:
        result = replace(result, order_groups=[
            SimpleNamespace(
                symbol=group.symbol,
                side=group.side,
                count=group.order_count,
                order_ids=tuple(
                    str(index + 1)
                    for index in range(group.order_count)
                ),
                total_size=group.total_size,
                vwap=group.vwap,
                min_price=group.min_price,
                max_price=group.max_price,
            )
            for group in result.order_groups
        ])

        if defect == "legacy_groups":
            result = replace(result, data={})

    elif defect == "empty_missing_data":
        result = replace(result, order_groups=[])
        result = replace(result, open_order_count=0)
        result = replace(result, data=None)

    elif defect == "empty_missing_orders":
        result = replace(result, order_groups=[])
        result = replace(result, open_order_count=0)
        result = replace(result, data={})

    elif defect == "empty_hidden_orders":
        result = replace(result, order_groups=[])
        result = replace(result, open_order_count=0)

    elif defect == "embedded_ids_without_raw_records":
        result = replace(result, order_groups=[
            SimpleNamespace(
                symbol=group.symbol,
                side=group.side,
                order_count=group.order_count,
                order_ids=tuple(
                    str(index + 1)
                    for index in range(group.order_count)
                ),
                total_size=group.total_size,
                vwap=group.vwap,
                min_price=group.min_price,
                max_price=group.max_price,
            )
            for group in result.order_groups
        ])

        result = replace(result, data={})

    desk = make_desk(venue)
    desk.execute.side_effect = None
    desk.execute.return_value = result

    with pytest.raises(ValueError):
        W.spot_cancel_snapshot(
            desk, selection(venue)
        )

    desk.execute.assert_called_once()

    assert (
        desk.execute.call_args.args[0]["operation"]
        == "orders"
    )


def test_real_exchange_rejects_malformed_fresh_snapshot(
    venue
):
    before = checked_response(venue)
    desk = make_desk(venue)

    snapshot = W.spot_cancel_snapshot(
        desk, selection(venue)
    )

    target = target_group(snapshot)

    prepared = W.prepare_spot_cancellation(
        desk,
        {
            **selection(venue),
            "symbol": target["symbol"],
            "side": target["side"],
        },
    )

    before = replace(before, data={})

    desk.execute.reset_mock()
    desk.execute.side_effect = None
    desk.execute.return_value = before

    outcome, result, verification = (
        W.execute_confirmed_spot_cancellation(
            desk, prepared
        )
    )

    assert outcome == "unavailable"
    assert result is None
    assert verification is None

    desk.execute.assert_called_once()

    assert (
        desk.execute.call_args.args[0]["operation"]
        == "orders"
    )


def test_actual_exchange_registered_for_strict_contract(
    venue
):
    assert (
        venue[0].name
        in W.CANONICAL_SPOT_CANCEL_EXCHANGES
    )
