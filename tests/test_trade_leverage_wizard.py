from types import SimpleNamespace

import pytest

from plugins.trade import wizard
from plugins.trade.leverage import LeverageInfo
from plugins.trade.canonical import make_success


class FakeDesk:
    def __init__(self, current=20, supported=True):
        self.current = current
        self.supported = supported
        self.requests = []

    def capabilities(self, exchange):
        if not self.supported:
            return []
        return ["get_leverage", "set_leverage"]

    def execute(self, request):
        self.requests.append(dict(request))

        if request["operation"] == "set_leverage":
            assert request["confirmed"] is True
            assert request["dry_run"] is False
            assert request["expected_current"] == self.current
            self.current = request["leverage"]

        info = LeverageInfo(
            request["symbol"], self.current, 40, "cross"
        )

        return make_success(
            operation=request["operation"],
            exchange=request["exchange"],
            account=request["account"],
            data={
                "leverage": info.to_dict(),
                "verified": True,
            },
        )


def setup(flow, current=20, supported=True):
    desk = FakeDesk(current, supported)
    state = wizard.WizardState()
    state.exchange = "hyperliquid"
    state.account = "TEST"
    state.symbol = "BTC"
    state.flow = flow
    state.order["symbol"] = "BTC"
    state.ladder["symbol"] = "BTC"

    # Bind the real wizard methods without starting Telegram.
    cls = next(
        c for c in vars(wizard).values()
        if isinstance(c, type)
        and "_continue_after_symbol" in vars(c)
    )

    obj = object.__new__(cls)
    obj._desk = desk
    obj._state_for = lambda key: state
    obj._is_mt5 = lambda st: False
    obj._mt5_live_quote_lines = lambda st: []
    obj._new_order_symbol_line = lambda st: st.symbol
    obj._exchange_display = lambda ex: ex
    obj._invalidate_list_screens = lambda key: None

    return obj, state, desk


@pytest.mark.parametrize("flow", ["new_order", "ladder"])
@pytest.mark.parametrize("current", [20, 40])
def test_side_screen_always_offers_change(flow, current):
    obj, state, desk = setup(flow, current)
    screen = obj._continue_after_symbol((1,))

    assert f"Current leverage: {current}x" in screen.text
    assert "Maximum leverage: 40x" in screen.text
    assert any(
        "Change Leverage" in b["text"]
        for row in screen.buttons for b in row
    )
    assert len(desk.requests) == 1
    assert desk.requests[0]["operation"] == "get_leverage"


@pytest.mark.parametrize("flow", ["new_order", "ladder"])
def test_change_requires_confirmation(flow):
    obj, state, desk = setup(flow, 40)
    key = (1,)

    obj._continue_after_symbol(key)
    obj._dispatch_callback(key, "lev:open")
    obj._dispatch_callback(key, "lev:value:10")

    assert state.state == "leverage_confirm"
    assert desk.current == 40

    token = state.leverage_token

    obj._dispatch_callback(key, f"lev:confirm:{token}")

    assert desk.current == 10
    assert state.state == f"{flow}_side"
    assert sum(
        r["operation"] == "set_leverage"
        for r in desk.requests
    ) == 1

    # A duplicate confirmation cannot submit another write.
    obj._dispatch_callback(key, f"lev:confirm:{token}")

    assert sum(
        r["operation"] == "set_leverage"
        for r in desk.requests
    ) == 1


@pytest.mark.parametrize("flow", ["new_order", "ladder"])
def test_unsupported_exchange_unchanged(flow):
    obj, state, desk = setup(flow, supported=False)
    screen = obj._continue_after_symbol((1,))

    assert "Current leverage:" not in screen.text
    assert desk.requests == []


def test_custom_invalid_input():
    obj, state, desk = setup("ladder")
    key = (1,)

    obj._continue_after_symbol(key)
    obj._dispatch_callback(key, "lev:open")
    obj._dispatch_callback(key, "lev:custom")

    screen = obj.handle_text(key, "41")

    assert "Invalid leverage" in screen.text
    assert state.state == "awaiting_leverage"
    assert desk.current == 20
