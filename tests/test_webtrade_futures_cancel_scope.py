"""Futures cancellation scope protection."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import webtrade as W


def group(
    symbol="BTCUSD",
    side="buy",
    kind="LIMIT",
    classification="entry_limit",
    reduce_only=False,
    count=2,
):
    return SimpleNamespace(
        symbol=symbol,
        side=side,
        display_type=kind,
        classification=classification,
        reduce_only=reduce_only,
        order_count=count,
        order_ids=["a", "b"],
        total_size="0.2",
        vwap="50000",
        min_price="49000",
        max_price="51000",
    )


def selection(exchange="example"):
    return {
        "exchange": exchange,
        "account": "account1",
        "chain": "",
    }


def form(side="buy", exchange="example"):
    return {
        **selection(exchange),
        "symbol": "BTCUSD",
        "side": side,
        "order_type": "" if exchange == "mt5" else "LIMIT",
    }


def environment(rows, exchange="example"):

    state = SimpleNamespace(
        success=True,
        operation="positions_orders",
        exchange=exchange,
        account="account1",
        order_groups=list(rows),
        open_order_count=sum(
            row.order_count for row in rows
        ),
        data={
            "pending_orders": [
                {
                    "symbol": "BTCUSD",
                    "side": "buy",
                    "ticket": 201,
                    "type": "BUY_LIMIT",
                },
                {
                    "symbol": "BTCUSD",
                    "side": "sell",
                    "ticket": 202,
                    "type": "SELL_LIMIT",
                },
            ],
        },
    )

    writes = []

    desk = Mock()

    desk.list_exchanges.return_value = [exchange]
    desk.list_accounts.return_value = ["account1"]

    desk.capabilities.return_value = [
        "positions_orders",
        "cancel_orders",
        "cancel_order_group",
    ]

    def execute(request):

        if request["operation"] == "positions_orders":
            return state

        writes.append(dict(request))

        count = 1 if exchange == "mt5" else 2

        return SimpleNamespace(
            success=True,
            operation="cancel_order_group",
            exchange=exchange,
            account="account1",
            cancel_group=SimpleNamespace(
                symbol=request["symbol"],
                side=request["side"],
                targeted_order_count=count,
                cancelled_order_count=count,
                confirmed_absent_count=count,
                remaining_target_count=0,
                verified=True,
                partial=False,
                status="success",
            ),
        )

    desk.execute.side_effect = execute

    return desk, state, writes


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_opposite_pending_order_blocks_preview(side):

    desk, state, writes = environment([
        group(side="buy"),
        group(side="sell"),
    ])

    with pytest.raises(ValueError, match="scope"):
        W.prepare_group_cancellation(
            desk, form(side)
        )

    assert writes == []


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_opposite_pending_order_appears_after_preview(side):

    opposite = "sell" if side == "buy" else "buy"

    desk, state, writes = environment([
        group(side=side)
    ])

    request, count = W.prepare_group_cancellation(
        desk, form(side)
    )

    assert count == 2

    state.order_groups.append(
        group(side=opposite)
    )

    state.open_order_count += 2

    heading, response = W.execute_group_cancellation(
        desk, request
    )

    assert "changed" in heading.lower()
    assert response is None
    assert writes == []


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_unrelated_instrument_cancellation_allowed(side):

    opposite = "sell" if side == "buy" else "buy"

    desk, state, writes = environment([
        group(side=side),
        group(symbol="ETHUSD", side=opposite),
    ])

    request, count = W.prepare_group_cancellation(
        desk, form(side)
    )

    assert count == 2

    heading, response = W.execute_group_cancellation(
        desk, request
    )

    assert response is not None
    assert len(writes) == 1

    assert writes[0]["symbol"] == "BTCUSD"
    assert writes[0]["side"] == side
    assert writes[0]["dry_run"] is False

    assert "_web_cancel_snapshot" not in writes[0]


@pytest.mark.parametrize(
    "alias",
    ["btcusd", "BTC/USD", "btc/usd"],
)
def test_opposite_symbol_alias_blocked(alias):

    desk, state, writes = environment([
        group(),
        group(symbol=alias, side="sell"),
    ])

    with pytest.raises(ValueError, match="scope"):
        W.prepare_group_cancellation(
            desk, form()
        )

    assert writes == []


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize(
    "kind,classification",
    [
        ("STOP", "stop_loss"),
        ("TP", "take_profit"),
    ],
)
def test_protective_order_scope_blocked(
    side, kind, classification
):

    desk, state, writes = environment([
        group(),
        group(
            side=side,
            kind=kind,
            classification=classification,
            reduce_only=True,
        ),
    ])

    with pytest.raises(ValueError, match="scope"):
        W.prepare_group_cancellation(
            desk, form()
        )

    assert writes == []


def test_duplicate_same_side_group_blocked():

    desk, state, writes = environment([
        group(),
        group(),
    ])

    with pytest.raises(ValueError):
        W.prepare_group_cancellation(
            desk, form()
        )

    assert writes == []


@pytest.mark.parametrize(
    "count",
    [0, -1, True, "2", None],
)
def test_invalid_group_count_fails_closed(count):

    assert not W.non_mt5_cancellation_scope_safe(
        [group(count=count)],
        "BTCUSD",
        "buy",
    )


def test_hedged_cancellation_controls_disabled():

    desk, state, writes = environment([
        group(side="buy"),
        group(side="sell"),
    ])

    html = W.cancellation_controls(
        SimpleNamespace(csrf="synthetic-csrf"),
        desk,
        selection(),
    )

    assert "Cancellation unavailable" in html

    assert "/futures/cancel-preview" not in html

    assert writes == []


def test_unhedged_cancellation_controls_enabled():

    desk, state, writes = environment([
        group(),
        group(symbol="ETHUSD", side="sell"),
    ])

    html = W.cancellation_controls(
        SimpleNamespace(csrf="synthetic-csrf"),
        desk,
        selection(),
    )

    assert html.count(
        "/futures/cancel-preview"
    ) == 2

    assert writes == []


@pytest.mark.parametrize(
    "side,ticket",
    [
        ("buy", "201"),
        ("sell", "202"),
    ],
)
def test_mt5_hedged_pending_orders_preserved(side, ticket):

    desk, state, writes = environment(
        [
            group(side="buy"),
            group(side="sell"),
        ],
        exchange="mt5",
    )

    request, count = W.prepare_group_cancellation(
        desk, form(side, "mt5")
    )

    assert count == 1
    assert request["tickets"] == [ticket]

    heading, response = W.execute_group_cancellation(
        desk, request
    )

    assert response is not None
    assert len(writes) == 1

    assert writes[0]["tickets"] == [ticket]
    assert writes[0]["side"] == side
    assert writes[0]["dry_run"] is False


def test_mt5_hedged_cancellation_controls_enabled():

    desk, state, writes = environment(
        [
            group(side="buy"),
            group(side="sell"),
        ],
        exchange="mt5",
    )

    html = W.cancellation_controls(
        SimpleNamespace(csrf="synthetic-csrf"),
        desk,
        selection("mt5"),
    )

    assert html.count(
        "/futures/cancel-preview"
    ) == 2

    assert "Cancellation unavailable" not in html
    assert writes == []



def ondo_web_environment():
    row = group()
    row.exchange_instrument = "BTC-USD.P"

    desk, state, writes = environment(
        [row], exchange="ondoperps"
    )

    return desk, state, writes, row


def test_ondo_web_exact_id_forwarding():
    desk, state, writes, row = (
        ondo_web_environment()
    )

    request, count = W.prepare_group_cancellation(
        desk, form(exchange="ondoperps")
    )

    assert count == 2

    message, result = W.execute_group_cancellation(
        desk, request
    )

    assert len(writes) == 1

    assert writes[0]["symbol"] == "BTC-USD.P"
    assert writes[0]["order_ids"] == ["a", "b"]
    assert writes[0]["dry_run"] is False

    assert "_web_cancel_snapshot" not in writes[0]

    assert result.verified
    assert message == "Cancellation verified"


def test_ondo_web_replacement_blocks_write():
    desk, state, writes, row = (
        ondo_web_environment()
    )

    request, count = W.prepare_group_cancellation(
        desk, form(exchange="ondoperps")
    )

    row.order_ids = ["a", "replacement"]

    message, result = W.execute_group_cancellation(
        desk, request
    )

    assert writes == []
    assert result is None
    assert "scope changed" in message.lower()


@pytest.mark.parametrize(
    "ids",
    [
        None,
        [],
        ["a"],
        ["a", "a"],
        ["a", None],
        ["a", " b"],
    ],
)
def test_ondo_web_invalid_ids_block_confirmation(ids):
    desk, state, writes, row = (
        ondo_web_environment()
    )

    row.order_ids = ids

    with pytest.raises(ValueError):
        W.prepare_group_cancellation(
            desk, form(exchange="ondoperps")
        )

    assert writes == []


def test_ondo_web_native_market_change_blocks_write():
    desk, state, writes, row = (
        ondo_web_environment()
    )

    request, count = W.prepare_group_cancellation(
        desk, form(exchange="ondoperps")
    )

    row.exchange_instrument = "BTC-USDC.P"

    message, result = W.execute_group_cancellation(
        desk, request
    )

    assert writes == []
    assert result is None
