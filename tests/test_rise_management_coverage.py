from decimal import Decimal
from types import SimpleNamespace

import pytest

from plugins.trade.agents import x_rise_agent as R
from plugins.exchange import exchange_aggregates as E


POSITION = {
    "market_id": "1",
    "market_name": "BTC/USDC",
    "size": "0.015",
    "side": 0,
    "avg_entry_price": "45000",
    "mark_price": "46000",
    "unrealized_pnl": "15",
}

MARKETS = {
    "markets": [
        {
            "market_id": "1",
            "active": True,
            "last_price": "46000",
            "config": {
                "name": "BTC/USDC",
                "step_size": "0.001",
                "step_price": "0.1",
                "min_order_size": "0.001",
            },
        },
    ],
}


@pytest.fixture
def api(monkeypatch):
    calls = []

    monkeypatch.setattr(
        R, "_lookup_credentials",
        lambda account: ("wallet", "signer"),
    )

    def portfolio(wallet):
        calls.append("portfolio")
        return {
            "data": {
                "positions": [dict(POSITION)]
            }
        }

    def markets():
        calls.append("markets")
        return MARKETS

    def protection(wallet):
        calls.append("protection")
        return {"data": {"orders": []}}

    def orders(wallet):
        calls.append("orders")
        return {"data": {"orders": []}}

    def funding(wallet):
        calls.append("funding")
        return {}

    monkeypatch.setattr(R, "_fetch_portfolio", portfolio)
    monkeypatch.setattr(R, "_fetch_markets_payload", markets)
    monkeypatch.setattr(R, "_fetch_tpsl_orders_payload", protection)
    monkeypatch.setattr(R, "_fetch_open_orders_payload", orders)
    monkeypatch.setattr(R, "_fetch_rise_position_funding", funding)

    monkeypatch.setattr(
        R, "_index_tpsl_orders",
        lambda payload, cache: {},
    )

    return calls


def test_complete_snapshot(api):
    result = R._execute_positions_orders("BASED")

    assert result.success
    assert len(result.positions) == 1
    assert E.response_coverage(result) == (True, True)
    assert api.count("portfolio") == 1
    assert api.count("orders") == 1


def test_order_failure_does_not_invalidate_positions(
    api, monkeypatch
):
    def failed(wallet):
        api.append("orders")
        raise RuntimeError("Orders unavailable")

    monkeypatch.setattr(
        R, "_fetch_open_orders_payload", failed
    )

    result = R._execute_positions_orders("BASED")

    assert result.success
    assert len(result.positions) == 1

    assert E.response_coverage(result) == (True, False)
    assert result.data["orders_partial"] is True


def test_funding_failure_does_not_invalidate_positions(
    api, monkeypatch
):
    def failed(wallet):
        raise TimeoutError("Funding unavailable")

    monkeypatch.setattr(
        R, "_fetch_rise_position_funding", failed
    )

    result = R._execute_positions_orders("BASED")

    assert result.success
    assert len(result.positions) == 1
    assert E.response_coverage(result) == (True, True)


def test_protection_failure_remains_fail_closed(
    api, monkeypatch
):
    def failed(wallet):
        raise RuntimeError("Protection unavailable")

    monkeypatch.setattr(
        R, "_fetch_tpsl_orders_payload", failed
    )

    result = R._execute_positions_orders("BASED")

    assert result.success
    assert len(result.positions) == 1

    assert result.data["protection_partial"] is True
    assert result.data["positions_partial"] is True

    management = R._execute_positions_management("BASED")

    assert not management.success


def test_position_management_does_not_fetch_entry_orders(api):
    result = R._execute_positions_management("BASED")

    assert result.success
    assert len(result.positions) == 1

    assert "orders" not in api
    assert api.count("portfolio") == 1


@pytest.mark.parametrize("positions", [
    None,
    {},
    [None],
    [{"market_id": "1"}],
    [dict(POSITION, size="invalid")],
])
def test_malformed_portfolio_never_verifies_flat(
    api, monkeypatch, positions
):
    monkeypatch.setattr(
        R, "_fetch_portfolio",
        lambda wallet: {
            "data": {"positions": positions}
        },
    )

    with pytest.raises(Exception):
        R._rise_position_snapshot(
            "wallet",
            "BTC",
            market={
                "market_id": "1",
                "symbol": "BTC",
            },
        )


def test_missing_positions_field_never_verifies_flat(
    api, monkeypatch
):
    monkeypatch.setattr(
        R, "_fetch_portfolio",
        lambda wallet: {"data": {}},
    )

    with pytest.raises(Exception):
        R._rise_position_snapshot(
            "wallet",
            "BTC",
            market={
                "market_id": "1",
                "symbol": "BTC",
            },
        )


def test_complete_empty_portfolio_verifies_flat(
    api, monkeypatch
):
    monkeypatch.setattr(
        R, "_fetch_portfolio",
        lambda wallet: {
            "data": {"positions": []}
        },
    )

    result = R._rise_position_snapshot(
        "wallet",
        "BTC",
        market={
            "market_id": "1",
            "symbol": "BTC",
        },
    )

    assert result["side"] == "flat"
    assert result["size"] == Decimal("0")
    assert "markets" not in api


def test_resolved_market_is_reused(api):
    result = R._rise_position_snapshot(
        "wallet",
        "BTC",
        market={
            "market_id": "1",
            "symbol": "BTC",
        },
    )

    assert result["size"] == Decimal("0.015")
    assert result["side"] == "long"

    assert api == ["portfolio"]


def test_rate_limit_stops_additional_snapshot_queries(
    api, monkeypatch
):
    def failed():
        api.append("markets")

        exc = RuntimeError("Rate limited")
        exc.status = 429
        raise exc

    monkeypatch.setattr(
        R, "_fetch_markets_payload", failed
    )

    result = R._execute_positions_orders("BASED")

    assert result.data["rate_limited"] is True

    assert "orders" not in api
    assert "protection" not in api
    assert "funding" not in api


def test_coordinator_does_not_retry_rate_limited_snapshot():
    calls = []

    response = SimpleNamespace(
        success=True,
        positions=[],
        order_groups=[],
        data={
            "orders_partial": True,
            "rate_limited": True,
        },
    )

    def execute(request):
        calls.append(request)
        return response

    desk = SimpleNamespace(execute=execute)

    result = E.read_account_snapshot(
        desk,
        "rise",
        E.Account("BASED", "BASED"),
        coverage="orders",
    )

    assert result is response
    assert len(calls) == 1


def test_close_reuses_market_and_price_snapshot(
    api, monkeypatch
):
    snapshots = [
        {"data": {"positions": [dict(POSITION)]}},
        {"data": {"positions": []}},
    ]

    writes = []

    def portfolio(wallet):
        api.append("portfolio")
        return snapshots.pop(0)

    def submit(**kwargs):
        writes.append(kwargs)

        assert kwargs["reduce_only"] is True
        assert kwargs["requested_tif"] == "IOC"

        return (
            SimpleNamespace(success=True, order=None),
            {},
            kwargs["requested_volume"],
            kwargs["requested_price"],
        )

    monkeypatch.setattr(R, "_fetch_portfolio", portfolio)
    monkeypatch.setattr(R, "_submit_rise_limit_order", submit)

    result = R._execute_close_position(
        "BASED",
        {"symbol": "BTC"},
    )

    assert result.success
    assert result.order_state["outcome"] == "CLOSED"

    assert len(writes) == 1
    assert api.count("portfolio") == 2
    assert api.count("markets") == 1
    assert "orders" not in api
    assert "funding" not in api
