from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from plugins.exchange import exchange_aggregates as E
from plugins.trade.agents import x_arcus_agent as A


@pytest.mark.parametrize(
    "error_code, expected_accounts",
    [
        ("INVALID_API_KEY", ["a", "b"]),
        ("ARCUS_RATE_LIMITED", ["a"]),
    ],
)
def test_account_error_isolation(
    error_code, expected_accounts
):
    accounts = [
        E.Account("a", "a"),
        E.Account("b", "b"),
    ]

    row = {
        "symbol": "HYPE",
        "exchange_instrument": "PERP_HYPE_USDC",
        "side": "sell",
        "classification": "entry_limit",
        "display_type": "SELL LIMIT",
        "reduce_only": False,
        "order_count": 1,
        "total_size": "10",
        "vwap": "75",
        "min_price": "75",
        "max_price": "75",
        "order_ids": [123],
    }

    group = E.OrderGroup(
        "HYPE",
        "PERP_HYPE_USDC",
        "sell",
        "entry_limit",
        "SELL LIMIT",
        False,
        [(a, dict(row)) for a in accounts],
    )

    reads = []
    writes = []

    def execute(request):
        alias = request["account"]

        if request["operation"] == "positions_orders":
            reads.append(alias)

            return SimpleNamespace(
                success=True,
                positions=[],
                order_groups=[dict(row)],
                data={},
                open_order_count=1,
                error=None,
            )

        assert request["operation"] == "cancel_order_group"
        assert alias not in writes

        writes.append(alias)

        if alias == "a":
            return SimpleNamespace(
                success=False,
                cancel_group=None,
                error=SimpleNamespace(code=error_code),
            )

        return SimpleNamespace(
            success=True,
            error=None,
            cancel_group=SimpleNamespace(
                requested_cancel_count=1,
                targeted_order_count=1,
                cancelled_order_count=1,
                remaining_target_count=0,
                verified=True,
            ),
        )

    desk = SimpleNamespace(
        list_accounts=lambda exchange: ["a", "b"],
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
            accounts,
            group,
            E.cancellation_fingerprint(group),
        )

    assert writes == expected_accounts
    assert reads == expected_accounts
    assert error_code in result

    if error_code == "INVALID_API_KEY":
        assert "Verified accounts: 1/2" in result
        assert "Execution stopped" not in result
    else:
        assert "Execution stopped" in result


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"orders": None},
        {"orders": {}},
        {"orders": [None]},
    ],
)
def test_arcus_rejects_malformed_order_data(
    monkeypatch, payload
):
    monkeypatch.setattr(
        A, "_public_get",
        lambda *args, **kwargs: payload,
    )

    with pytest.raises(
        RuntimeError,
        match="ARCUS_OPEN_ORDERS_INVALID",
    ):
        A._fetch_open_orders_for_account({})


def test_arcus_accepts_valid_empty_orders(monkeypatch):
    monkeypatch.setattr(
        A, "_public_get",
        lambda *args, **kwargs: {"orders": []},
    )

    assert A._fetch_open_orders_for_account({}) == []


@pytest.mark.parametrize(
    "delayed, expected_reads",
    [
        (False, 2),
        (True, 3),
    ],
)
def test_arcus_minimal_verification_reads(
    monkeypatch, delayed, expected_reads
):
    row = {
        "orderId": "oid-1",
        "side": "buy",
    }

    snapshots = [[row]]

    if delayed:
        snapshots.append([row])

    snapshots.append([])

    reads = []
    writes = []
    waits = []

    def fetch(credentials):
        reads.append(True)
        return snapshots.pop(0)

    def submit(*args, **kwargs):
        writes.append(True)
        return {}

    monkeypatch.setattr(
        A, "_lookup_credentials",
        lambda account: {"account": account},
    )

    monkeypatch.setattr(
        A, "_resolve_market",
        lambda symbol: {"market_id": 1},
    )

    monkeypatch.setattr(
        A, "_identity_from_market",
        lambda market, symbol: symbol,
    )

    monkeypatch.setattr(
        A, "_row_market_symbol",
        lambda row: "BTC-USD",
    )

    monkeypatch.setattr(
        A, "_symbol_matches_identity",
        lambda *args: True,
    )

    monkeypatch.setattr(
        A, "_fetch_open_orders_for_account", fetch
    )

    monkeypatch.setattr(
        A, "_submit_batch_cancel", submit
    )

    monkeypatch.setattr(
        A.time, "sleep", lambda delay: waits.append(delay)
    )

    result = A._cancel_order_group({
        "account": "test",
        "symbol": "BTC-USD",
        "side": "buy",
    })

    assert result.success
    assert result.cancel_group.verified is True
    assert len(writes) == 1
    assert len(reads) == expected_reads

    assert waits == ([2] if delayed else [])



@pytest.mark.parametrize(
    "changed, agent_verified, expected_reads, expected_writes",
    [
        (False, True, 1, 1),
        (False, False, 2, 1),
        (True, False, 1, 0),
    ],
)
def test_lean_position_close(
    changed, agent_verified,
    expected_reads, expected_writes,
):
    from dataclasses import replace
    from plugins.trade.canonical import CanonicalPosition

    account = E.Account("a", "a")

    row = CanonicalPosition(
        symbol="BTC",
        side="long",
        size="0.001",
        entry_price="45000",
        pnl="0",
    )

    group = E.PositionGroup(
        "BTC", "BTC", "buy",
        [(account, row)],
    )

    live = replace(row, size="0.002") if changed else row

    reads = []
    writes = []

    def execute(request):
        if request["operation"] == "positions_orders":
            reads.append(dict(request))

            return SimpleNamespace(
                success=True,
                positions=[] if writes else [live],
                order_groups=[],
                data={},
                open_order_count=0,
                error=None,
            )

        assert request["operation"] == "close_position"
        assert not writes
        assert request["expected_close_size"] == "0.001"

        writes.append(dict(request))

        return SimpleNamespace(
            success=True,
            operation="close_position",
            exchange="hyperliquid",
            account="a",
            error=None,
            position_action=SimpleNamespace(
                operation="close_position",
                symbol="BTC",
                verified=agent_verified,
                status="success" if agent_verified else "unknown",
                current_side="long",
                current_size="0.001",
            ),
        )

    desk = SimpleNamespace(
        list_accounts=lambda exchange: ["a"],
        capabilities=lambda exchange: [
            "positions_orders", "close_position",
        ],
        execute=execute,
    )

    with patch.object(
        E, "get_runtime",
        return_value=SimpleNamespace(operation=nullcontext),
    ):
        result = E.execute_position_operation(
            desk,
            "hyperliquid",
            [account],
            group,
            E.position_fingerprint(group),
            "close_position",
        )

    assert len(reads) == expected_reads
    assert len(writes) == expected_writes

    if changed:
        assert "Accounts skipped: 1" in result
    else:
        assert "Verified closed accounts: 1/1" in result


def test_permanent_read_error_not_retried():
    calls = []

    def execute(request):
        calls.append(request)
        return SimpleNamespace(
            success=False,
            error=SimpleNamespace(
                code="INVALID_API_KEY"
            ),
        )

    desk = SimpleNamespace(execute=execute)

    with patch("time.sleep") as sleep:
        E.read_account_snapshot(
            desk, "raydium",
            E.Account("a", "a"),
            coverage="orders",
        )

    assert len(calls) == 1
    sleep.assert_not_called()


def test_protection_uses_confirmed_snapshot():
    from plugins.trade.canonical import CanonicalPosition

    account = E.Account("a", "a")

    group = E.PositionGroup(
        "BTC", "BTC", "buy",
        [
            (
                account,
                CanonicalPosition(
                    symbol="BTC",
                    side="long",
                    size="0.001",
                    entry_price="45000",
                    pnl="0",
                ),
            )
        ],
    )

    def unexpectedly_read(request):
        pytest.fail("Coordinator submitted a redundant read")

    desk = SimpleNamespace(
        list_accounts=lambda exchange: ["a"],
        capabilities=lambda exchange: ["set_tp"],
        execute=unexpectedly_read,
    )

    with patch.object(
        E, "execute_protection",
        return_value="Protection result",
    ) as protection:
        result = E.execute_position_operation(
            desk,
            "hyperliquid",
            [account],
            group,
            E.position_fingerprint(group),
            "set_tp",
            "55000",
        )

    protection.assert_called_once_with(
        desk, "hyperliquid", group,
        "set_tp", "55000",
    )

    assert result == "Protection result"
