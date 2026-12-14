from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import webtrade as W


@pytest.fixture
def selection():
    return {
        "exchange": "example",
        "account": "account1",
        "chain": "",
    }


@pytest.fixture
def session():
    return SimpleNamespace(csrf="synthetic-csrf")


@pytest.fixture
def desk():
    d = Mock()
    d.list_exchanges.return_value = ["example"]
    d.list_accounts.return_value = ["account1"]
    d.capabilities.return_value = [
        "balance", "new_order",
        "resolve_instrument", "market_price",
    ]

    def execute(request):
        op = request["operation"]
        assert op in {"resolve_instrument", "market_price"}

        return SimpleNamespace(
            success=True,
            operation=op,
            exchange=request["exchange"],
            account=request["account"],
            instrument={
                "symbol": "BTCUSDT",
                "base": "BTC",
                "quote": "USDT",
                "market_type": "spot",
                "size_increment": "0.0001",
                "price_increment": "0.01",
                "minimum_size": "0.0001",
                "minimum_notional": "5",
            },
            market_price=SimpleNamespace(
                price="60000", mark_price=None
            ),
            data={},
        )

    d.execute.side_effect = execute
    return d


def test_spot_picker(session, selection):
    body = W.spot_instrument_selection(session, selection)
    assert 'action="/spot/resolve"' in body
    assert "/futures/resolve" not in body
    assert "BTC" in body
    assert "ETH" in body
    assert "SOL" in body
    assert "HYPE" in body


def test_spot_supported(desk):
    assert W.spot_order_supported(desk, "example")


def test_balance_only_not_supported(desk):
    desk.capabilities.return_value = ["balance"]
    assert not W.spot_order_supported(desk, "example")


def test_spot_resolution(desk, selection):
    info = W.resolve_spot_instrument(
        desk, selection, "BTC"
    )
    assert info["symbol"] == "BTCUSDT"
    assert info["base"] == "BTC"
    assert info["quote"] == "USDT"

    desk.execute.assert_called_once_with({
        "operation": "resolve_instrument",
        "exchange": "example",
        "account": "account1",
        "symbol": "BTC",
    })


def test_spot_resolution_page(desk, session, selection):
    body = W.spot_instrument_page(
        session, desk, selection, "BTC"
    )
    assert "BTCUSDT" in body
    assert "60000" in body
    assert "USDT" in body
    assert "Minimum notional" in body
    assert "Review order" in body
    assert 'action="/spot/order-preview"' in body
    assert "/futures/order-preview" not in body


def test_spot_menu(desk, session):
    status, body = W.discovery_page(
        session, "/spot", desk,
        "exchange=example&account=account1",
    )
    assert status == 200
    assert "operation=new_order" in body
    desk.execute.assert_not_called()


def test_spot_menu_picker(desk, session):
    status, body = W.discovery_page(
        session, "/spot", desk,
        "exchange=example&account=account1&operation=new_order",
    )
    assert status == 200
    assert "/spot/resolve" in body
    desk.execute.assert_not_called()


def test_balance_only_menu(desk, session):
    desk.capabilities.return_value = ["balance"]

    status, body = W.discovery_page(
        session, "/spot", desk,
        "exchange=example&account=account1",
    )
    assert status == 200
    assert "operation=new_order" not in body
    desk.execute.assert_not_called()


@pytest.mark.parametrize("key,value", [
    ("exchange", "unknown"),
    ("account", "unknown"),
    ("chain", "unknown"),
])
def test_invalid_selection(desk, selection, key, value):
    selection[key] = value

    with pytest.raises(ValueError):
        W.resolve_spot_instrument(
            desk, selection, "BTC"
        )

    desk.execute.assert_not_called()


@pytest.mark.parametrize("symbol", ["", " ", "X" * 81])
def test_invalid_symbol(desk, selection, symbol):
    with pytest.raises(ValueError):
        W.resolve_spot_instrument(
            desk, selection, symbol
        )

    desk.execute.assert_not_called()


def test_wrong_response_account(desk, selection):
    original = desk.execute.side_effect

    def wrong(request):
        response = original(request)
        response.account = "wrong"
        return response

    desk.execute.side_effect = wrong

    with pytest.raises(ValueError):
        W.resolve_spot_instrument(
            desk, selection, "BTC"
        )


def test_wrong_market_type(desk, selection):
    original = desk.execute.side_effect

    def wrong(request):
        response = original(request)
        response.instrument["market_type"] = "perp"
        return response

    desk.execute.side_effect = wrong

    with pytest.raises(ValueError):
        W.resolve_spot_instrument(
            desk, selection, "BTC"
        )


def test_missing_base(desk, selection):
    original = desk.execute.side_effect

    def wrong(request):
        response = original(request)
        response.instrument.pop("base")
        return response

    desk.execute.side_effect = wrong

    with pytest.raises(ValueError):
        W.resolve_spot_instrument(
            desk, selection, "BTC"
        )


def test_candidate_selection(desk, session, selection):
    original = desk.execute.side_effect

    def ambiguous(request):
        response = original(request)
        response.instrument = None
        response.data = {
            "candidates": [
                {"symbol": "BTCUSDT"},
                {"symbol": "BTCUSDC"},
            ]
        }
        return response

    desk.execute.side_effect = ambiguous

    body = W.spot_instrument_page(
        session, desk, selection, "BTC"
    )

    assert "BTCUSDT" in body
    assert "BTCUSDC" in body
    assert "Select exact trading pair" in body
    assert "Review order" not in body
    desk.execute.assert_called_once()


@pytest.fixture
def trading_desk(desk):
    original = desk.execute.side_effect

    state = {
        "BTC": "2",
        "USDT": "100000",
        "minimum": "5",
        "step": "0.0001",
        "tick": "0.01",
        "writes": [],
    }

    def execute(request):
        op = request["operation"]

        if op == "resolve_instrument":
            response = original(request)

            response.instrument.update({
                "native_symbol": "BTCUSDT",
                "minimum_notional": state["minimum"],
                "size_increment": state["step"],
                "price_increment": state["tick"],
            })

            return response

        if op == "balance":
            return SimpleNamespace(
                success=True,
                operation=op,
                exchange=request["exchange"],
                account=request["account"],
                data={
                    "assets": [
                        {"asset": asset, "free": state[asset]}
                        for asset in ("BTC", "USDT")
                    ],
                },
            )

        if op == "new_order":
            state["writes"].append(dict(request))

            return SimpleNamespace(
                success=True,
                operation=op,
                exchange=request["exchange"],
                account=request["account"],
                order=SimpleNamespace(
                    symbol=request["symbol"],
                    side=request["side"],
                    order_type="LIMIT",
                    submitted_volume=request["quantity"],
                    submitted_price=request["price"],
                    verified=True,
                    status="NEW",
                    exchange_order_id="synthetic-123",
                ),
            )

        return original(request)

    desk.execute.side_effect = execute
    return desk, state


def spot_form(selection, **changes):
    return {
        **selection,
        "symbol": "BTCUSDT",
        "side": "BUY",
        "quantity": "0.1",
        "price": "60000",
        **changes,
    }


def stored_order(desk, selection, **changes):
    request, preview = W.prepare_spot_order(
        desk, spot_form(selection, **changes)
    )

    return {
        "operation": "spot_new_order",
        "_web_spot_request": request,
        "_web_spot_preview": preview,
    }


def test_spot_buy_preview(trading_desk, selection):
    desk, state = trading_desk

    stored = stored_order(desk, selection)
    preview = stored["_web_spot_preview"]

    assert preview["required_asset"] == "USDT"
    assert preview["required"] == "6000"
    assert preview["estimated_notional"] == "6000"
    assert state["writes"] == []


def test_spot_sell_preview(trading_desk, selection):
    desk, state = trading_desk

    stored = stored_order(
        desk, selection, side="SELL"
    )

    preview = stored["_web_spot_preview"]

    assert preview["required_asset"] == "BTC"
    assert preview["required"] == "0.1"
    assert state["writes"] == []


def test_spot_normalization(trading_desk, selection):
    desk, state = trading_desk

    stored = stored_order(
        desk, selection,
        quantity="0.123456",
        price="60000.019",
    )

    request = stored["_web_spot_request"]

    assert request["quantity"] == "0.1234"
    assert request["price"] == "60000.01"
    assert state["writes"] == []


@pytest.mark.parametrize("changes", [
    {"side": "LONG"},
    {"quantity": "0"},
    {"quantity": "-1"},
    {"quantity": "NaN"},
    {"price": "Infinity"},
    {"price": "0"},
    {"quantity": "0.00001"},
    {"quantity": "0.0001", "price": "1"},
    {"symbol": "BTC"},
    {"quantity": "100"},
    {"side": "SELL", "quantity": "3"},
])
def test_spot_invalid_preview(
    trading_desk, selection, changes
):
    desk, state = trading_desk

    with pytest.raises((ValueError, ArithmeticError)):
        stored_order(desk, selection, **changes)

    assert state["writes"] == []


def test_spot_review(
    trading_desk, selection, session
):
    desk, state = trading_desk
    stored = stored_order(desk, selection)

    body = W.spot_order_review(
        session,
        stored["_web_spot_request"],
        stored["_web_spot_preview"],
        "synthetic-confirmation",
    )

    assert "Confirm Live Order" in body
    assert 'action="/spot/order-confirm"' in body
    assert 'action="/spot/order-edit"' in body
    assert "6000 USDT" in body
    assert state["writes"] == []


def test_spot_live_confirmation(trading_desk, selection):
    desk, state = trading_desk
    stored = stored_order(desk, selection)

    outcome, order = W.execute_confirmed_spot_order(
        desk, stored
    )

    assert outcome == "verified"
    assert len(state["writes"]) == 1

    live = state["writes"][0]

    assert live["operation"] == "new_order"
    assert live["order_type"] == "LIMIT"
    assert live["quantity"] == "0.1"
    assert live["price"] == "60000"
    assert live["dry_run"] is False
    assert len(live["client_order_id"]) == 32

    assert not any(
        key.startswith("_web_") for key in live
    )


def test_spot_balance_changes_but_sufficient(
    trading_desk, selection
):
    desk, state = trading_desk
    stored = stored_order(desk, selection)

    state["USDT"] = "8000"

    outcome, _ = W.execute_confirmed_spot_order(
        desk, stored
    )

    assert outcome == "verified"
    assert len(state["writes"]) == 1


def test_spot_balance_becomes_insufficient(
    trading_desk, selection
):
    desk, state = trading_desk
    stored = stored_order(desk, selection)

    state["USDT"] = "100"

    outcome, _ = W.execute_confirmed_spot_order(
        desk, stored
    )

    assert outcome == "unavailable"
    assert state["writes"] == []


def test_spot_constraints_changed(
    trading_desk, selection
):
    desk, state = trading_desk
    stored = stored_order(desk, selection)

    state["tick"] = "0.1"

    outcome, _ = W.execute_confirmed_spot_order(
        desk, stored
    )

    assert outcome == "changed"
    assert state["writes"] == []


def test_spot_wrong_confirmation_type(
    trading_desk
):
    desk, state = trading_desk

    outcome, _ = W.execute_confirmed_spot_order(
        desk, {"operation": "new_order"}
    )

    assert outcome == "wrong_type"
    assert state["writes"] == []


def test_spot_timeout_no_retry(
    trading_desk, selection
):
    desk, state = trading_desk
    stored = stored_order(desk, selection)

    original = desk.execute.side_effect

    def execute(request):
        if request["operation"] == "new_order":
            state["writes"].append(dict(request))
            raise TimeoutError("synthetic timeout")

        return original(request)

    desk.execute.side_effect = execute

    outcome, _ = W.execute_confirmed_spot_order(
        desk, stored
    )

    assert outcome == "uncertain"
    assert len(state["writes"]) == 1


@pytest.mark.parametrize("field,value", [
    ("symbol", "ETHUSDT"),
    ("side", "SELL"),
    ("order_type", "MARKET"),
    ("submitted_volume", "1"),
    ("submitted_price", "70000"),
])
def test_spot_wrong_result_identity(
    trading_desk, selection, field, value
):
    desk, state = trading_desk
    stored = stored_order(desk, selection)

    original = desk.execute.side_effect

    def execute(request):
        response = original(request)

        if request["operation"] == "new_order":
            setattr(response.order, field, value)

        return response

    desk.execute.side_effect = execute

    outcome, _ = W.execute_confirmed_spot_order(
        desk, stored
    )

    assert outcome == "uncertain"
    assert len(state["writes"]) == 1


def test_spot_unverified_result(
    trading_desk, selection
):
    desk, state = trading_desk
    stored = stored_order(desk, selection)

    original = desk.execute.side_effect

    def execute(request):
        response = original(request)

        if request["operation"] == "new_order":
            response.order.verified = False

        return response

    desk.execute.side_effect = execute

    outcome, _ = W.execute_confirmed_spot_order(
        desk, stored
    )

    assert outcome == "unconfirmed"
    assert len(state["writes"]) == 1


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_spot_native_preview(
    trading_desk, selection, side
):
    desk, state = trading_desk

    desk.capabilities.return_value.append("preview_order")

    original = desk.execute.side_effect

    def execute(request):
        if request["operation"] == "preview_order":
            response = original({
                **request,
                "operation": "resolve_instrument",
            })

            response.operation = "preview_order"

            response.data = {
                "validation_status": "valid",
                "quantity": "0.1",
                "limit_price": "60000",
                "estimated_notional": "6000",
                "required_asset": (
                    "USDT" if side == "BUY" else "UBTC"
                ),
                "required": (
                    "6000" if side == "BUY" else "0.1"
                ),
                "available": (
                    "10000" if side == "BUY" else "2"
                ),
                "minimum_notional": "10",
            }

            return response

        return original(request)

    desk.execute.side_effect = execute

    stored = stored_order(
        desk, selection, side=side
    )

    preview = stored["_web_spot_preview"]

    assert preview["minimum_notional"] == "10"

    assert preview["required_asset"] == (
        "USDT" if side == "BUY" else "UBTC"
    )

    assert state["writes"] == []

    outcome, _ = W.execute_confirmed_spot_order(
        desk, stored
    )

    assert outcome == "verified"
    assert len(state["writes"]) == 1


def test_spot_confirmation_consumed_once():
    auth = W.AuthStore()
    token, session = auth.create(authenticated=True)

    auth.order_previews[token] = (
        "confirmation",
        auth.clock() + W.ORDER_PREVIEW_TTL,
        {"operation": "spot_new_order"},
    )

    status, _, request = W.consume_order_preview(
        auth, token, session.csrf, "confirmation"
    )

    assert status == 200
    assert request["operation"] == "spot_new_order"

    status, _, _ = W.consume_order_preview(
        auth, token, session.csrf, "confirmation"
    )

    assert status == 409
