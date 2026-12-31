from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

from plugins.exchange import exchange_aggregates as E


A = E.Account("account-a", "account-a")
B = E.Account("account-b", "account-b")

ORDER = {
    "symbol": "HYPE",
    "exchange_instrument": "PERP_HYPE_USDC",
    "side": "sell",
    "classification": "entry_limit",
    "display_type": "SELL LIMIT",
    "reduce_only": False,
    "order_count": 2,
    "total_size": "10",
    "vwap": "75",
    "min_price": "70",
    "max_price": "80",
    "order_ids": [123, 456],
}

POSITION = {
    "symbol": "HYPE",
    "side": "short",
    "size": "118.03",
    "entry_price": "70.4481",
}


def order_group():
    return E.OrderGroup(
        "HYPE",
        "PERP_HYPE_USDC",
        "sell",
        "entry_limit",
        "SELL LIMIT",
        False,
        [(A, dict(ORDER))],
    )


def position_group():
    return E.PositionGroup(
        "HYPE",
        "HYPE",
        "sell",
        [(A, dict(POSITION))],
    )


def response(positions=None, orders=None, success=True):
    return SimpleNamespace(
        success=success,
        positions=positions,
        order_groups=orders,
        data=None,
        open_order_count=2 if orders else 0,
        error=None,
    )


def test_confirmed_account_selection():
    assert E.confirmed_accounts(
        [A, B], order_group()
    ) == [A]


def test_unrelated_order_failure_does_not_block():
    group = order_group()

    snap = E.ExchangeSnapshot(
        "raydium",
        [A, B],
        [],
        [group],
        [],
        [B],
    )

    assert E.cancellation_scope_safe(snap, group)


def test_confirmed_order_failure_blocks():
    group = order_group()

    snap = E.ExchangeSnapshot(
        "raydium",
        [A, B],
        [],
        [group],
        [],
        [A],
    )

    assert not E.cancellation_scope_safe(snap, group)


def test_protective_order_scope_ambiguity_blocks():
    group = order_group()

    protective = E.OrderGroup(
        "HYPE",
        "PERP_HYPE_USDC",
        "sell",
        "take_profit",
        "TAKE PROFIT",
        True,
        [(A, {
            **ORDER,
            "classification": "take_profit",
            "reduce_only": True,
        })],
    )

    snap = E.ExchangeSnapshot(
        "raydium",
        [A, B],
        [],
        [group, protective],
        [],
        [],
    )

    assert not E.cancellation_scope_safe(snap, group)


def test_unrelated_position_failure_does_not_block():
    group = position_group()

    snap = E.ExchangeSnapshot(
        "blinktest",
        [A, B],
        [group],
        [],
        [B],
        [],
    )

    E.validate_group(snap, group)


def test_raydium_dispatches_existing_agent_contract():
    group = order_group()
    requests = []

    def execute(request):
        requests.append(dict(request))

        assert request["account"] == A.alias

        if request["operation"] == "positions_orders":
            return response(
                positions=[],
                orders=[dict(ORDER)]
            )

        assert request["operation"] == "cancel_order_group"

        return SimpleNamespace(
            success=True,
            cancel_group=SimpleNamespace(
                requested_cancel_count=2,
                targeted_order_count=2,
                cancelled_order_count=2,
                remaining_target_count=0,
                verified=True,
            ),
        )

    desk = SimpleNamespace(
        list_accounts=lambda exchange: [
            A.alias, B.alias
        ],
        capabilities=lambda exchange: [
            "positions_orders",
            "cancel_order_group",
        ],
        execute=execute,
    )

    runtime = SimpleNamespace(operation=nullcontext)

    with patch(
        "plugins.trade.runtime.get_runtime",
        return_value=runtime,
    ):
        result = E.execute_group_cancellation(
            desk,
            "raydium",
            [A, B],
            group,
            E.cancellation_fingerprint(group),
        )

    writes = [
        r for r in requests
        if r["operation"] == "cancel_order_group"
    ]

    assert len(writes) == 1
    assert writes[0]["symbol"] == "HYPE"
    assert writes[0]["side"] == "sell"
    assert writes[0]["order_type"] == "SELL LIMIT"
    assert writes[0]["dry_run"] is False
    assert "Verified accounts: 1/1" in result


def test_blinktest_closes_only_confirmed_account():
    group = position_group()
    requests = []
    closed = False

    def execute(request):
        nonlocal closed

        requests.append(dict(request))

        assert request["account"] == A.alias

        if request["operation"] == "positions_orders":
            return response(
                positions=[] if closed else [dict(POSITION)],
                orders=[],
            )

        assert request["operation"] == "close_position"

        closed = True
        return SimpleNamespace(success=True)

    desk = SimpleNamespace(
        list_accounts=lambda exchange: [
            A.alias, B.alias
        ],
        capabilities=lambda exchange: [
            "positions_orders",
            "close_position",
        ],
        execute=execute,
    )

    runtime = SimpleNamespace(operation=nullcontext)

    with patch.object(
        E, "get_runtime", return_value=runtime
    ):
        result = E.execute_position_operation(
            desk,
            "blinktest",
            [A, B],
            group,
            E.position_fingerprint(group),
            "close_position",
        )

    writes = [
        r for r in requests
        if r["operation"] == "close_position"
    ]

    assert len(writes) == 1
    assert writes[0]["expected_position_size"] == "118.03"

    assert "Verified closed accounts: 1/1" in result


def test_confirmed_unavailable_account_never_writes():
    group = position_group()
    requests = []

    def execute(request):
        requests.append(dict(request))

        assert request["account"] == A.alias
        assert request["operation"] == "positions_orders"

        return response(success=False)

    desk = SimpleNamespace(
        list_accounts=lambda exchange: [
            A.alias, B.alias
        ],
        capabilities=lambda exchange: [
            "positions_orders",
            "close_position",
        ],
        execute=execute,
    )

    runtime = SimpleNamespace(operation=nullcontext)

    with patch.object(
        E, "get_runtime", return_value=runtime
    ), patch("time.sleep"):
        result = E.execute_position_operation(
            desk,
            "blinktest",
            [A, B],
            group,
            E.position_fingerprint(group),
            "close_position",
        )

    assert len(requests) == 3
    assert "Position coverage is incomplete" in result
    assert "account-a" in result


def test_real_order_change_blocks_cancellation():
    group = order_group()
    requests = []

    def execute(request):
        requests.append(dict(request))

        assert request["operation"] == "positions_orders"

        return response(
            positions=[],
            orders=[{
                **ORDER,
                "order_ids": [123, 999],
            }],
        )

    desk = SimpleNamespace(
        list_accounts=lambda exchange: [
            A.alias, B.alias
        ],
        capabilities=lambda exchange: [
            "positions_orders",
            "cancel_order_group",
        ],
        execute=execute,
    )

    with patch(
        "plugins.trade.runtime.get_runtime",
        return_value=SimpleNamespace(operation=nullcontext),
    ):
        result = E.execute_group_cancellation(
            desk,
            "raydium",
            [A, B],
            group,
            E.cancellation_fingerprint(group),
        )

    assert "Orders changed" in result
    assert all(
        r["operation"] == "positions_orders"
        for r in requests
    )
