"""Offline test helper for authoritative ladder confirmation."""

from copy import deepcopy

from plugins.trade.ladder_math import (
    prepare_futures_ladder_plan,
)


def confirmed_request(agent, request, instrument=None):
    """Prepare a confirmed request using the central engine.

    Exchange metadata must be mocked by the calling test.
    """
    result = deepcopy(request)

    result["operation"] = "ladder"
    result.setdefault("exchange", agent.name)

    if instrument is None:
        instrument = agent.ladder_constraints(result)

    result["confirmed_plan"] = prepare_futures_ladder_plan(
        result, instrument
    )

    return result


def mt5_test_constraints(metadata):
    from decimal import Decimal

    contract = Decimal(str(metadata["contract_size"]))

    def underlying(key):
        return format(
            Decimal(str(metadata[key])) * contract,
            "f",
        )

    return {
        "symbol": metadata["symbol"],
        "contract_size": format(contract, "f"),
        "price_increment": str(metadata["price_increment"]),
        "size_increment": underlying("volume_step"),
        "minimum_size": underlying("volume_min"),
        "maximum_size": underlying("volume_max"),
        "minimum_notional": "0",
        "price_rounding": "nearest",
        "allow_duplicate_prices": True,
    }


def install_mt5_test_planner(desk, metadata):
    from types import SimpleNamespace

    def plan_ladder(request):
        try:
            plan = prepare_futures_ladder_plan(
                request,
                mt5_test_constraints(metadata),
            )
        except ValueError as exc:
            return SimpleNamespace(
                success=False,
                error=SimpleNamespace(message=str(exc)),
            )

        return SimpleNamespace(
            success=True,
            data={"plan": plan},
        )

    desk.plan_ladder.side_effect = plan_ladder


def mt5_test_execution_rejection(request, metadata):
    from types import SimpleNamespace
    from plugins.trade.ladder_math import (
        confirmed_futures_children,
    )

    try:
        confirmed_futures_children(
            request["confirmed_plan"],
            request,
            mt5_test_constraints(metadata),
        )
    except ValueError as exc:
        return SimpleNamespace(
            operation="ladder",
            exchange=request["exchange"],
            account=request["account"],
            success=False,
            ladder=None,
            error=SimpleNamespace(
                code="INVALID_REQUEST",
                message=str(exc),
            ),
        )

    return None


def central_test_children(
    exchange, symbol, side, distribution,
    count, volume, start, end, instrument,
):
    from decimal import Decimal
    from plugins.trade.ladder_math import (
        confirmed_futures_children,
    )

    request = {
        "operation": "ladder",
        "exchange": exchange,
        "account": "offline-test",
        "symbol": symbol,
        "side": side,
        "distribution": distribution,
        "order_count": count,
        "total_volume": str(volume),
        "start_price": str(start),
        "end_price": str(end),
    }

    instrument = dict(instrument)
    instrument.setdefault("symbol", symbol)

    for field in ("price_increment", "size_increment"):
        if field not in instrument:
            raise ValueError("Missing " + field)

    plan = prepare_futures_ladder_plan(
        request, instrument
    )

    prices, sizes = confirmed_futures_children(
        plan, request, instrument
    )

    return prices, sizes, sum(sizes, Decimal("0"))


def hyperliquid_test_requests(
    *, symbol, side, distribution, order_count,
    total_volume, start_price, end_price,
    sz_decimals, size_increment,
):
    from plugins.trade.agents import (
        x_hyperliquid_agent as hl,
    )
    from unittest.mock import patch

    candidate = {
        "public_symbol": symbol,
        "internal_name": symbol,
        "route_symbol": symbol,
        "public_key": hl._symbol_key(symbol),
        "internal_key": hl._symbol_key(symbol),
        "size_increment": str(size_increment),
        "szDecimals": sz_decimals,
        "sz_decimals": sz_decimals,
    }

    with patch.object(
        hl, "_candidate_sz_decimals",
        return_value=sz_decimals,
    ):
        instrument = hl._hyperliquid_ladder_constraint_snapshot(
            candidate, symbol
        )

    prices, sizes, allocated = central_test_children(
        "hyperliquid", symbol, side, distribution,
        order_count, total_volume, start_price,
        end_price, instrument,
    )

    # Test-only SDK request fixture.
    # Actual production serialization is independently
    # covered by test_hyperliquid_ladder_execution.py.

    orders = [
        {
            "coin": symbol,
            "is_buy": side == "buy",
            "sz": size,
            "limit_px": price,
            "order_type": {"limit": {"tif": "Gtc"}},
            "reduce_only": False,
        }
        for price, size in zip(prices, sizes)
    ]

    return orders, allocated
