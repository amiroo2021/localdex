from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from test_webtrade_order_http import (
    environment, http, login, hidden,
    preview as order_preview,
    confirm as order_confirm,
)


@pytest.fixture
def venue(environment):
    server, desk = environment
    original = desk.execute.side_effect

    state = {
        "current": 20,
        "maximum": 40,
        "mode": "cross",
        "writes": [],
        "apply": True,
    }

    desk.capabilities.return_value += [
        "ladder", "get_leverage", "set_leverage",
    ]

    def execute(request):
        op = request["operation"]

        if op not in {"get_leverage", "set_leverage"}:
            return original(request)

        if op == "set_leverage":
            assert request["confirmed"] is True
            assert request["dry_run"] is False
            assert request["expected_current"] == state["current"]
            assert request["expected_margin_mode"] == state["mode"]

            state["writes"].append(dict(request))

            if state["apply"]:
                state["current"] = request["leverage"]

        return SimpleNamespace(
            operation=op,
            exchange=request["exchange"],
            account=request["account"],
            success=True,
            data={
                "verified": True,
                "leverage": {
                    "symbol": request["symbol"],
                    "current": state["current"],
                    "maximum": state["maximum"],
                    "margin_mode": state["mode"],
                },
            },
        )

    desk.execute.side_effect = execute

    return server, desk, state


def selection(csrf, flow="new_order", **extra):
    return {
        "csrf": csrf,
        "exchange": "example",
        "account": "account1",
        "chain": "",
        "symbol": "BTC",
        "flow": flow,
        **extra,
    }


def preview(server, cookie, csrf, flow="new_order", target="40"):
    return http(
        server,
        "POST",
        "/futures/leverage-preview",
        cookie,
        selection(csrf, flow, leverage=target),
    )


def reviewed(server, cookie, csrf, flow="new_order", target="40"):
    status, _, body = preview(
        server, cookie, csrf, flow, target
    )

    assert status == 200, body
    assert "Confirm Leverage Change" in body

    return hidden(body, "confirmation")


def confirm(server, cookie, csrf, token, **extra):
    return http(
        server,
        "POST",
        "/futures/leverage-confirm",
        cookie,
        {
            "csrf": csrf,
            "confirmation": token,
            **extra,
        },
    )


@pytest.mark.parametrize("flow", ["new_order", "ladder"])
@pytest.mark.parametrize("current", [20, 40])
def test_complete_workflow(venue, flow, current):
    server, desk, state = venue
    state["current"] = current

    cookie, csrf = login(server)

    route = (
        "/futures/ladder-resolve"
        if flow == "ladder"
        else "/futures/resolve"
    )

    form = selection(csrf, flow)
    form.pop("flow")

    status, _, body = http(
        server, "POST", route, cookie, form
    )

    assert status == 200, body
    assert "Current leverage" in body
    assert "Maximum leverage" in body
    assert "Change Leverage" in body
    assert f"{current}x" in body
    assert "40x" in body

    assert state["writes"] == []

    token = reviewed(
        server, cookie, csrf, flow, target="10"
    )

    assert state["writes"] == []

    status, _, body = confirm(
        server, cookie, csrf, token
    )

    assert status == 200, body
    assert "Leverage updated and verified" in body
    assert state["current"] == 10
    assert len(state["writes"]) == 1
    assert f'action="{route}"' in body

    assert confirm(
        server, cookie, csrf, token
    )[0] == 409

    assert len(state["writes"]) == 1


def test_unauthenticated_requests(venue):
    server, _, state = venue

    assert preview(
        server, None, "invalid"
    )[0] in {401, 403}

    assert confirm(
        server, None, "invalid", "invalid"
    )[0] in {401, 403}

    assert state["writes"] == []


def test_wrong_csrf(venue):
    server, _, state = venue
    cookie, csrf = login(server)

    assert preview(
        server, cookie, "wrong"
    )[0] == 403

    token = reviewed(server, cookie, csrf)

    assert confirm(
        server, cookie, "wrong", token
    )[0] == 403

    assert state["writes"] == []

    assert confirm(
        server, cookie, csrf, token
    )[0] == 200

    assert len(state["writes"]) == 1


def test_cross_session(venue):
    server, _, state = venue

    first, csrf1 = login(server)
    second, csrf2 = login(server)

    token = reviewed(server, first, csrf1)

    assert confirm(
        server, second, csrf2, token
    )[0] == 409

    assert state["writes"] == []

    assert confirm(
        server, first, csrf1, token
    )[0] == 200


def test_expired_confirmation(venue):
    server, _, state = venue
    cookie, csrf = login(server)

    token = reviewed(server, cookie, csrf)

    auth = server.auth

    with auth.lock:
        key = next(iter(auth.order_previews))
        expected, _, request = auth.order_previews[key]

        auth.order_previews[key] = (
            expected,
            auth.clock() - 1,
            request,
        )

    assert confirm(
        server, cookie, csrf, token
    )[0] == 409

    assert state["writes"] == []


def test_concurrent_confirmation(venue):
    server, _, state = venue
    cookie, csrf = login(server)

    token = reviewed(server, cookie, csrf)

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(
            lambda _: confirm(
                server, cookie, csrf, token
            )[0],
            range(8),
        ))

    assert statuses.count(200) == 1
    assert statuses.count(409) == 7
    assert len(state["writes"]) == 1


def test_confirmation_parameter_tampering(venue):
    server, _, state = venue
    cookie, csrf = login(server)

    token = reviewed(server, cookie, csrf)

    assert confirm(
        server, cookie, csrf, token,
        leverage="100",
    )[0] == 400

    assert state["writes"] == []

    assert confirm(
        server, cookie, csrf, token
    )[0] == 200

    assert state["current"] == 40


def test_stale_exchange_setting(venue):
    server, _, state = venue
    cookie, csrf = login(server)

    token = reviewed(server, cookie, csrf)

    state["current"] = 5

    assert confirm(
        server, cookie, csrf, token
    )[0] == 409

    assert state["writes"] == []


def test_uncertain_result_no_replay(venue):
    server, _, state = venue
    cookie, csrf = login(server)

    state["apply"] = False

    token = reviewed(server, cookie, csrf)

    assert confirm(
        server, cookie, csrf, token
    )[0] == 409

    assert confirm(
        server, cookie, csrf, token
    )[0] == 409

    assert len(state["writes"]) == 1


def test_order_token_cannot_change_leverage(venue):
    server, desk, state = venue
    cookie, csrf = login(server)

    token = order_preview(server, cookie, csrf)

    assert confirm(
        server, cookie, csrf, token
    )[0] == 409

    assert state["writes"] == []

    assert not any(
        call.args[0]["operation"] == "new_order"
        for call in desk.execute.call_args_list
    )


def test_leverage_token_cannot_submit_order(venue):
    server, desk, state = venue
    cookie, csrf = login(server)

    token = reviewed(server, cookie, csrf)

    status, _, _ = order_confirm(
        server, cookie, csrf, token
    )

    assert status in {400, 409, 422}
    assert state["writes"] == []

    assert not any(
        call.args[0]["operation"] == "new_order"
        for call in desk.execute.call_args_list
    )


@pytest.mark.parametrize("target", [
    "0", "-1", "41", "1.5", "NaN",
])
def test_invalid_target(venue, target):
    server, _, state = venue
    cookie, csrf = login(server)

    assert preview(
        server, cookie, csrf, target=target
    )[0] == 422

    assert state["writes"] == []


def test_refresh_is_read_only(venue):
    server, _, state = venue
    cookie, csrf = login(server)

    status, _, body = http(
        server,
        "POST",
        "/futures/leverage-refresh",
        cookie,
        selection(csrf),
    )

    assert status == 200, body
    assert "Current leverage" in body
    assert state["writes"] == []
