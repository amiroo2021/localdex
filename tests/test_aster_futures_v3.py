import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from unittest.mock import patch

import pytest
import paths

from eth_account import Account

from plugins.trade.agents import (
    x_aster_agent as ast,
)


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: tmp_path,
    )

    main = Account.create()
    agent = Account.create()

    (tmp_path / ".env").write_text(
        f"ASTER_ZZZ_USER={main.address}\n"
        f"ASTER_ZZZ_PRIVATE_KEY={agent.key.hex()}\n"
        f"ASTER_ALPHA_USER={main.address}\n"
        f"ASTER_ALPHA_PRIVATE_KEY={agent.key.hex()}\n"
        f"ASTER_INCOMPLETE_USER={main.address}\n"
    )

    monkeypatch.setenv(
        "ASTER_FOREIGN_USER",
        main.address,
    )

    monkeypatch.setenv(
        "ASTER_FOREIGN_PRIVATE_KEY",
        agent.key.hex(),
    )

    return main, agent


def test_account_discovery(configured):
    assert ast.list_accounts() == [
        "alpha", "zzz"
    ]


def test_derived_signer(configured):
    main, agent = configured

    credentials = ast._lookup_credentials(
        "ALPHA"
    )

    assert credentials["user"] == main.address
    assert credentials["signer"] == agent.address


def test_nonce_concurrency():
    with ThreadPoolExecutor(
        max_workers=12
    ) as executor:
        values = list(executor.map(
            lambda _: int(ast._nonce()),
            range(1000),
        ))

    assert len(set(values)) == 1000


def test_signature(configured):
    from urllib.parse import parse_qs

    credentials = ast._lookup_credentials(
        "alpha"
    )

    form = ast._signed_form(
        credentials, {"symbol": "BTCUSDT"}
    )

    assert "private_key" not in form

    message, signature = form.rsplit(
        "&signature=", 1
    )

    typed = ast._typed_data(message)

    if ast.encode_typed_data is not None:
        signable = ast.encode_typed_data(
            full_message=typed
        )
    else:
        signable = ast.encode_structured_data(
            typed
        )

    recovered = Account.recover_message(
        signable,
        signature=signature,
    )

    assert recovered == credentials["signer"]

    parsed = parse_qs(message)

    assert parsed["symbol"] == ["BTCUSDT"]
    assert parsed["user"] == [
        credentials["user"]
    ]


SYMBOL = {
    "symbol": "ZECUSDT",
    "baseAsset": "ZEC",
    "quoteAsset": "USDT",
    "marginAsset": "USDT",
    "status": "TRADING",
    "contractType": "PERPETUAL",
    "filters": [
        {
            "filterType": "PRICE_FILTER",
            "minPrice": "0.01",
            "maxPrice": "100000",
            "tickSize": "0.01",
        },
        {
            "filterType": "LOT_SIZE",
            "minQty": "0.01",
            "maxQty": "100000",
            "stepSize": "0.01",
        },
        {
            "filterType": "MIN_NOTIONAL",
            "notional": "5",
        },
        {
            "filterType": "MAX_NUM_ORDERS",
            "limit": 200,
        },
    ],
}


def ladder_request():
    return {
        "operation": "ladder",
        "exchange": "aster",
        "account": "alpha",
        "symbol": "ZEC",
        "side": "sell",
        "distribution": "half_gaussian",
        "order_count": 12,
        "total_volume": "120",
        "start_price": "600",
        "end_price": "1250",
    }


def test_central_ladder_and_batch_sizes(configured):
    request = ladder_request()

    with patch.object(
        ast, "_symbol_rows",
        return_value=[SYMBOL],
    ):
        request["confirmed_plan"] = (
            ast._plan_ladder(request)
        )

        children = ast._confirmed_children(
            request, "one_way"
        )

    assert len(children) == 12

    assert [
        len(batch)
        for batch in ast._batch_chunks(children)
    ] == [5, 5, 2]

    confirmed = request[
        "confirmed_plan"
    ]["children"]

    for order, planned in zip(
        children, confirmed
    ):
        assert Decimal(order["price"]) == (
            Decimal(planned["price"])
        )

        assert Decimal(order["quantity"]) == (
            Decimal(planned["size"])
        )

    assert len({
        order["newClientOrderId"]
        for order in children
    }) == len(children)


def test_native_batch_wire(configured):
    credentials = ast._lookup_credentials(
        "alpha"
    )

    children = [
        {"symbol": "ZECUSDT", "quantity": "1"}
        for _ in range(5)
    ]

    with patch.object(
        ast, "_signed_request",
        return_value=[],
    ) as transport:
        ast._place_native_batch(
            credentials, children
        )

    args = transport.call_args.args

    assert args[1] == "POST"
    assert args[2] == "/fapi/v3/batchOrders"

    assert json.loads(
        args[3]["batchOrders"]
    ) == children


def test_native_cancel_wire(configured):
    credentials = ast._lookup_credentials(
        "alpha"
    )

    with patch.object(
        ast, "_signed_request",
        return_value=[],
    ) as transport:
        ast._cancel_native_batch(
            credentials,
            "ZECUSDT",
            list(range(1, 11)),
        )

    args = transport.call_args.args

    assert args[1] == "DELETE"
    assert args[2] == "/fapi/v3/batchOrders"

    assert json.loads(
        args[3]["orderIdList"]
    ) == list(range(1, 11))


def test_process_local_write_guard_blocks_transport(configured):
    credentials = ast._lookup_credentials("alpha")

    with patch.object(
        ast, "_writes_enabled", return_value=False
    ), patch.object(ast, "_transport") as http:

        with pytest.raises(
            RuntimeError, match="WRITES_DISABLED"
        ):
            ast._place_native_batch(
                credentials,
                [{"symbol": "ZECUSDT"}],
            )

        http.assert_not_called()


def test_position_normalization():
    markets = {
        SYMBOL["symbol"]: SYMBOL
    }

    rows = [{
        "symbol": "ZECUSDT",
        "positionAmt": "-5",
        "positionSide": "BOTH",
        "entryPrice": "700",
        "markPrice": "680",
        "unRealizedProfit": "100",
    }]

    positions = ast._normalize_positions(
        rows, markets
    )

    assert len(positions) == 1
    assert positions[0].symbol == "ZEC"
    assert positions[0].side == "short"
    assert positions[0].size == "5"
    assert positions[0].pnl_usd == "100"
    assert positions[0].mark == "680"


def test_group_remaining_quantity():
    rows = []

    for i, qty, filled, price in [
        (1, "2", "1", "700"),
        (2, "3", "0", "800"),
    ]:
        rows.append({
            "symbol": "ZECUSDT",
            "orderId": i,
            "side": "SELL",
            "type": "LIMIT",
            "positionSide": "BOTH",
            "origQty": qty,
            "executedQty": filled,
            "price": price,
            "reduceOnly": False,
        })

    groups = ast._normalize_order_groups(
        rows, {"ZECUSDT": SYMBOL}
    )

    assert len(groups) == 1
    assert groups[0].order_count == 2
    assert groups[0].total_size == "4"
    assert groups[0].vwap == "775"


def test_hedge_protective_order():
    row = {
        "side": "SELL",
        "positionSide": "LONG",
        "type": "TAKE_PROFIT_MARKET",
    }

    assert ast._is_reducing_order(row)
    assert ast._order_classification(
        row
    ) == "take_profit"


def prepared_children():
    return [
        {
            "symbol": "ZECUSDT",
            "side": "SELL",
            "positionSide": "BOTH",
            "type": "LIMIT",
            "quantity": "10",
            "price": str(700 + index),
            "newClientOrderId": f"test-{index}",
        }
        for index in range(12)
    ]


def ack(child):
    return {
        "symbol": child["symbol"],
        "side": child["side"],
        "positionSide": child["positionSide"],
        "clientOrderId": child["newClientOrderId"],
        "orderId": child["newClientOrderId"],
        "origQty": child["quantity"],
        "price": child["price"],
        "status": "NEW",
    }


def test_native_batch_executor(configured):
    children = prepared_children()

    credentials = ast._lookup_credentials(
        "alpha"
    )

    with patch.object(
        ast, "_place_native_batch",
        side_effect=lambda cred, batch: [
            ack(child) for child in batch
        ],
    ) as submit, patch.object(
        ast, "_emit_batch_progress"
    ) as progress:

        reports, batches = ast._run_native_batches(
            credentials,
            children,
            pause_seconds=0,
        )

    assert batches == 3

    assert [
        len(call.args[1])
        for call in submit.call_args_list
    ] == [5, 5, 2]

    assert all(
        report["status"] == "accepted"
        for report in reports
    )

    assert [
        call.args[1]
        for call in progress.call_args_list
    ] == [0, 5, 10, 12]

    result = ast._ladder_execution_result(
        ladder_request(),
        children,
        reports,
        batches,
    )

    assert result.verified
    assert result.submitted_order_count == 12
    assert result.submitted_volume == "120"






def test_rate_limit_stops_reconciliation(configured):
    credentials = ast._lookup_credentials(
        "alpha"
    )

    with patch.object(
        ast, "_place_native_batch",
        side_effect=ast.AsterAPIError(
            http_status=429
        ),
    ) as submit, patch.object(
        ast, "_query_by_client_id"
    ) as query:

        reports, batches = ast._run_native_batches(
            credentials,
            prepared_children(),
            pause_seconds=0,
        )

    assert submit.call_count == 1
    query.assert_not_called()

    assert reports[0]["error"] == "rate_limited"


def test_process_local_guard_blocks_dispatch(configured):
    request = ladder_request()

    with patch.object(
        ast, "_writes_enabled", return_value=False
    ), patch.object(ast, "_transport") as transport:

        response = ast.execute(request)

    assert not response.success
    transport.assert_not_called()


def test_canonical_instrument():
    instrument = ast._canonical_instrument(
        SYMBOL, "ZEC"
    )

    assert instrument.native_symbol == "ZECUSDT"
    assert instrument.price_increment == "0.01"
    assert instrument.minimum_notional == "5"


def test_rate_limit_calculation():
    rules = [
        {
            "rateLimitType": "REQUEST_WEIGHT",
            "interval": "MINUTE",
            "intervalNum": 1,
            "limit": 2400,
        },
        {
            "rateLimitType": "ORDERS",
            "interval": "MINUTE",
            "intervalNum": 1,
            "limit": 1200,
        },
        {
            "rateLimitType": "ORDERS",
            "interval": "SECOND",
            "intervalNum": 10,
            "limit": 300,
        },
    ]

    order_gap, weight_gap = ast._rate_gap_seconds(
        rules, 5, 5
    )

    assert order_gap == pytest.approx(0.3125)
    assert weight_gap == pytest.approx(0.15625)


def test_live_by_default_ignores_legacy_environment_flags(
    configured, monkeypatch
):
    monkeypatch.delenv("ASTER_WRITE_ENABLED", raising=False)
    monkeypatch.delenv("ASTER_DRY_RUN", raising=False)

    assert ast._writes_enabled()

    monkeypatch.setenv("ASTER_WRITE_ENABLED", "0")
    monkeypatch.setenv("ASTER_DRY_RUN", "1")

    assert ast._writes_enabled()


def test_live_by_default_ignores_legacy_env_file_flags(
    configured, tmp_path
):
    assert ast._writes_enabled()

    path = tmp_path / ".env"

    with path.open("a") as file:
        file.write(
            "\nASTER_WRITE_ENABLED=0\n"
            "ASTER_DRY_RUN=1\n"
        )

    assert ast._writes_enabled()


def test_forbidden_write_endpoint(configured):
    credentials = ast._lookup_credentials(
        "alpha"
    )

    with patch.object(
        ast, "_writes_enabled",
        return_value=True,
    ), patch.object(
        ast, "_transport"
    ) as transport:

        with pytest.raises(
            RuntimeError,
            match="ENDPOINT_FORBIDDEN",
        ):
            ast._signed_request(
                credentials,
                "POST",
                "/fapi/v3/withdraw",
                {},
            )

        transport.assert_not_called()


def test_native_post_signs_nonce_window(configured):
    from urllib.parse import parse_qs

    credentials = ast._lookup_credentials(
        "alpha"
    )

    with patch.object(
        ast, "_writes_enabled",
        return_value=True,
    ), patch.object(
        ast, "_pace_write"
    ), patch.object(
        ast, "_transport",
        return_value={},
    ) as transport:

        ast._signed_request(
            credentials,
            "POST",
            ast.ORDER_PATH,
            {"symbol": "ZECUSDT"},
        )

    method, path, form = transport.call_args.args

    assert method == "POST"
    assert path == ast.ORDER_PATH

    params = parse_qs(form)

    assert params["nonceWindow"] == ["15000"]
    assert params["symbol"] == ["ZECUSDT"]


def test_new_confirmations_are_distinct(configured):
    with patch.object(
        ast, "_symbol_rows",
        return_value=[SYMBOL],
    ):
        first = ast._plan_ladder(
            ladder_request()
        )

        second = ast._plan_ladder(
            ladder_request()
        )

    assert (
        first["_confirmation_digest"]
        != second["_confirmation_digest"]
    )

    assert first["children"] == second["children"]




def test_journaled_ladder_no_replay(
    configured, tmp_path
):
    root = tmp_path / "journals"
    root.mkdir()

    request = ladder_request()

    def submit(cred, batch):
        # The complete client-ID plan must already
        # exist durably before any mock submission.
        paths = list(root.glob("*.json"))

        assert len(paths) == 1

        journal = json.loads(
            paths[0].read_text()
        )

        assert journal["state"] == "pending"

        assert len(
            journal["payload"]["children"]
        ) == 12

        return [ack(child) for child in batch]

    with patch.object(
        ast, "_symbol_rows",
        return_value=[SYMBOL],
    ), patch.object(
        ast, "_writes_enabled",
        return_value=True,
    ), patch.object(
        ast, "_journal_root",
        return_value=root,
    ), patch.object(
        ast, "_get_position_mode",
        return_value="one_way",
    ), patch.object(
        ast, "_fetch_open_orders",
        return_value=[],
    ), patch.object(
        ast, "_place_native_batch",
        side_effect=submit,
    ) as place:

        request["confirmed_plan"] = (
            ast._plan_ladder(request)
        )

        first = ast.execute(request)
        second = ast.execute(request)

    assert first.success
    assert not second.success

    assert place.call_count == 3

    paths = list(root.glob("*.json"))

    assert len(paths) == 1

    journal = json.loads(
        paths[0].read_text()
    )

    assert journal["state"] == "resolved"

    assert len(journal["reports"]) == 12




def market_symbol():
    return {
        **SYMBOL,
        "filters": SYMBOL["filters"] + [{
            "filterType": "MARKET_LOT_SIZE",
            "minQty": "0.01",
            "maxQty": "100000",
            "stepSize": "0.01",
        }],
    }


def test_one_way_reduce_market_wire():
    wire = ast._build_order_wire(
        market_symbol(),
        "SELL",
        "MARKET",
        Decimal("1.25"),
        None,
        "one_way",
        reducing=True,
    )

    assert wire["positionSide"] == "BOTH"
    assert wire["reduceOnly"] == "true"
    assert wire["quantity"] == "1.25"
    assert "price" not in wire
    assert "timeInForce" not in wire


def test_hedge_close_wire():
    wire = ast._build_order_wire(
        market_symbol(),
        "BUY",
        "MARKET",
        Decimal("2.50"),
        None,
        "hedge",
        reducing=True,
    )

    assert wire["positionSide"] == "SHORT"
    assert wire["side"] == "BUY"

    assert "reduceOnly" not in wire


def test_single_order_invalid_precision():
    with pytest.raises(
        ValueError,
        match="SIZE_INCREMENT",
    ):
        ast._build_order_wire(
            market_symbol(),
            "BUY",
            "LIMIT",
            Decimal("1.001"),
            Decimal("700"),
            "one_way",
        )


def test_native_cancel_batches(configured):
    credentials = ast._lookup_credentials(
        "alpha"
    )

    def cancel(cred, native, ids):
        return [
            {
                "symbol": native,
                "orderId": int(order_id),
                "status": "CANCELED",
            }
            for order_id in ids
        ]

    with patch.object(
        ast, "_cancel_native_batch",
        side_effect=cancel,
    ) as submit, patch.object(
        ast, "_fetch_open_orders",
        return_value=[],
    ):
        result = ast._cancel_exact(
            credentials,
            "ZECUSDT",
            range(1, 23),
        )

    assert result["verified"]
    assert result["cancelled"] == 22

    assert [
        len(call.args[2])
        for call in submit.call_args_list
    ] == [10, 10, 2]


def test_cancel_timeout_does_not_replay(configured):
    credentials = ast._lookup_credentials(
        "alpha"
    )

    with patch.object(
        ast, "_cancel_native_batch",
        side_effect=RuntimeError("timeout"),
    ) as submit, patch.object(
        ast, "_fetch_open_orders",
        return_value=[
            {"orderId": index}
            for index in range(1, 23)
        ],
    ):
        result = ast._cancel_exact(
            credentials,
            "ZECUSDT",
            range(1, 23),
        )

    assert submit.call_count == 1
    assert not result["verified"]
    assert result["remaining"] == 22


def test_protection_wire_long_tp():
    wire = ast._protection_wire(
        market_symbol(),
        "long",
        "set_tp",
        Decimal("800"),
        "hedge",
        Decimal("700"),
    )

    assert wire["type"] == "TAKE_PROFIT_MARKET"
    assert wire["side"] == "SELL"
    assert wire["positionSide"] == "LONG"
    assert wire["closePosition"] == "true"

    assert "quantity" not in wire
    assert "reduceOnly" not in wire


def test_protection_wire_short_sl():
    wire = ast._protection_wire(
        market_symbol(),
        "short",
        "set_sl",
        Decimal("800"),
        "one_way",
        Decimal("700"),
    )

    assert wire["type"] == "STOP_MARKET"
    assert wire["side"] == "BUY"
    assert wire["positionSide"] == "BOTH"


def test_invalid_protection_trigger():
    with pytest.raises(
        ValueError,
        match="INVALID_PROTECTION_TRIGGER",
    ):
        ast._protection_wire(
            market_symbol(),
            "long",
            "set_tp",
            Decimal("600"),
            "one_way",
            Decimal("700"),
        )


def test_replacement_failure_preserves_existing_tp(
    configured, tmp_path
):
    root = tmp_path / "journals"
    root.mkdir()

    position = {
        "symbol": "ZECUSDT",
        "positionAmt": "2",
        "positionSide": "BOTH",
    }

    old_tp = {
        "symbol": "ZECUSDT",
        "orderId": 123,
        "side": "SELL",
        "positionSide": "BOTH",
        "type": "TAKE_PROFIT_MARKET",
        "closePosition": True,
    }

    with patch.object(
        ast, "_writes_enabled",
        return_value=True,
    ), patch.object(
        ast, "_journal_root",
        return_value=root,
    ), patch.object(
        ast, "_symbol_rows",
        return_value=[market_symbol()],
    ), patch.object(
        ast, "_fetch_positions",
        return_value=[position],
    ), patch.object(
        ast, "_fetch_open_orders",
        return_value=[old_tp],
    ), patch.object(
        ast, "_mark_price",
        return_value=(Decimal("700"), {}),
    ), patch.object(
        ast, "_get_position_mode",
        return_value="one_way",
    ), patch.object(
        ast, "_execute_single_order",
        return_value=("rejected", None),
    ), patch.object(
        ast, "_cancel_exact"
    ) as cancel:

        result = ast.execute({
            "operation": "set_tp",
            "account": "alpha",
            "symbol": "ZEC",
            "side": "long",
            "price": "800",
        })

    assert not result.success
    cancel.assert_not_called()


@pytest.mark.parametrize(
    "operation",
    [
        "new_order",
        "market_order",
        "cancel_orders",
        "cancel_order_group",
        "close_position",
        "set_tp",
        "set_sl",
    ],
)
def test_all_write_dispatches_disabled_by_default(
    configured, operation
):
    with patch.object(
        ast, "_transport"
    ) as transport:
        response = ast.execute({
            "operation": operation,
            "account": "alpha",
        })

    assert not response.success
    transport.assert_not_called()


def test_aster_central_registration():
    from plugins.trade.tradedesk import (
        uses_agent_ladder_planning,
    )

    assert uses_agent_ladder_planning("aster")


def test_exact_confirmed_native_constraints(configured):
    request = ladder_request()

    request["native_symbol"] = "ZECUSDT"

    with patch.object(
        ast, "_symbol_rows",
        return_value=[SYMBOL],
    ) as metadata:
        result = ast.ladder_constraints(request)

    assert result["symbol"] == "ZECUSDT"

    metadata.assert_called_with(
        force_refresh=True
    )



def test_confirmed_native_cannot_change(configured):
    request = ladder_request()

    request["native_symbol"] = "ZECUSDT"

    with patch.object(
        ast, "_symbol_rows",
        return_value=[SYMBOL],
    ):
        request["confirmed_plan"] = (
            ast._plan_ladder(request)
        )

    # A confirmed plan cannot be redirected to another
    # instrument after the user has confirmed it.
    request["native_symbol"] = "ZECUSDC"

    with patch.object(
        ast, "_symbol_rows"
    ) as metadata:
        with pytest.raises(
            ValueError,
            match="CONFIRMED_INSTRUMENT_CHANGED",
        ):
            ast._confirmed_children(
                request, "one_way"
            )

    metadata.assert_not_called()



def test_confirmed_plan_does_not_refresh_constraints(
    configured
):
    request = ladder_request()

    with patch.object(
        ast, "_symbol_rows",
        return_value=[SYMBOL],
    ):
        request["confirmed_plan"] = (
            ast._plan_ladder(request)
        )

    confirmed = request["confirmed_plan"]

    credentials = ast._lookup_credentials("alpha")

    with patch.object(
        ast, "_symbol_rows",
        side_effect=AssertionError(
            "Execution must not reload instrument constraints"
        ),
    ) as metadata, patch.object(
        ast, "_fetch_open_orders",
        return_value=[],
    ):
        children = ast._confirmed_children(
            request, "one_way"
        )

        ast._preflight_confirmed_ladder(
            credentials,
            children,
            confirmed["instrument"],
        )

    metadata.assert_not_called()

    for order, planned in zip(
        children, confirmed["children"]
    ):
        assert Decimal(order["price"]) == Decimal(
            planned["price"]
        )

        assert Decimal(order["quantity"]) == Decimal(
            planned["size"]
        )


def test_tradedesk_central_aster_planning(configured):
    from plugins.trade.tradedesk import TradeDesk

    desk = TradeDesk()

    request = ladder_request()

    request["symbol"] = "ZECUSDT"

    with patch.object(
        desk, "_ensure_loaded"
    ), patch.dict(
        desk._agents, {"aster": ast}
    ), patch.object(
        ast, "_symbol_rows",
        return_value=[SYMBOL],
    ):
        first = desk.plan_ladder(request)

        second = desk.plan_ladder(request)

    assert first.success
    assert second.success

    plan_a = first.data["plan"]
    plan_b = second.data["plan"]

    assert plan_a["instrument"]["symbol"] == "ZECUSDT"

    assert plan_a["children"] == plan_b["children"]

    assert (
        plan_a["_confirmation_digest"]
        != plan_b["_confirmation_digest"]
    )

    assert plan_a["_aster_plan_id"]
    assert plan_b["_aster_plan_id"]


def test_successful_tp_replacement_preserves_sl(
    configured, tmp_path
):
    root = tmp_path / "journals"
    root.mkdir()

    position = {
        "symbol": "ZECUSDT",
        "positionAmt": "2",
        "positionSide": "BOTH",
    }

    old_tp = {
        "symbol": "ZECUSDT",
        "orderId": 123,
        "side": "SELL",
        "positionSide": "BOTH",
        "type": "TAKE_PROFIT_MARKET",
        "closePosition": True,
    }

    old_sl = {
        **old_tp,
        "orderId": 456,
        "type": "STOP_MARKET",
    }

    with patch.object(
        ast, "_writes_enabled",
        return_value=True,
    ), patch.object(
        ast, "_journal_root",
        return_value=root,
    ), patch.object(
        ast, "_symbol_rows",
        return_value=[market_symbol()],
    ), patch.object(
        ast, "_fetch_positions",
        return_value=[position],
    ), patch.object(
        ast, "_fetch_open_orders",
        return_value=[old_tp, old_sl],
    ), patch.object(
        ast, "_mark_price",
        return_value=(Decimal("700"), {}),
    ), patch.object(
        ast, "_get_position_mode",
        return_value="one_way",
    ), patch.object(
        ast, "_execute_single_order",
        return_value=(
            "accepted", {"orderId": 789}
        ),
    ), patch.object(
        ast, "_cancel_exact",
        return_value={"verified": True},
    ) as cancel:

        response = ast.execute({
            "operation": "set_tp",
            "account": "alpha",
            "symbol": "ZECUSDT",
            "side": "long",
            "price": "800",
        })

    assert response.success

    assert cancel.call_count == 1

    # Cancel old TP only. Never cancel existing SL.
    assert cancel.call_args.args[2] == ["123"]


def test_summative_aster_protection_registration():
    from plugins.trade.summative_protection import (
        ELIGIBLE_EXCHANGES,
        NO_PROTECTION_EXCHANGES,
    )

    assert "aster" in ELIGIBLE_EXCHANGES
    assert "aster" not in NO_PROTECTION_EXCHANGES


def test_tampered_confirmed_quantity_rejected(configured):
    from copy import deepcopy

    request = ladder_request()

    with patch.object(
        ast, "_symbol_rows",
        return_value=[SYMBOL],
    ):
        request["confirmed_plan"] = (
            ast._plan_ladder(request)
        )

    request["confirmed_plan"] = deepcopy(
        request["confirmed_plan"]
    )

    request["confirmed_plan"]["children"][0]["size"] = "999"

    with pytest.raises(
        ValueError,
        match="CONFIRMED_LADDER_PLAN_CHANGED",
    ):
        ast._confirmed_children(
            request, "one_way"
        )


def test_confirmed_capacity_check(configured):
    request = ladder_request()

    with patch.object(
        ast, "_symbol_rows",
        return_value=[SYMBOL],
    ):
        request["confirmed_plan"] = (
            ast._plan_ladder(request)
        )

    children = ast._confirmed_children(
        request, "one_way"
    )

    snapshot = request["confirmed_plan"]["instrument"]

    credentials = ast._lookup_credentials("alpha")

    with patch.object(
        ast, "_fetch_open_orders",
        return_value=[{}] * 195,
    ):
        with pytest.raises(
            ValueError,
            match="MAX_OPEN_ORDERS",
        ):
            ast._preflight_confirmed_ladder(
                credentials,
                children,
                snapshot,
            )


def test_exchange_price_bounds_applied_by_central_engine(
    configured
):
    from copy import deepcopy

    row = deepcopy(SYMBOL)

    for entry in row["filters"]:
        if entry["filterType"] == "PRICE_FILTER":
            entry["maxPrice"] = "1000"

    with patch.object(
        ast, "_symbol_rows",
        return_value=[row],
    ):
        with pytest.raises(
            ValueError,
            match="ABOVE_MAXIMUM_LIMIT_PRICE",
        ):
            ast._plan_ladder(ladder_request())


def test_percent_price_bound_applied_at_planning(
    configured
):
    from copy import deepcopy

    row = deepcopy(SYMBOL)

    row["filters"].append({
        "filterType": "PERCENT_PRICE",
        "multiplierUp": "1.1",
        "multiplierDown": "0.9",
    })

    with patch.object(
        ast, "_symbol_rows",
        return_value=[row],
    ), patch.object(
        ast, "_mark_price",
        return_value=(Decimal("1000"), {}),
    ):
        with pytest.raises(
            ValueError,
            match="BELOW_MINIMUM_LIMIT_PRICE",
        ):
            ast._plan_ladder(ladder_request())


def test_native_batch_live_without_activation_flags(configured):
    credentials = ast._lookup_credentials("alpha")

    assert credentials is not None
    assert ast._writes_enabled()

    with patch.object(
        ast, "_pace_write"
    ), patch.object(
        ast, "_transport", return_value=[]
    ) as transport:

        ast._place_native_batch(
            credentials,
            [{
                "symbol": "ZECUSDT",
                "side": "BUY",
                "type": "LIMIT",
                "quantity": "0.01",
                "price": "600",
                "timeInForce": "GTC",
            }],
        )

    transport.assert_called_once()

    assert transport.call_args.args[0] == "POST"
    assert transport.call_args.args[1] == "/fapi/v3/batchOrders"


def test_independent_confirmations_have_no_account_lock(
    configured, tmp_path
):
    credentials = ast._lookup_credentials("alpha")

    with patch.object(
        ast, "_journal_root", return_value=tmp_path
    ):
        first, _ = ast._journal_begin(
            credentials,
            "ladder",
            "first-confirmation",
            {"symbol": "ZECUSDT"},
        )

        second, _ = ast._journal_begin(
            credentials,
            "ladder",
            "second-confirmation",
            {"symbol": "BTCUSDT"},
        )

        assert first != second
        assert first.exists()
        assert second.exists()


def test_unresolved_journal_does_not_block_new_operations(
    configured, tmp_path
):
    credentials = ast._lookup_credentials("alpha")

    with patch.object(
        ast, "_journal_root", return_value=tmp_path
    ):
        path, record = ast._journal_begin(
            credentials,
            "ladder",
            "unresolved-vvv",
            {"symbol": "VVVUSDT"},
        )

        ast._journal_finish(
            path, record, "unresolved", {}
        )

        for operation in (
            "ladder",
            "new_order",
            "close_position",
            "set_tp",
            "set_sl",
            "cancel",
        ):
            new_path, new_record = ast._journal_begin(
                credentials,
                operation,
                "independent-" + operation,
                {"symbol": "BTCUSDT"},
            )

            assert new_path.exists()
            assert new_record["state"] == "pending"

        with pytest.raises(
            RuntimeError,
            match="ASTER_CONFIRMATION_ALREADY_EXECUTED",
        ):
            ast._journal_begin(
                credentials,
                "ladder",
                "unresolved-vvv",
                {"symbol": "VVVUSDT"},
            )


def test_atomic_confirmation_claim_without_account_mutex(
    configured, tmp_path
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    credentials = ast._lookup_credentials("alpha")
    barrier = Barrier(2)

    def claim():
        barrier.wait(timeout=5)

        try:
            ast._journal_begin(
                credentials,
                "ladder",
                "same-confirmation",
                {"symbol": "BTCUSDT"},
            )
        except RuntimeError as exc:
            assert "ASTER_CONFIRMATION_ALREADY_EXECUTED" in str(exc)
            return "duplicate"

        return "accepted"

    with patch.object(
        ast, "_journal_root", return_value=tmp_path
    ):
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(
                lambda _: claim(), range(2)
            ))

    assert sorted(outcomes) == [
        "accepted", "duplicate"
    ]



# =====================================================
# Independent batches continue after ordinary failures.
# =====================================================

import pytest as _completion_pytest
from unittest.mock import patch as _completion_patch


def _completion_children(count):

    return [
        {
            "symbol": "SOLUSDT",
            "side": "BUY",
            "positionSide": "BOTH",
            "type": "LIMIT",
            "timeInForce": "GTC",
            "price": str(40 + index),
            "quantity": "0.1",
            "newClientOrderId": "completion-" + str(index),
        }
        for index in range(count)
    ]


def _completion_order_row(child, status="NEW"):

    return {
        "symbol": child["symbol"],
        "side": child["side"],
        "positionSide": child["positionSide"],
        "price": child["price"],
        "origQty": child["quantity"],
        "clientOrderId": child["newClientOrderId"],
        "orderId": (
            1000
            + int(child["newClientOrderId"].split("-")[-1])
        ),
        "status": status,
    }


def test_timeout_never_replays():
    from plugins.trade.agents import x_aster_agent as agent

    children = _completion_children(12)

    events = []
    sent_ids = []

    def submit(credentials, chunk):

        events.append("submit")

        sent_ids.extend(
            c["newClientOrderId"] for c in chunk
        )

        raise TimeoutError("simulated uncertain submission")

    def query(credentials, child):

        events.append("query")

        raise agent.AsterAPIError(
            code=-2013, http_status=400
        )

    with (
        _completion_patch.object(
            agent, "_place_native_batch", side_effect=submit
        ),
        _completion_patch.object(
            agent, "_query_by_client_id", side_effect=query
        ),
    ):
        reports, batches = agent._run_native_batches(
            {}, children, pause_seconds=0
        )

    assert batches == 3
    assert events[:3] == ["submit"] * 3

    assert sent_ids == [
        row["newClientOrderId"] for row in children
    ]

    assert len(set(sent_ids)) == 12

    assert all(
        row["status"] == "unknown"
        for row in reports
    )

    assert len(reports) == 12


def test_partial_rejection_continues_next_batch():
    from plugins.trade.agents import x_aster_agent as agent

    children = _completion_children(12)
    events = []
    sent_ids = []

    rejection_code = next(iter(agent._DEFINITIVE_REJECTIONS))

    def submit(credentials, chunk):

        events.append("submit")

        sent_ids.extend(
            c["newClientOrderId"] for c in chunk
        )

        rows = [
            _completion_order_row(child)
            for child in chunk
        ]

        if chunk[0]["newClientOrderId"] == "completion-0":

            rows[0] = {"code": rejection_code}
            rows[1] = {}

        return rows

    def query(credentials, child):

        events.append("query")

        return _completion_order_row(
            child, status="FILLED"
        )

    with (
        _completion_patch.object(
            agent, "_place_native_batch", side_effect=submit
        ),
        _completion_patch.object(
            agent, "_query_by_client_id", side_effect=query
        ),
    ):
        reports, batches = agent._run_native_batches(
            {}, children, pause_seconds=0
        )

    assert batches == 3
    assert events == ["submit"] * 3 + ["query"]

    assert len(set(sent_ids)) == 12
    assert len(reports) == 12

    assert reports[0]["status"] == "rejected"
    assert reports[1]["status"] == "filled"

    assert all(
        row["status"] == "accepted"
        for row in reports[2:]
    )


@_completion_pytest.mark.parametrize(
    "code",
    [-1121, -2018, -2019, -2025, -2027, -4227],
)
def test_whole_batch_rejection_is_definitive(code):
    from plugins.trade.agents import x_aster_agent as agent

    children = _completion_children(7)
    sent_ids = []

    def submit(credentials, chunk):

        sent_ids.extend(
            child["newClientOrderId"] for child in chunk
        )

        raise agent.AsterAPIError(
            code=code, http_status=400
        )

    with (
        _completion_patch.object(
            agent, "_place_native_batch", side_effect=submit
        ),
        _completion_patch.object(
            agent, "_query_by_client_id"
        ) as query,
    ):
        reports, batches = agent._run_native_batches(
            {}, children, pause_seconds=0
        )

    assert batches == 2
    assert len(sent_ids) == len(set(sent_ids)) == 7

    assert all(
        row["status"] == "rejected"
        and row["error_code"] == code
        for row in reports
    )

    query.assert_not_called()


@_completion_pytest.mark.parametrize(
    "code,http_status",
    [
        (-1007, 400),
        (-2019, 503),
        (-4227, 503),
    ],
)
def test_ambiguous_batch_retains_error_without_replay(
    code, http_status
):
    from plugins.trade.agents import x_aster_agent as agent

    children = _completion_children(7)
    events = []
    sent_ids = []

    def submit(credentials, chunk):

        events.append("submit")

        sent_ids.extend(
            c["newClientOrderId"] for c in chunk
        )

        raise agent.AsterAPIError(
            code=code, http_status=http_status
        )

    def query(credentials, child):

        events.append("query")

        raise agent.AsterAPIError(
            code=-2013, http_status=400
        )

    with (
        _completion_patch.object(
            agent, "_place_native_batch", side_effect=submit
        ),
        _completion_patch.object(
            agent, "_query_by_client_id", side_effect=query
        ),
    ):
        reports, batches = agent._run_native_batches(
            {}, children, pause_seconds=0
        )

    assert batches == 2
    assert events[:2] == ["submit", "submit"]

    assert len(sent_ids) == len(set(sent_ids)) == 7

    assert all(
        row["status"] == "unknown"
        and row["error_code"] == code
        and row["http_status"] == http_status
        for row in reports
    )
