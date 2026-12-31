from types import SimpleNamespace

import pytest

from plugins.trade.agents import x_hyperliquid_agent as H


def row(coin, oid, side="B", reduce_only=False):
    return {
        "coin": coin,
        "oid": oid,
        "side": side,
        "sz": "1",
        "limitPx": "100",
        "reduceOnly": reduce_only,
    }


@pytest.mark.parametrize(
    "route, dex",
    [
        ("BTC", ""),
        ("xyz:SP500", "xyz"),
    ],
)
@pytest.mark.parametrize(
    "scenario",
    [
        "success",
        "changed_ids",
        "malformed_before",
        "malformed_after",
        "protected_missing",
        "remaining_target",
    ],
)
def test_confirmed_route_cancel(
    monkeypatch, route, dex, scenario
):
    target = row(route, 101)
    protected = row(route, 999, side="A", reduce_only=True)

    unrelated = row(
        "ETH" if not dex else f"{dex}:OTHER",
        888,
    )

    before = [target, protected, unrelated]
    after = [protected, unrelated]

    if scenario == "changed_ids":
        before = [row(route, 102), protected, unrelated]

    elif scenario == "malformed_before":
        before = {}

    elif scenario == "malformed_after":
        after = {}

    elif scenario == "protected_missing":
        after = [unrelated]

    elif scenario == "remaining_target":
        after = [target, protected, unrelated]

    snapshots = [before, after]
    reads = []
    writes = []
    clients = []

    def post(payload):
        reads.append(dict(payload))

        assert payload["type"] == "frontendOpenOrders"
        assert payload.get("dex", "") == dex

        return snapshots.pop(0)

    def bulk_cancel(requests):
        writes.extend(requests)

        assert requests == [
            {"coin": route, "oid": 101}
        ]

        return {"mock": True}

    def client(account, requested_route):
        clients.append(requested_route)
        return SimpleNamespace(bulk_cancel=bulk_cancel)

    monkeypatch.setattr(
        H, "_post_info", post
    )

    monkeypatch.setattr(
        H, "_lookup_credentials",
        lambda alias: ("wallet", "secret"),
    )

    monkeypatch.setattr(
        H, "_build_management_exchange_client", client
    )

    monkeypatch.setattr(
        H, "_cancel_response_statuses",
        lambda response, count: (True, count, ""),
    )

    result = H._execute_cancel_order_group(
        "test",
        {
            "symbol": route,
            "side": "buy",
            "classification": "entry_limit",
            "order_ids": [101],
            "confirmed_route_scope": True,
        },
    )

    assert result.data["route"] == route

    assert len(writes) <= 1

    if scenario in {"changed_ids", "malformed_before"}:
        assert not result.success
        assert not writes
        assert not clients
        assert len(reads) == 1
        assert result.data["write_attempted"] is False
        return

    assert len(writes) == 1
    assert len(reads) == 2
    assert clients == [route]

    if scenario == "success":
        assert result.success
        assert result.cancel_group.verified is True
        assert result.cancel_group.confirmed_absent_count == 1

    elif scenario == "malformed_after":
        assert not result.success
        assert result.data["verification_complete"] is False

    else:
        assert not result.success
        assert result.cancel_group.verified is False


@pytest.mark.parametrize(
    "route, expected_dexs",
    [
        ("BTC", None),
        ("xyz:SP500", ["xyz"]),
    ],
)
def test_route_specific_sdk_client(
    monkeypatch, route, expected_dexs
):
    calls = []

    monkeypatch.setattr(
        H, "_lookup_credentials",
        lambda alias: ("wallet", "secret"),
    )

    monkeypatch.setattr(
        H.Account, "from_key",
        lambda secret: object(),
    )

    def exchange(**kwargs):
        calls.append(kwargs)

        return SimpleNamespace(
            info=SimpleNamespace(
                coin_to_asset={route: 123},
                name_to_coin={route: route},
            ),
        )

    monkeypatch.setattr(H, "Exchange", exchange)

    H._build_management_exchange_client(
        "test", route
    )

    assert len(calls) == 1
    assert calls[0]["perp_dexs"] == expected_dexs



def test_scoped_cancellation_coordinator(monkeypatch):
    from contextlib import nullcontext

    from plugins.exchange import exchange_aggregates as E

    route = "xyz:SP500"

    accounts = [
        E.Account("a", "a"),
        E.Account("b", "b"),
    ]

    groups = []

    for account in accounts:
        groups.append((
            account,
            {
                "symbol": route,
                "side": "buy",
                "classification": "entry_limit",
                "display_type": "LIMIT",
                "reduce_only": False,
                "order_count": 1,
                "total_size": "1",
                "vwap": "100",
                "min_price": "100",
                "max_price": "100",
                "order_ids": [101],
            },
        ))

    group = E.OrderGroup(
        route, route, "buy",
        "entry_limit", "LIMIT", False,
        groups,
    )

    reads = []
    writes = []
    coordinator_requests = []

    snapshots = {
        "wallet-a": [[]],
        "wallet-b": [
            [row(route, 101)],
            [],
        ],
    }

    def post(payload):
        reads.append(dict(payload))

        assert payload["type"] == "frontendOpenOrders"
        assert payload["dex"] == "xyz"

        return snapshots[payload["user"]].pop(0)

    def invoke(request):
        coordinator_requests.append(dict(request))

        assert request["operation"] == "cancel_order_group"
        assert request["confirmed_route_scope"] is True

        return H._execute_cancel_order_group(
            request["account"], request
        )

    def bulk_cancel(requests):
        writes.extend(requests)
        return {}

    monkeypatch.setattr(H, "_post_info", post)

    monkeypatch.setattr(
        H, "_lookup_credentials",
        lambda alias: (f"wallet-{alias.lower()}", "secret"),
    )

    monkeypatch.setattr(
        H, "_build_management_exchange_client",
        lambda account, symbol: SimpleNamespace(
            bulk_cancel=bulk_cancel
        ),
    )

    monkeypatch.setattr(
        H, "_cancel_response_statuses",
        lambda response, count: (True, count, ""),
    )

    monkeypatch.setattr(
        "plugins.trade.runtime.get_runtime",
        lambda: SimpleNamespace(operation=nullcontext),
    )

    desk = SimpleNamespace(
        list_accounts=lambda exchange: ["a", "b"],
        capabilities=lambda exchange: [
            "positions_orders", "cancel_order_group",
        ],
        supports_confirmed_management_scope=(
            lambda exchange, operation: True
        ),
        execute=invoke,
    )

    result = E.execute_group_cancellation(
        desk, "hyperliquid", accounts, group,
        E.cancellation_fingerprint(group),
    )

    assert len(coordinator_requests) == 2

    assert len(reads) == 3
    assert writes == [{"coin": route, "oid": 101}]

    assert "CONFIRMED_ORDER_SCOPE_CHANGED" in result
    assert "Verified accounts: 1/2" in result
    assert "Accounts attempted: 1" in result
    assert "Accounts skipped: 1" in result


def test_tradedesk_scoped_management_contract():
    from plugins.trade.tradedesk import get_tradedesk

    desk = get_tradedesk()

    assert desk.supports_confirmed_management_scope(
        "hyperliquid", "cancel_order_group"
    )

    assert not desk.supports_confirmed_management_scope(
        "lighter", "cancel_order_group"
    )



def position_row(coin, size, entry="100"):
    return {
        "position": {
            "coin": coin,
            "szi": size,
            "entryPx": entry,
            "unrealizedPnl": "0",
        }
    }


@pytest.mark.parametrize(
    "route, dex, signed_size, side, is_buy",
    [
        ("BTC", "", "1.25", "buy", False),
        ("xyz:SP500", "xyz", "-1.25", "sell", True),
    ],
)
@pytest.mark.parametrize(
    "scenario",
    [
        "success",
        "changed_size",
        "changed_entry",
        "changed_direction",
        "malformed_before",
        "malformed_after",
        "partial",
        "uncertain_write",
    ],
)
def test_confirmed_route_close(
    monkeypatch, route, dex, signed_size,
    side, is_buy, scenario
):
    unrelated = position_row(
        "ETH" if not dex else f"{dex}:OTHER",
        "2",
    )

    before = {
        "assetPositions": [
            position_row(route, signed_size),
            unrelated,
        ],
    }

    after = {"assetPositions": [unrelated]}

    if scenario == "changed_size":
        before["assetPositions"][0] = position_row(
            route, "2" if side == "buy" else "-2"
        )

    elif scenario == "changed_entry":
        before["assetPositions"][0] = position_row(
            route, signed_size, "101"
        )

    elif scenario == "changed_direction":
        before["assetPositions"][0] = position_row(
            route, "-1.25" if side == "buy" else "1.25"
        )

    elif scenario == "malformed_before":
        before = {}

    elif scenario == "malformed_after":
        after = {}

    elif scenario == "partial":
        after["assetPositions"].append(
            position_row(
                route, "0.5" if side == "buy" else "-0.5"
            )
        )

    snapshots = [before, after]
    reads = []
    writes = []

    def post(payload):
        reads.append(dict(payload))

        assert payload["type"] == "clearinghouseState"
        assert payload.get("dex", "") == dex

        return snapshots.pop(0)

    def order(*args, **kwargs):
        writes.append((args, kwargs))

        assert args == (
            route, is_buy, 1.25, 100.0
        )

        assert kwargs["reduce_only"] is True
        assert kwargs["order_type"] == {
            "limit": {"tif": "Ioc"}
        }

        if scenario == "uncertain_write":
            raise TimeoutError("Lost submission response")

        return {}

    monkeypatch.setattr(H, "_post_info", post)

    monkeypatch.setattr(
        H, "_lookup_credentials",
        lambda alias: ("wallet", "secret"),
    )

    monkeypatch.setattr(
        H, "_build_management_exchange_client",
        lambda *args: SimpleNamespace(
            _slippage_price=lambda *a: 100.0,
            order=order,
        ),
    )

    monkeypatch.setattr(
        H, "_classify_close_response",
        lambda response: SimpleNamespace(kind="success"),
    )

    result = H._execute_close_position(
        "test",
        {
            "symbol": route,
            "side": side,
            "expected_close_side": side,
            "expected_close_size": "1.25",
            "expected_close_entry_price": "100",
            "confirmed_route_scope": True,
        },
    )

    if scenario.startswith("changed") or (
        scenario == "malformed_before"
    ):
        assert not result.success
        assert len(reads) == 1
        assert not writes
        assert result.data["write_attempted"] is False

        assert result.error.code == (
            "TARGET_POSITION_UNAVAILABLE"
            if scenario == "malformed_before"
            else "CONFIRMED_POSITION_CHANGED"
        )

        return

    assert len(reads) == 2
    assert len(writes) == 1

    if scenario in {"success", "uncertain_write"}:
        assert result.success
        assert result.position_action.verified is True

    else:
        assert not result.success


def test_scoped_close_coordinator(monkeypatch):
    from contextlib import nullcontext

    from plugins.exchange import exchange_aggregates as E
    from plugins.trade.canonical import CanonicalPosition

    route = "xyz:SP500"
    account = E.Account("a", "a")

    group = E.PositionGroup(
        route, route, "buy", [
            (
                account,
                CanonicalPosition(
                    symbol=route,
                    side="long",
                    size="1.25",
                    entry_price="100",
                    pnl="0",
                ),
            )
        ],
    )

    snapshots = [
        {"assetPositions": [position_row(route, "1.25")]},
        {"assetPositions": []},
    ]

    reads = []
    writes = []
    calls = []

    def post(payload):
        reads.append(payload)
        assert payload["type"] == "clearinghouseState"
        assert payload["dex"] == "xyz"
        return snapshots.pop(0)

    def order(*args, **kwargs):
        writes.append((args, kwargs))
        return {}

    def execute(request):
        calls.append(request)
        assert request["operation"] == "close_position"
        assert request["confirmed_route_scope"] is True

        return H._execute_close_position(
            request["account"], request
        )

    monkeypatch.setattr(H, "_post_info", post)

    monkeypatch.setattr(
        H, "_lookup_credentials",
        lambda alias: ("wallet", "secret"),
    )

    monkeypatch.setattr(
        H, "_build_management_exchange_client",
        lambda *args: SimpleNamespace(
            _slippage_price=lambda *a: 100.0,
            order=order,
        ),
    )

    monkeypatch.setattr(
        H, "_classify_close_response",
        lambda response: SimpleNamespace(kind="success"),
    )

    monkeypatch.setattr(
        E, "get_runtime",
        lambda: SimpleNamespace(operation=nullcontext),
    )

    desk = SimpleNamespace(
        list_accounts=lambda exchange: ["a"],
        capabilities=lambda exchange: [
            "positions_orders", "close_position",
        ],
        supports_confirmed_management_scope=(
            lambda exchange, operation: True
        ),
        execute=execute,
    )

    result = E.execute_position_operation(
        desk, "hyperliquid", [account], group,
        E.position_fingerprint(group),
        "close_position",
    )

    assert len(calls) == 1
    assert len(reads) == 2
    assert len(writes) == 1
    assert "Verified closed accounts: 1/1" in result


def test_scoped_close_contract():
    from plugins.trade.tradedesk import get_tradedesk

    desk = get_tradedesk()

    assert desk.supports_confirmed_management_scope(
        "hyperliquid", "close_position"
    )

    assert not desk.supports_confirmed_management_scope(
        "lighter", "close_position"
    )
