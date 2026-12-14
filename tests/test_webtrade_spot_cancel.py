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


def group(symbol, side, ids):
    return SimpleNamespace(
        symbol=symbol,
        side=side,
        count=len(ids),
        order_ids=list(ids),
        total_size="0.2",
        vwap="50000",
        min_price="49000",
        max_price="51000",
    )


@pytest.fixture
def desk():
    d = Mock()

    d.list_exchanges.return_value = ["example"]
    d.list_accounts.return_value = ["account1"]
    d.capabilities.return_value = [
        "balance", "orders", "cancel_orders"
    ]

    groups = [
        group("BTCUSDT", "BUY", ["a", "b"]),
        group("BTCUSDT", "SELL", ["c"]),
        group("ETHUSDT", "BUY", ["d"]),
    ]

    def execute(request):
        assert request["operation"] in {
            "orders", "open_orders"
        }

        return SimpleNamespace(
            success=True,
            operation=request["operation"],
            exchange=request["exchange"],
            account=request["account"],
            order_groups=groups,
            open_order_count=sum(
                item.count for item in groups
            ),
        )

    d.execute.side_effect = execute

    return d, groups


def form(selection, **changes):
    return {
        **selection,
        "symbol": "BTCUSDT",
        "side": "BUY",
        **changes,
    }


def test_cancel_supported(desk):
    d, _ = desk

    assert W.spot_cancel_supported(d, "example")


def test_balance_only_unsupported(desk):
    d, _ = desk

    d.capabilities.return_value = ["balance"]

    assert not W.spot_cancel_supported(d, "example")


def test_cancel_without_orders_unsupported(desk):
    d, _ = desk

    d.capabilities.return_value = ["cancel_orders"]

    assert not W.spot_cancel_supported(d, "example")


def test_cancel_buy_scope(desk, selection):
    d, _ = desk

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    target = stored["_web_spot_cancel_snapshot"]

    assert stored["operation"] == "spot_cancel_orders"
    assert target["symbol"] == "BTCUSDT"
    assert target["side"] == "BUY"
    assert target["count"] == 2
    assert target["order_ids"] == ("a", "b")


def test_cancel_sell_scope(desk, selection):
    d, _ = desk

    stored = W.prepare_spot_cancellation(
        d, form(selection, side="SELL")
    )

    target = stored["_web_spot_cancel_snapshot"]

    assert target["count"] == 1
    assert target["order_ids"] == ("c",)


def test_other_instrument_scope(desk, selection):
    d, _ = desk

    stored = W.prepare_spot_cancellation(
        d, form(selection, symbol="ETHUSDT")
    )

    target = stored["_web_spot_cancel_snapshot"]

    assert target["order_ids"] == ("d",)


@pytest.mark.parametrize("changes", [
    {"symbol": ""},
    {"symbol": "SOLUSDT"},
    {"side": "LONG"},
    {"side": ""},
    {"account": "unknown"},
    {"exchange": "unknown"},
    {"chain": "unknown"},
])
def test_invalid_scope(desk, selection, changes):
    d, _ = desk

    with pytest.raises(ValueError):
        W.prepare_spot_cancellation(
            d, form(selection, **changes)
        )


def test_scope_unchanged(desk, selection):
    d, _ = desk

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    assert W.spot_cancellation_scope_unchanged(
        d, stored
    )


def test_scope_changed_count(desk, selection):
    d, groups = desk

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    groups[0].count = 3
    groups[0].order_ids.append("e")

    assert not W.spot_cancellation_scope_unchanged(
        d, stored
    )


def test_scope_changed_ids(desk, selection):
    d, groups = desk

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    groups[0].order_ids = ["a", "replacement"]

    assert not W.spot_cancellation_scope_unchanged(
        d, stored
    )


def test_scope_changed_price(desk, selection):
    d, groups = desk

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    groups[0].vwap = "50500"

    assert not W.spot_cancellation_scope_unchanged(
        d, stored
    )


def test_opposite_side_not_targeted(desk, selection):
    d, groups = desk

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    groups[1].order_ids = ["new-sell"]

    assert W.spot_cancellation_scope_unchanged(
        d, stored
    )


def test_other_instrument_not_targeted(desk, selection):
    d, groups = desk

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    groups[2].order_ids = ["new-eth-buy"]

    assert W.spot_cancellation_scope_unchanged(
        d, stored
    )


def test_target_disappeared(desk, selection):
    d, groups = desk

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    groups.pop(0)

    assert not W.spot_cancellation_scope_unchanged(
        d, stored
    )


def test_duplicate_group_rejected(desk, selection):
    d, groups = desk

    groups.append(
        group("BTCUSDT", "BUY", ["extra"])
    )

    with pytest.raises(ValueError):
        W.prepare_spot_cancellation(
            d, form(selection)
        )


def test_duplicate_ids_rejected(desk, selection):
    d, groups = desk

    groups[0].order_ids = ["a", "a"]

    with pytest.raises(ValueError):
        W.prepare_spot_cancellation(
            d, form(selection)
        )


def test_incomplete_ids_rejected(desk, selection):
    d, groups = desk

    groups[0].order_ids = ["a"]

    with pytest.raises(ValueError):
        W.prepare_spot_cancellation(
            d, form(selection)
        )


def test_capability_removed(desk, selection):
    d, _ = desk

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    d.capabilities.return_value.remove(
        "cancel_orders"
    )

    assert not W.spot_cancellation_scope_unchanged(
        d, stored
    )


def test_wrong_confirmation_type(desk):
    d, _ = desk

    assert not W.spot_cancellation_scope_unchanged(
        d, {"operation": "spot_ladder"}
    )

    d.execute.assert_not_called()


def test_no_write_during_scope_validation(
    desk, selection
):
    d, _ = desk

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    W.spot_cancellation_scope_unchanged(d, stored)

    assert all(
        call.args[0]["operation"] == "orders"
        for call in d.execute.call_args_list
    )


@pytest.fixture
def session():
    return SimpleNamespace(csrf="synthetic-csrf")


@pytest.fixture
def live_desk(desk):
    d, groups = desk
    original = d.execute.side_effect

    state = {
        "writes": [],
        "timeout": False,
        "remove_targets": True,
        "remove_other": False,
        "verified": True,
        "post_read_failure": False,
    }

    def execute(request):
        if request["operation"] != "cancel_orders":
            if (
                state["writes"]
                and state["post_read_failure"]
            ):
                raise TimeoutError("synthetic read failure")

            return original(request)

        state["writes"].append(dict(request))

        ids = set(request["order_ids"])

        if state["remove_targets"]:
            for item in list(groups):
                if (
                    item.symbol == request["symbol"]
                    and item.side == request["side"]
                ):
                    item.order_ids = [
                        oid for oid in item.order_ids
                        if oid not in ids
                    ]

                    item.count = len(item.order_ids)

                    if not item.count:
                        groups.remove(item)

        if state["remove_other"]:
            groups[:] = [
                item for item in groups
                if item.side != "SELL"
            ]

        if state["timeout"]:
            raise TimeoutError("synthetic timeout")

        return SimpleNamespace(
            success=state["verified"],
            operation="cancel_orders",
            exchange=request["exchange"],
            account=request["account"],
            cancel_group=SimpleNamespace(
                symbol=request["symbol"],
                side=request["side"],
                targeted_order_count=len(ids),
                cancelled_order_count=len(ids),
                confirmed_absent_count=len(ids),
                remaining_target_count=0,
                verified=state["verified"],
                partial=False,
                status="success",
            ),
        )

    d.execute.side_effect = execute

    return d, groups, state


def test_exact_cancel_ids(desk, selection):
    d, _ = desk

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    assert W.spot_cancel_exact_ids(
        stored["_web_spot_cancel_snapshot"]
    ) == ("a", "b")


def test_missing_ids_disable_cancel(desk, selection):
    d, groups = desk

    groups[0].order_ids = None

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    with pytest.raises(ValueError):
        W.spot_cancel_exact_ids(
            stored["_web_spot_cancel_snapshot"]
        )


@pytest.mark.parametrize("ids", [
    (),
    ("a",),
    ("a", "a"),
    ("a", "None"),
    ("a", ""),
    ("a", " b"),
])
def test_invalid_exact_ids(ids):
    with pytest.raises(ValueError):
        W.spot_cancel_exact_ids({
            "order_ids": ids,
            "count": 2,
        })


def test_cancel_selection_page(
    desk, selection, session
):
    d, _ = desk

    body = W.spot_cancel_selection_page(
        session, d, selection
    )

    assert "BTCUSDT BUY" in body
    assert "BTCUSDT SELL" in body
    assert "ETHUSDT BUY" in body
    assert body.count(
        'action="/spot/cancel-preview"'
    ) == 3


def test_cancel_selection_missing_ids(
    desk, selection, session
):
    d, groups = desk

    groups[0].order_ids = None

    body = W.spot_cancel_selection_page(
        session, d, selection
    )

    assert "Cancellation disabled" in body
    assert body.count(
        'action="/spot/cancel-preview"'
    ) == 2


def test_empty_cancel_selection(
    desk, selection, session
):
    d, groups = desk
    groups.clear()

    body = W.spot_cancel_selection_page(
        session, d, selection
    )

    assert "No open orders" in body
    assert "/spot/cancel-preview" not in body


def test_cancel_review(desk, selection, session):
    d, _ = desk

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    body = W.spot_cancel_review(
        session, stored, "synthetic-confirmation"
    )

    assert "Confirm Live Cancellation" in body
    assert 'action="/spot/cancel-confirm"' in body
    assert "synthetic-confirmation" in body
    assert "Targeted order IDs" in body


def test_live_exact_cancellation(
    live_desk, selection
):
    d, groups, state = live_desk

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    outcome, result, verification = (
        W.execute_confirmed_spot_cancellation(
            d, stored
        )
    )

    assert outcome == "verified"
    assert len(state["writes"]) == 1

    sent = state["writes"][0]

    assert sent["operation"] == "cancel_orders"
    assert sent["symbol"] == "BTCUSDT"
    assert sent["side"] == "BUY"
    assert sent["order_ids"] == ["a", "b"]
    assert sent["dry_run"] is False

    assert verification["absent"] == 2
    assert verification["remaining"] == 0
    assert verification["other_orders_missing"] == 0

    assert {
        (item.symbol, item.side)
        for item in groups
    } == {
        ("BTCUSDT", "SELL"),
        ("ETHUSDT", "BUY"),
    }


def test_live_sell_cancellation(
    live_desk, selection
):
    d, groups, state = live_desk

    stored = W.prepare_spot_cancellation(
        d, form(selection, side="SELL")
    )

    outcome, _, verification = (
        W.execute_confirmed_spot_cancellation(
            d, stored
        )
    )

    assert outcome == "verified"
    assert state["writes"][0]["order_ids"] == ["c"]
    assert verification["absent"] == 1

    assert any(
        item.symbol == "BTCUSDT"
        and item.side == "BUY"
        and item.order_ids == ["a", "b"]
        for item in groups
    )


def test_changed_scope_blocks_write(
    live_desk, selection
):
    d, groups, state = live_desk

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    groups[0].order_ids = ["a", "replacement"]

    outcome, _, _ = (
        W.execute_confirmed_spot_cancellation(
            d, stored
        )
    )

    assert outcome == "changed"
    assert state["writes"] == []


def test_missing_target_ids_blocks_write(
    live_desk, selection
):
    d, groups, state = live_desk

    groups[0].order_ids = None

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    outcome, _, _ = (
        W.execute_confirmed_spot_cancellation(
            d, stored
        )
    )

    assert outcome == "unavailable"
    assert state["writes"] == []


def test_missing_protected_ids_blocks_write(
    live_desk, selection
):
    d, groups, state = live_desk

    groups[1].order_ids = None

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    outcome, _, _ = (
        W.execute_confirmed_spot_cancellation(
            d, stored
        )
    )

    assert outcome == "unavailable"
    assert state["writes"] == []


def test_overlapping_ids_blocks_write(
    live_desk, selection
):
    d, groups, state = live_desk

    groups[1].order_ids = ["a"]

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    outcome, _, _ = (
        W.execute_confirmed_spot_cancellation(
            d, stored
        )
    )

    assert outcome == "unavailable"
    assert state["writes"] == []


@pytest.mark.parametrize("changes,expected", [
    (
        {"timeout": True},
        "absent_unconfirmed",
    ),
    (
        {"timeout": True, "remove_targets": False},
        "incomplete",
    ),
    (
        {"remove_targets": False},
        "incomplete",
    ),
    (
        {"remove_other": True},
        "scope_warning",
    ),
    (
        {"verified": False},
        "absent_unconfirmed",
    ),
    (
        {"post_read_failure": True},
        "uncertain",
    ),
])
def test_cancel_outcome_classification(
    live_desk, selection, changes, expected
):
    d, groups, state = live_desk

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    state.update(changes)

    outcome, _, verification = (
        W.execute_confirmed_spot_cancellation(
            d, stored
        )
    )

    assert outcome == expected
    assert len(state["writes"]) == 1


def test_wrong_cancel_type_no_write(live_desk):
    d, groups, state = live_desk

    outcome, _, _ = (
        W.execute_confirmed_spot_cancellation(
            d, {"operation": "spot_ladder"}
        )
    )

    assert outcome == "wrong_type"
    assert state["writes"] == []


def test_cancel_result_page(
    live_desk, selection, session
):
    d, groups, state = live_desk

    stored = W.prepare_spot_cancellation(
        d, form(selection)
    )

    outcome, result, verification = (
        W.execute_confirmed_spot_cancellation(
            d, stored
        )
    )

    body = W.spot_cancel_result(
        session, stored, outcome,
        result, verification,
    )

    assert "Spot cancellation verified" in body
    assert "Targeted orders absent" in body
    assert "No automatic retry" in body


def test_cancel_menu(desk, session):
    d, _ = desk

    status, body = W.discovery_page(
        session, "/spot", d,
        "exchange=example&account=account1",
    )

    assert status == 200
    assert "operation=cancel_orders" in body

    d.execute.assert_not_called()


def test_cancel_menu_selection(desk, session):
    d, _ = desk

    status, body = W.discovery_page(
        session, "/spot", d,
        "exchange=example&account=account1"
        "&operation=cancel_orders",
    )

    assert status == 200
    assert "/spot/cancel-preview" in body


def test_balance_only_no_cancel_menu(desk, session):
    d, _ = desk

    d.capabilities.return_value = ["balance"]

    status, body = W.discovery_page(
        session, "/spot", d,
        "exchange=example&account=account1",
    )

    assert status == 200
    assert "operation=cancel_orders" not in body


def test_cancel_token_single_use():
    auth = W.AuthStore()
    token, session = auth.create(authenticated=True)

    auth.order_previews[token] = (
        "synthetic-confirmation",
        auth.clock() + W.ORDER_PREVIEW_TTL,
        {"operation": "spot_cancel_orders"},
    )

    status, _, stored = W.consume_order_preview(
        auth, token, session.csrf,
        "synthetic-confirmation",
    )

    assert status == 200
    assert stored["operation"] == "spot_cancel_orders"

    status, _, _ = W.consume_order_preview(
        auth, token, session.csrf,
        "synthetic-confirmation",
    )

    assert status == 409
