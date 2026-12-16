from types import SimpleNamespace

import pytest

import webtrade


class Desk:
    def __init__(self, current=20, supported=True):
        self.current = current
        self.supported = supported
        self.maximum = 40
        self.requests = []
        self.apply = True

    def capabilities(self, exchange):
        return (
            ["new_order", "ladder", "get_leverage", "set_leverage"]
            if self.supported else ["new_order", "ladder"]
        )

    def execute(self, request):
        self.requests.append(dict(request))

        if request["operation"] == "set_leverage":
            assert request["confirmed"] is True
            assert request["dry_run"] is False
            assert request["expected_current"] == self.current
            assert request["expected_margin_mode"] == "cross"

            if self.apply:
                self.current = request["leverage"]

        return SimpleNamespace(
            success=True,
            operation=request["operation"],
            exchange=request["exchange"],
            account=request["account"],
            data={
                "verified": True,
                "leverage": {
                    "symbol": request["symbol"],
                    "current": self.current,
                    "maximum": self.maximum,
                    "margin_mode": "cross",
                },
            },
        )


SELECTION = {
    "exchange": "hyperliquid",
    "account": "TEST",
    "chain": "",
}

SESSION = SimpleNamespace(csrf="synthetic-csrf")


@pytest.fixture
def resolved(monkeypatch):
    monkeypatch.setattr(
        webtrade,
        "resolve_futures_instrument",
        lambda *a, **k: (
            200, SimpleNamespace(success=True)
        ),
    )

    monkeypatch.setattr(
        webtrade,
        "instrument_info",
        lambda response: {"symbol": "BTC"},
    )


def form(flow="new_order", leverage="40"):
    return {
        **SELECTION,
        "symbol": "BTC",
        "flow": flow,
        "leverage": leverage,
    }


def writes(desk):
    return [
        r for r in desk.requests
        if r["operation"] == "set_leverage"
    ]


@pytest.mark.parametrize("flow", ["new_order", "ladder"])
@pytest.mark.parametrize("current", [20, 40])
def test_leverage_panel(flow, current):
    desk = Desk(current)

    html = webtrade.futures_leverage_panel(
        SESSION, desk, SELECTION, "BTC", flow
    )

    assert "Current leverage" in html
    assert "Maximum leverage" in html
    assert f"{current}x" in html
    assert "40x" in html
    assert "Change Leverage" in html
    assert "/futures/leverage-preview" in html
    assert ("Set Maximum" in html) == (current < 40)
    assert writes(desk) == []


def test_unsupported_venue():
    desk = Desk(supported=False)

    assert webtrade.futures_leverage_panel(
        SESSION, desk, SELECTION, "BTC", "ladder"
    ) == ""

    assert desk.requests == []


@pytest.mark.parametrize("flow", ["new_order", "ladder"])
def test_preview_and_confirm(resolved, flow):
    desk = Desk(40)

    stored = webtrade.prepare_futures_leverage(
        desk, form(flow, "10")
    )

    assert writes(desk) == []

    outcome, actual = (
        webtrade.execute_confirmed_futures_leverage(
            desk, stored
        )
    )

    assert outcome == "verified"
    assert actual.current == 10
    assert len(writes(desk)) == 1

    html = webtrade.futures_leverage_return_form(
        SESSION, stored
    )

    route = (
        "/futures/ladder-resolve"
        if flow == "ladder" else "/futures/resolve"
    )

    assert f'action="{route}"' in html


@pytest.mark.parametrize("value", [
    "0", "-1", "41", "1.5", "NaN", ""
])
def test_invalid_leverage(resolved, value):
    desk = Desk()

    with pytest.raises(ValueError):
        webtrade.prepare_futures_leverage(
            desk, form(leverage=value)
        )

    assert writes(desk) == []


def test_stale_confirmation(resolved):
    desk = Desk()

    stored = webtrade.prepare_futures_leverage(
        desk, form()
    )

    desk.current = 10

    outcome, actual = (
        webtrade.execute_confirmed_futures_leverage(
            desk, stored
        )
    )

    assert outcome == "changed"
    assert writes(desk) == []


def test_same_leverage_no_write(resolved):
    desk = Desk(40)

    stored = webtrade.prepare_futures_leverage(
        desk, form()
    )

    outcome, actual = (
        webtrade.execute_confirmed_futures_leverage(
            desk, stored
        )
    )

    assert outcome == "unchanged"
    assert actual.current == 40
    assert writes(desk) == []


def test_uncertain_result_never_retries(resolved):
    desk = Desk()
    desk.apply = False

    stored = webtrade.prepare_futures_leverage(
        desk, form()
    )

    outcome, actual = (
        webtrade.execute_confirmed_futures_leverage(
            desk, stored
        )
    )

    assert outcome == "uncertain"
    assert actual.current == 20
    assert len(writes(desk)) == 1


def test_wrong_confirmation_type():
    desk = Desk()

    assert webtrade.execute_confirmed_futures_leverage(
        desk, {"operation": "new_order"}
    ) == ("wrong_type", None)

    assert desk.requests == []
