from plugins.trade.wizard import WizardState, TradeWizard as Wizard

from types import SimpleNamespace
from plugins.trade.tradedesk import TradeDesk


def make_wizard():
    state = WizardState(
        exchange="aster",
        account="alpha",
        symbol="BTCUSDT",
        flow="ladder",
        resolved_instrument={
            "symbol": "BTCUSDT",
            "base": "BTC",
            "price": "46174.5",
        },
        ladder={
            "symbol": "BTCUSDT",
            "distribution": "uniform",
        },
    )

    calls = []

    def constraints(request):
        calls.append(request)
        return {
            "maximum_orders": 200,
            "maximum_size": "0.76",
            "minimum_limit_price": "21550",
            "maximum_limit_price": "108000",
        }

    wizard = Wizard.__new__(Wizard)

    wizard._state_for = lambda key: state
    wizard._desk = SimpleNamespace(
        ladder_input_constraints=constraints
    )

    return wizard, state, calls


def test_progressive_ladder_headers_and_back():
    wizard, state, calls = make_wizard()

    screen = wizard._handle_ladder_side((1,), "side:buy")

    assert "Ladder 🔵 BTC" in screen.text
    assert "Max orders for BTC: 200" in screen.text

    state.ladder["order_count"] = 50

    screen = wizard._render_ladder_total_volume((1,))

    assert "50 orders" in screen.text
    assert "Exchange max per order: 0.76 BTC" in screen.text
    assert "Max total volume" not in screen.text
    assert "size cap" not in screen.text

    screen = wizard._handle_ladder_text_callback(
        (1,), "back", "total_volume"
    )

    assert "Max orders for BTC: 200" in screen.text
    assert "50 orders" not in screen.text

    state.ladder["order_count"] = 40
    state.ladder["total_volume"] = "15"

    screen = wizard._render_ladder_start_price((1,))

    assert "40 orders - Vol: 15" in screen.text
    assert "Current BTC price: 46,174.5" in screen.text

    state.ladder["start_price"] = "45000"

    screen = wizard._render_ladder_end_price((1,))

    assert "Start: 45,000" in screen.text
    assert "Exchange minimum limit price: 21,550" in screen.text

    assert len(calls) == 1
    assert calls[0]["side"] == "buy"


def test_sell_guidance_and_error_screen():
    wizard, state, calls = make_wizard()

    wizard._handle_ladder_side((1,), "side:sell")

    state.ladder.update({
        "order_count": 50,
        "total_volume": "15",
        "start_price": "50000",
    })

    screen = wizard._render_ladder_text_error(
        (1,),
        "awaiting_ladder_end_price",
        "Invalid price",
    )

    assert "Ladder 🔴 BTC" in screen.text
    assert "Exchange maximum limit price: 108,000" in screen.text
    assert "Invalid price" in screen.text
    assert "\n\nInvalid price" in screen.text
    assert len(calls) == 1
    assert calls[0]["side"] == "sell"


def test_stale_guidance_not_reused_for_another_side():
    wizard, state, calls = make_wizard()

    wizard._handle_ladder_side((1,), "side:buy")

    state.ladder["side"] = "sell"

    screen = wizard._render_ladder_order_count((1,))

    assert "Ladder 🔴 BTC" in screen.text
    assert "Max orders" not in screen.text


def test_missing_constraints_are_omitted():
    wizard, state, calls = make_wizard()
    wizard._desk.ladder_input_constraints = lambda request: {}

    screen = wizard._handle_ladder_side((1,), "side:buy")

    assert "Ladder 🔵 BTC" in screen.text
    assert "Enter Number of Orders:" in screen.text
    assert "Max orders" not in screen.text


def test_tradedesk_guidance_routes_only_read_only_accessor(monkeypatch):
    desk = TradeDesk()
    requests = []

    def constraints(request):
        requests.append(request)
        return {
            "maximum_orders": 200,
            "minimum_limit_price": "21550",
            "trading_account": "hidden",
            "private_key": "hidden",
        }

    monkeypatch.setattr(desk, "_ensure_loaded", lambda: None)
    monkeypatch.setattr(
        desk, "_agents",
        {"aster": SimpleNamespace(ladder_constraints=constraints)},
    )

    result = desk.ladder_input_constraints({
        "exchange": "aster",
        "account": "alpha",
        "symbol": "BTCUSDT",
        "side": "buy",
    })

    assert result == {
        "maximum_orders": 200,
        "minimum_limit_price": "21550",
    }

    assert len(requests) == 1
    assert requests[0]["symbol"] == "BTCUSDT"
    assert requests[0]["side"] == "buy"


def test_explicit_total_volume_limit_is_displayed():
    wizard, state, calls = make_wizard()

    wizard._desk.ladder_input_constraints = lambda request: {
        "maximum_size": "1000",
        "maximum_total_volume": "38",
    }

    wizard._handle_ladder_side((1,), "side:buy")
    state.ladder["order_count"] = 200

    screen = wizard._render_ladder_total_volume((1,))

    assert "Max total volume: 38 BTC" in screen.text
    assert "Exchange max per order: 1,000 BTC" in screen.text
    assert "200,000" not in screen.text


def test_unavailable_limits_are_not_displayed():
    wizard, state, calls = make_wizard()

    wizard._desk.ladder_input_constraints = lambda request: {
        "maximum_orders": None,
        "maximum_size": "0",
        "maximum_total_volume": None,
        "minimum_limit_price": None,
        "maximum_limit_price": None,
    }

    screen = wizard._handle_ladder_side((1,), "side:buy")

    assert "Max orders" not in screen.text

    state.ladder["order_count"] = 100

    screen = wizard._render_ladder_total_volume((1,))

    assert "Max total volume" not in screen.text
    assert "Exchange max per order" not in screen.text

    screen = wizard._render_ladder_end_price((1,))

    assert "limit price" not in screen.text


def test_price_boundary_displays_quote_currency():
    wizard, state, calls = make_wizard()

    state.resolved_instrument["quote"] = "USDT"

    wizard._handle_ladder_side((1,), "side:buy")

    screen = wizard._render_ladder_end_price((1,))

    assert "Exchange minimum limit price: 21,550 USDT" in screen.text

    wizard._handle_ladder_side((1,), "side:sell")

    screen = wizard._render_ladder_end_price((1,))

    assert "Exchange maximum limit price: 108,000 USDT" in screen.text
