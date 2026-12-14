"""Aftermath directional qualification: initial adapter contracts.

All exchange access is blocked.
No real credentials or transactions are used.
"""

import socket
from decimal import Decimal
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_aftermath_agent as A


CREDENTIALS = {
    "account": "qualification-test",
    "address": "0x" + "1" * 64,
}

MARKET = "qualification-market-btc"
OTHER_MARKET = "qualification-market-eth"


@pytest.fixture(autouse=True)
def isolate_adapter(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("Unexpected network or exchange access")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)

    monkeypatch.setattr(A, "_post_json", blocked)
    monkeypatch.setattr(A, "_sui_graphql", blocked)
    monkeypatch.setattr(A, "_execute_sui_transaction", blocked)
    monkeypatch.setattr(A, "_sign_and_submit", blocked)
    monkeypatch.setattr(A, "_submit_native_sl_tp", blocked)

    monkeypatch.setattr(
        A, "_lookup_credentials",
        lambda account: dict(CREDENTIALS)
        if account == CREDENTIALS["account"] else None,
    )

    monkeypatch.setattr(
        A, "_append_aftermath_write_log",
        lambda *args, **kwargs: None,
    )

    monkeypatch.setattr(
        A, "_log_cancel_group",
        lambda *args, **kwargs: None,
    )


def position(market, size):
    return {
        "marketId": market,
        "baseAssetAmount": str(size),
        "entryPrice": "50000",
        "unrealizedPnlUsd": "0",
    }


def install_positions(monkeypatch, rows):
    monkeypatch.setattr(
        A, "_account_positions",
        lambda credentials: {"positions": rows},
    )


@pytest.mark.parametrize(
    "side,expected",
    [
        ("long", "2"),
        ("short", "-3"),
        ("buy", "2"),
        ("sell", "-3"),
        ("LONG", "2"),
        ("SHORT", "-3"),
    ],
)
def test_position_selection_direction(
    monkeypatch, side, expected
):
    rows = [
        position(OTHER_MARKET, "9"),
        position(MARKET, "0"),
        position(MARKET, "-3"),
        position(MARKET, "2"),
    ]

    install_positions(monkeypatch, rows)

    selected = A._find_position(
        CREDENTIALS, MARKET, side
    )

    assert selected["marketId"] == MARKET
    assert selected["baseAssetAmount"] == expected


@pytest.mark.parametrize(
    "side,size",
    [
        ("long", "-3"),
        ("short", "2"),
        ("long", "0"),
        ("short", "0"),
    ],
)
def test_missing_direction_rejected(
    monkeypatch, side, size
):
    install_positions(
        monkeypatch, [position(MARKET, size)]
    )

    with pytest.raises(
        ValueError, match="matching position not found"
    ):
        A._find_position(CREDENTIALS, MARKET, side)


def test_wrong_market_rejected(monkeypatch):
    install_positions(
        monkeypatch, [position(OTHER_MARKET, "2")]
    )

    with pytest.raises(
        ValueError, match="matching position not found"
    ):
        A._find_position(
            CREDENTIALS, MARKET, "long"
        )


@pytest.mark.parametrize(
    "side,size,expected_order_side,expected_volume",
    [
        ("long", "2", "sell", Decimal("2")),
        ("short", "-3", "buy", Decimal("3")),
    ],
)
def test_close_constructs_reduce_only_market_request(
    monkeypatch,
    side,
    size,
    expected_order_side,
    expected_volume,
):
    install_positions(
        monkeypatch, [position(MARKET, size)]
    )

    # Capture the internal order request without
    # allowing any order submission.
    downstream = Mock()
    downstream.success = False

    new_order = Mock(return_value=downstream)

    monkeypatch.setattr(A, "_new_order", new_order)

    request = {
        "operation": "close_position",
        "account": CREDENTIALS["account"],
        "symbol": MARKET,
        "side": side,
        "dry_run": False,
    }

    result = A.execute(request)

    assert result is downstream

    new_order.assert_called_once()

    credentials, submitted = new_order.call_args.args

    assert credentials == CREDENTIALS
    assert submitted["symbol"] == MARKET
    assert submitted["side"] == expected_order_side
    assert submitted["order_type"] == "market"
    assert submitted["reduce_only"] is True
    assert Decimal(str(submitted["volume"])) == expected_volume
    assert submitted["dry_run"] is False

    # Original caller request must remain unchanged.
    assert request["side"] == side
    assert "reduce_only" not in request


@pytest.mark.parametrize("side", ["long", "short"])
def test_missing_position_never_submits(
    monkeypatch, side
):
    install_positions(monkeypatch, [])

    new_order = Mock()
    monkeypatch.setattr(A, "_new_order", new_order)

    result = A.execute({
        "operation": "close_position",
        "account": CREDENTIALS["account"],
        "symbol": MARKET,
        "side": side,
        "dry_run": False,
    })

    assert not result.success
    new_order.assert_not_called()


@pytest.mark.parametrize(
    "side,expected_native_side",
    [
        ("long", 0),
        ("short", 1),
    ],
)
@pytest.mark.parametrize(
    "operation,field,other_field",
    [
        ("set_tp", "takeProfitPrice", "stopLossPrice"),
        ("set_sl", "stopLossPrice", "takeProfitPrice"),
    ],
)
def test_native_protection_payload(
    monkeypatch,
    side,
    expected_native_side,
    operation,
    field,
    other_field,
):
    monkeypatch.setattr(
        A, "_numeric_account_id",
        lambda credentials: "123",
    )

    monkeypatch.setattr(
        A, "_resolve_cap_id",
        lambda credentials: "test-capability",
    )

    price = Decimal("55000")

    payload = A._native_sl_tp_payload(
        CREDENTIALS,
        market_id=MARKET,
        position_side=side,
        size=Decimal("2"),
        take_profit=price if operation == "set_tp" else None,
        stop_loss=price if operation == "set_sl" else None,
    )

    assert payload["marketId"] == MARKET
    assert payload["positionSide"] == expected_native_side
    assert payload["accountId"] == "123"
    assert payload["accountCapId"] == "test-capability"
    assert payload["walletAddress"] == CREDENTIALS["address"]
    assert payload[field] == float(price)
    assert other_field not in payload
    assert payload["size"].endswith("n")


@pytest.mark.parametrize(
    "side,expected",
    [
        ("buy", ["101", "103"]),
        ("sell", ["102"]),
    ],
)
def test_order_group_direction_filter(
    monkeypatch, side, expected
):
    market = {"marketId": MARKET}

    monkeypatch.setattr(
        A, "_find_market",
        lambda credentials, symbol: market,
    )

    monkeypatch.setattr(
        A, "_ch_id",
        lambda row: MARKET,
    )

    monkeypatch.setattr(
        A, "_market_symbol",
        lambda row: "BTC",
    )

    orders = [
        {"id": "101", "side": "buy"},
        {"id": "102", "side": "sell"},
        {"id": "103", "side": "buy"},
        {"id": "104"},
    ]

    monkeypatch.setattr(
        A, "_open_orders_for",
        lambda credentials, market_id: orders,
    )

    symbol, market_id, selected = (
        A._resolve_open_order_ids(
            CREDENTIALS, "BTC", side
        )
    )

    assert symbol == "BTC"
    assert market_id == MARKET
    assert [row["id"] for row in selected] == expected


@pytest.mark.parametrize("operation", ["set_tp", "set_sl"])
@pytest.mark.parametrize("side,size", [
    ("long", "2"),
    ("short", "-3"),
])
def test_string_zero_routes_to_protection_removal(
    monkeypatch, operation, side, size
):
    install_positions(
        monkeypatch, [position(MARKET, size)]
    )

    sentinel = object()

    remove = Mock(return_value=sentinel)

    monkeypatch.setattr(
        A, "_remove_native_protection", remove
    )

    request = {
        "operation": operation,
        "account": CREDENTIALS["account"],
        "symbol": MARKET,
        "side": side,
        "price": "0",
        "dry_run": False,
    }

    result = A.execute(request)

    assert result is sentinel

    remove.assert_called_once_with(
        CREDENTIALS, request, operation
    )


# PHASE_310I_3C_2B_1B
# Actual adapter payload and verification contracts.


def install_market_contract(monkeypatch):
    market = {
        "marketId": MARKET,
        "chId": MARKET,
        "symbol": "BTC",
    }

    def find_market(credentials, symbol):
        assert credentials == CREDENTIALS
        assert symbol in {MARKET, "BTC"}
        return dict(market)

    monkeypatch.setattr(
        A, "_find_market", find_market
    )

    monkeypatch.setattr(
        A, "_resolve_cap_id",
        lambda credentials: "test-capability",
    )

    monkeypatch.setattr(
        A, "_numeric_account_id",
        lambda credentials: "123",
    )

    monkeypatch.setattr(
        A.time, "sleep",
        lambda seconds: None,
    )


def directional_request(operation, side, **extra):
    return {
        "operation": operation,
        "account": CREDENTIALS["account"],
        "symbol": MARKET,
        "side": side,
        "dry_run": False,
        **extra,
    }


def accepted_submission():
    return {
        "submit_path": "/mock/submit/createOrders",
        "submit_payload": {
            "transactionBytes": "synthetic",
            "signatures": ["synthetic"],
        },
        "submit_response": {
            "digest": "synthetic-digest",
            "status": "success",
        },
        "transaction_digest": "synthetic-digest",
        "signing_digest": "synthetic-signing-digest",
        "transport": "mock",
    }


@pytest.mark.parametrize(
    "side,size,order_side,amount",
    [
        ("long", "2.125", "sell", 2.125),
        ("short", "-3.375", "buy", 3.375),
    ],
)
def test_actual_close_exchange_payload(
    monkeypatch, side, size, order_side, amount
):
    install_market_contract(monkeypatch)

    unrelated = position(OTHER_MARKET, "9")

    snapshots = Mock(side_effect=[
        {"positions": [
            position(MARKET, size),
            unrelated,
        ]},
        {"positions": [unrelated]},
    ])

    monkeypatch.setattr(
        A, "_account_positions", snapshots
    )

    submit = Mock(
        return_value=accepted_submission()
    )

    monkeypatch.setattr(
        A, "_sign_and_submit", submit
    )

    request = directional_request(
        "close_position", side
    )

    result = A.execute(request)

    assert result.success, result

    submit.assert_called_once()

    credentials, route, payload = (
        submit.call_args.args
    )

    assert credentials == CREDENTIALS
    assert route == "createOrders"

    assert payload["accountId"] == "test-capability"

    assert payload["deallocateFreeCollateral"] is False

    assert payload["metadata"] == {
        "sender": CREDENTIALS["address"],
        "gasFromAddressBalance": True,
    }

    assert payload["orders"] == [{
        "chId": MARKET,
        "type": "market",
        "side": order_side,
        "amount": amount,
        "reduceOnly": True,
    }]

    assert result.position_action.verified is True
    assert result.position_action.status == "closed"
    assert result.data["remaining_size"] == "0"
    assert result.data["verify_attempts"] == 1

    assert snapshots.call_count == 2
    assert request["side"] == side
    assert "reduce_only" not in request


@pytest.mark.parametrize(
    "side,size",
    [
        ("long", "2"),
        ("short", "-3"),
    ],
)
def test_actual_close_stale_then_verified(
    monkeypatch, side, size
):
    install_market_contract(monkeypatch)

    target = position(MARKET, size)
    unrelated = position(OTHER_MARKET, "7")

    snapshots = Mock(side_effect=[
        {"positions": [target, unrelated]},
        {"positions": [target, unrelated]},
        {"positions": [unrelated]},
    ])

    monkeypatch.setattr(
        A, "_account_positions", snapshots
    )

    submit = Mock(
        return_value=accepted_submission()
    )

    monkeypatch.setattr(
        A, "_sign_and_submit", submit
    )

    result = A.execute(
        directional_request(
            "close_position", side
        )
    )

    assert result.success, result
    assert result.position_action.verified is True
    assert result.data["verify_attempts"] == 2

    submit.assert_called_once()
    assert snapshots.call_count == 3


@pytest.mark.parametrize(
    "side,size",
    [
        ("long", "2"),
        ("short", "-3"),
    ],
)
def test_actual_close_remaining_position_pending(
    monkeypatch, side, size
):
    install_market_contract(monkeypatch)

    snapshots = Mock(return_value={
        "positions": [
            position(MARKET, size),
        ]
    })

    monkeypatch.setattr(
        A, "_account_positions", snapshots
    )

    submit = Mock(
        return_value=accepted_submission()
    )

    monkeypatch.setattr(
        A, "_sign_and_submit", submit
    )

    result = A.execute(
        directional_request(
            "close_position", side
        )
    )

    assert not result.success
    assert result.position_action.verified is False
    assert result.position_action.status == "pending"

    assert Decimal(
        result.data["remaining_size"]
    ) == abs(Decimal(size))

    assert result.data["verify_attempts"] == 4
    assert snapshots.call_count == 5

    submit.assert_called_once()


@pytest.mark.parametrize(
    "side,size",
    [
        ("long", "2"),
        ("short", "-3"),
    ],
)
def test_actual_close_rejected_execution(
    monkeypatch, side, size
):
    install_market_contract(monkeypatch)

    snapshots = Mock(return_value={
        "positions": [
            position(MARKET, size),
        ]
    })

    monkeypatch.setattr(
        A, "_account_positions", snapshots
    )

    rejected = accepted_submission()

    rejected["submit_response"]["status"] = "failed"

    submit = Mock(return_value=rejected)

    monkeypatch.setattr(
        A, "_sign_and_submit", submit
    )

    result = A.execute(
        directional_request(
            "close_position", side
        )
    )

    assert not result.success
    assert result.position_action.verified is False
    assert result.position_action.status == "failed"
    assert result.data["verify_attempts"] == 0

    submit.assert_called_once()
    assert snapshots.call_count == 1


def protection_ticket(
    object_id, market, closing_side, field, price
):
    return {
        "objectId": object_id,
        "marketId": market,
        "side": closing_side,
        "orderState": {"active": {}},
        "slTp": {
            "takeProfitPrice": None,
            "stopLossPrice": None,
            field: price,
        },
    }


@pytest.mark.parametrize(
    "side,size,native_side,closing_side",
    [
        ("long", "2", 0, 1),
        ("short", "-3", 1, 0),
    ],
)
@pytest.mark.parametrize(
    "operation,field,other_field",
    [
        ("set_tp", "takeProfitPrice", "stopLossPrice"),
        ("set_sl", "stopLossPrice", "takeProfitPrice"),
    ],
)
def test_actual_native_protection_exchange_payload(
    monkeypatch,
    side,
    size,
    native_side,
    closing_side,
    operation,
    field,
    other_field,
):
    install_market_contract(monkeypatch)

    install_positions(monkeypatch, [
        position(MARKET, size),
        position(OTHER_MARKET, "9"),
    ])

    price = "55000" if (
        (side == "long" and operation == "set_tp")
        or
        (side == "short" and operation == "set_sl")
    ) else "45000"

    existing = protection_ticket(
        "existing", MARKET, closing_side,
        field, price,
    )

    wrong_direction = protection_ticket(
        "wrong-direction", MARKET,
        1 - closing_side, field, price,
    )

    wrong_market = protection_ticket(
        "wrong-market", OTHER_MARKET,
        closing_side, field, price,
    )

    new_ticket = protection_ticket(
        "new-target", MARKET, closing_side,
        field, price,
    )

    snapshots = Mock(side_effect=[
        [existing],
        [
            existing,
            wrong_direction,
            wrong_market,
            new_ticket,
        ],
    ])

    monkeypatch.setattr(
        A, "_stop_orders_for_markets", snapshots
    )

    post = Mock(return_value={
        "txKind": "synthetic-native-kind",
    })

    monkeypatch.setattr(A, "_post_json", post)

    submit = Mock(return_value={
        "execution_status": "SUCCESS",
        "effects_digest": "synthetic-effects",
    })

    monkeypatch.setattr(
        A, "_submit_native_sl_tp", submit
    )

    result = A.execute(
        directional_request(
            operation, side, price=price
        )
    )

    assert result.success, result

    post.assert_called_once()

    credentials, path, payload = (
        post.call_args.args
    )

    assert credentials == CREDENTIALS

    assert path == (
        "/api/perpetuals/account/transactions/"
        "place-sl-tp-orders"
    )

    assert payload["marketId"] == MARKET
    assert payload["accountId"] == "123"
    assert payload["accountCapId"] == "test-capability"

    assert payload["walletAddress"] == (
        CREDENTIALS["address"]
    )

    assert payload["positionSide"] == native_side
    assert payload[field] == float(price)
    assert other_field not in payload

    assert payload["size"] == (
        f"{A._native_size(abs(Decimal(size)))}n"
    )

    submit.assert_called_once_with(
        CREDENTIALS, "synthetic-native-kind"
    )

    assert result.position_action.verified is True

    assert result.data["matched_object_ids"] == [
        "new-target"
    ]

    assert result.data["verify_attempts"] == 1

    for call in snapshots.call_args_list:
        assert call.args == (
            CREDENTIALS, [MARKET]
        )
        assert call.kwargs == {"strict": True}


@pytest.mark.parametrize(
    "side,size,closing_side",
    [
        ("long", "2", 1),
        ("short", "-3", 0),
    ],
)
@pytest.mark.parametrize(
    "operation,field",
    [
        ("set_tp", "takeProfitPrice"),
        ("set_sl", "stopLossPrice"),
    ],
)
def test_actual_protection_rejects_wrong_direction_confirmation(
    monkeypatch,
    side,
    size,
    closing_side,
    operation,
    field,
):
    install_market_contract(monkeypatch)

    install_positions(
        monkeypatch, [position(MARKET, size)]
    )

    price = "55000" if (
        (side == "long" and operation == "set_tp")
        or
        (side == "short" and operation == "set_sl")
    ) else "45000"

    existing = protection_ticket(
        "existing", MARKET,
        closing_side, field, price,
    )

    wrong_direction = protection_ticket(
        "wrong-direction", MARKET,
        1 - closing_side, field, price,
    )

    wrong_market = protection_ticket(
        "wrong-market", OTHER_MARKET,
        closing_side, field, price,
    )

    wrong_price = protection_ticket(
        "wrong-price", MARKET,
        closing_side, field,
        str(Decimal(price) + Decimal("100")),
    )

    inactive = protection_ticket(
        "inactive", MARKET,
        closing_side, field, price,
    )

    inactive["orderState"] = {"cancelled": {}}

    after = [
        existing,
        wrong_direction,
        wrong_market,
        wrong_price,
        inactive,
    ]

    snapshots = Mock(
        side_effect=[[existing]] + [after] * 4
    )

    monkeypatch.setattr(
        A, "_stop_orders_for_markets", snapshots
    )

    post = Mock(return_value={
        "txKind": "synthetic-native-kind",
    })

    monkeypatch.setattr(A, "_post_json", post)

    submit = Mock(return_value={
        "execution_status": "SUCCESS",
        "effects_digest": "synthetic-effects",
    })

    monkeypatch.setattr(
        A, "_submit_native_sl_tp", submit
    )

    result = A.execute(
        directional_request(
            operation, side, price=price
        )
    )

    assert not result.success
    assert result.position_action.verified is False
    assert result.position_action.status == "pending"

    assert result.data["matched_object_ids"] == []
    assert result.data["verify_attempts"] == 4

    assert snapshots.call_count == 5

    post.assert_called_once()
    submit.assert_called_once()


# PHASE_310I_3C_2B_1C
# Authoritative verification and failure isolation.


@pytest.mark.parametrize("side,size,remaining", [
    ("long", "2", "0.75"),
    ("short", "-3", "-1.25"),
])
def test_partial_close_not_reported_as_complete(
    monkeypatch, side, size, remaining
):
    install_market_contract(monkeypatch)

    initial = {
        "positions": [position(MARKET, size)]
    }

    partial = {
        "positions": [
            position(MARKET, remaining),
            position(OTHER_MARKET, "9"),
        ]
    }

    snapshots = Mock(
        side_effect=[initial] + [partial] * 4
    )

    monkeypatch.setattr(
        A, "_account_positions", snapshots
    )

    submit = Mock(
        return_value=accepted_submission()
    )

    monkeypatch.setattr(
        A, "_sign_and_submit", submit
    )

    result = A.execute(
        directional_request("close_position", side)
    )

    assert not result.success
    assert result.position_action.verified is False
    assert result.position_action.status == "pending"

    assert Decimal(
        result.data["remaining_size"]
    ) == abs(Decimal(remaining))

    assert result.data["verify_attempts"] == 4

    submit.assert_called_once()


@pytest.mark.parametrize("side,size", [
    ("long", "2"),
    ("short", "-3"),
])
def test_close_submission_timeout_never_retries(
    monkeypatch, side, size
):
    install_market_contract(monkeypatch)

    install_positions(
        monkeypatch, [position(MARKET, size)]
    )

    submit = Mock(
        side_effect=TimeoutError(
            "synthetic submission timeout"
        )
    )

    monkeypatch.setattr(
        A, "_sign_and_submit", submit
    )

    result = A.execute(
        directional_request("close_position", side)
    )

    assert not result.success
    submit.assert_called_once()


@pytest.mark.parametrize("side,size", [
    ("long", "2"),
    ("short", "-3"),
])
def test_close_verification_read_failure(
    monkeypatch, side, size
):
    install_market_contract(monkeypatch)

    snapshots = Mock(side_effect=[
        {"positions": [position(MARKET, size)]},
        RuntimeError("synthetic verification outage"),
    ])

    monkeypatch.setattr(
        A, "_account_positions", snapshots
    )

    submit = Mock(
        return_value=accepted_submission()
    )

    monkeypatch.setattr(
        A, "_sign_and_submit", submit
    )

    result = A.execute(
        directional_request("close_position", side)
    )

    assert not result.success
    submit.assert_called_once()
    assert snapshots.call_count == 2


@pytest.mark.parametrize("side,size,opposite", [
    ("long", "2", "-3"),
    ("short", "-3", "2"),
])
def test_opposite_position_not_reported_as_target_closed(
    monkeypatch, side, size, opposite
):
    install_market_contract(monkeypatch)

    initial = {
        "positions": [position(MARKET, size)]
    }

    after = {
        "positions": [position(MARKET, opposite)]
    }

    snapshots = Mock(
        side_effect=[initial] + [after] * 4
    )

    monkeypatch.setattr(
        A, "_account_positions", snapshots
    )

    submit = Mock(
        return_value=accepted_submission()
    )

    monkeypatch.setattr(
        A, "_sign_and_submit", submit
    )

    result = A.execute(
        directional_request("close_position", side)
    )

    # Conservative safety requirement:
    # unexpected opposite exposure must not be
    # reported as an ordinary verified close.
    assert not result.success
    submit.assert_called_once()


@pytest.mark.parametrize("side,size", [
    ("long", "2"),
    ("short", "-3"),
])
@pytest.mark.parametrize("malformed", [
    None,
    {},
    {"positions": None},
    {"positions": "invalid"},
])
def test_malformed_close_snapshot_never_verifies(
    monkeypatch, side, size, malformed
):
    install_market_contract(monkeypatch)

    snapshots = Mock(
        side_effect=[
            {"positions": [position(MARKET, size)]}
        ] + [malformed] * 4
    )

    monkeypatch.setattr(
        A, "_account_positions", snapshots
    )

    submit = Mock(
        return_value=accepted_submission()
    )

    monkeypatch.setattr(
        A, "_sign_and_submit", submit
    )

    result = A.execute(
        directional_request("close_position", side)
    )

    submit.assert_called_once()

    assert not result.success


@pytest.mark.parametrize("side,size,closing_side", [
    ("long", "2", 1),
    ("short", "-3", 0),
])
@pytest.mark.parametrize("operation,field", [
    ("set_tp", "takeProfitPrice"),
    ("set_sl", "stopLossPrice"),
])
def test_protection_delayed_authoritative_confirmation(
    monkeypatch, side, size, closing_side,
    operation, field
):
    install_market_contract(monkeypatch)

    install_positions(
        monkeypatch, [position(MARKET, size)]
    )

    price = "55000" if (
        (side == "long" and operation == "set_tp")
        or
        (side == "short" and operation == "set_sl")
    ) else "45000"

    ticket = protection_ticket(
        "new-target", MARKET, closing_side,
        field, price
    )

    snapshots = Mock(side_effect=[
        [],
        [],
        [],
        [ticket],
    ])

    monkeypatch.setattr(
        A, "_stop_orders_for_markets", snapshots
    )

    post = Mock(return_value={
        "txKind": "synthetic-native-kind"
    })

    monkeypatch.setattr(A, "_post_json", post)

    submit = Mock(return_value={
        "execution_status": "SUCCESS",
        "effects_digest": "synthetic-effects",
    })

    monkeypatch.setattr(
        A, "_submit_native_sl_tp", submit
    )

    result = A.execute(
        directional_request(
            operation, side, price=price
        )
    )

    assert result.success
    assert result.position_action.verified is True

    assert result.data["verify_attempts"] == 3

    assert result.data["matched_object_ids"] == [
        "new-target"
    ]

    assert snapshots.call_count == 4

    post.assert_called_once()
    submit.assert_called_once()


@pytest.mark.parametrize("side,size", [
    ("long", "2"),
    ("short", "-3"),
])
@pytest.mark.parametrize("operation", [
    "set_tp", "set_sl"
])
@pytest.mark.parametrize("failure_stage", [
    "before_submission",
    "submission_timeout",
    "after_submission",
])
def test_protection_failure_never_false_success(
    monkeypatch, side, size,
    operation, failure_stage
):
    install_market_contract(monkeypatch)

    install_positions(
        monkeypatch, [position(MARKET, size)]
    )

    price = "55000" if (
        (side == "long" and operation == "set_tp")
        or
        (side == "short" and operation == "set_sl")
    ) else "45000"

    snapshots = Mock(return_value=[])

    if failure_stage == "before_submission":
        snapshots.side_effect = RuntimeError(
            "synthetic pre-submission read failure"
        )

    elif failure_stage == "after_submission":
        snapshots.side_effect = [
            [],
            RuntimeError(
                "synthetic post-submission read failure"
            ),
        ]

    monkeypatch.setattr(
        A, "_stop_orders_for_markets", snapshots
    )

    post = Mock(return_value={
        "txKind": "synthetic-native-kind"
    })

    monkeypatch.setattr(A, "_post_json", post)

    submit = Mock(return_value={
        "execution_status": "SUCCESS",
        "effects_digest": "synthetic-effects",
    })

    if failure_stage == "submission_timeout":
        submit.side_effect = TimeoutError(
            "synthetic native submission timeout"
        )

    monkeypatch.setattr(
        A, "_submit_native_sl_tp", submit
    )

    result = A.execute(
        directional_request(
            operation, side, price=price
        )
    )

    assert not result.success

    if failure_stage == "before_submission":
        post.assert_not_called()
        submit.assert_not_called()
    else:
        post.assert_called_once()
        submit.assert_called_once()


# PHASE_310I_3C_2B_1D
# Protection removal and directional cancellation.


@pytest.mark.parametrize("side,size,closing_side", [
    ("long", "2", 1),
    ("short", "-3", 0),
])
@pytest.mark.parametrize("operation,field,other_field", [
    ("set_tp", "takeProfitPrice", "stopLossPrice"),
    ("set_sl", "stopLossPrice", "takeProfitPrice"),
])
def test_actual_directional_protection_removal(
    monkeypatch, side, size, closing_side,
    operation, field, other_field
):
    install_market_contract(monkeypatch)

    install_positions(
        monkeypatch, [position(MARKET, size)]
    )

    dual = protection_ticket(
        "dual-target", MARKET,
        closing_side, field, "55000",
    )
    dual["slTp"][other_field] = "45000"

    single = protection_ticket(
        "single-target", MARKET,
        closing_side, field, "56000",
    )

    opposite = protection_ticket(
        "opposite", MARKET,
        1 - closing_side, field, "57000",
    )

    unrelated = protection_ticket(
        "unrelated", OTHER_MARKET,
        closing_side, field, "58000",
    )

    other_only = protection_ticket(
        "other-only", MARKET,
        closing_side, other_field, "44000",
    )

    edited = {
        **dual,
        "slTp": {
            **dual["slTp"],
            field: None,
        },
    }

    before = [
        dual, single, opposite,
        unrelated, other_only,
    ]

    after = [
        edited, opposite,
        unrelated, other_only,
    ]

    snapshots = Mock(
        side_effect=[before, before, after]
    )

    monkeypatch.setattr(
        A, "_stop_orders_for_markets", snapshots
    )

    post = Mock(side_effect=[
        {"txKind": "synthetic-edit"},
        {"txKind": "synthetic-cancel"},
    ])

    monkeypatch.setattr(A, "_post_json", post)

    submit = Mock(return_value={
        "execution_status": "SUCCESS",
        "effects_digest": "synthetic-effects",
    })

    monkeypatch.setattr(
        A, "_submit_native_sl_tp", submit
    )

    result = A.execute(
        directional_request(
            operation, side, price="0"
        )
    )

    assert result.success, result
    assert result.position_action.verified is True
    assert result.position_action.status == "cancelled"

    assert post.call_count == 2

    edit_args = post.call_args_list[0].args
    cancel_args = post.call_args_list[1].args

    assert edit_args[0] == CREDENTIALS
    assert cancel_args[0] == CREDENTIALS

    assert edit_args[1].endswith(
        "/edit-stop-orders"
    )

    assert cancel_args[1].endswith(
        "/cancel-stop-orders"
    )

    edit_payload = edit_args[2]
    cancel_payload = cancel_args[2]

    assert edit_payload["stopOrders"] == [edited]

    assert cancel_payload["stopOrderIds"] == [
        "single-target"
    ]

    for payload in (edit_payload, cancel_payload):
        assert payload["accountId"] == "123"
        assert payload["accountCapId"] == "test-capability"
        assert payload["walletAddress"] == CREDENTIALS["address"]

    assert dual["slTp"][field] == "55000"
    assert edited["slTp"][other_field] == "45000"

    assert result.data["edit_object_ids"] == [
        "dual-target"
    ]

    assert result.data["cancel_object_ids"] == [
        "single-target"
    ]

    assert result.data["verify_attempts"] == 2
    assert snapshots.call_count == 3
    assert submit.call_count == 2


@pytest.mark.parametrize("side,size", [
    ("long", "2"),
    ("short", "-3"),
])
@pytest.mark.parametrize("operation", [
    "set_tp", "set_sl"
])
def test_numeric_zero_routes_to_protection_removal(
    monkeypatch, side, size, operation
):
    install_market_contract(monkeypatch)

    install_positions(
        monkeypatch, [position(MARKET, size)]
    )

    sentinel = object()
    remove = Mock(return_value=sentinel)

    monkeypatch.setattr(
        A, "_remove_native_protection", remove
    )

    request = directional_request(
        operation, side, price=0
    )

    result = A.execute(request)

    remove.assert_called_once_with(
        CREDENTIALS, request, operation
    )

    assert result is sentinel


@pytest.mark.parametrize("side,size,closing_side", [
    ("long", "2", 1),
    ("short", "-3", 0),
])
@pytest.mark.parametrize("operation,field,other_field", [
    ("set_tp", "takeProfitPrice", "stopLossPrice"),
    ("set_sl", "stopLossPrice", "takeProfitPrice"),
])
@pytest.mark.xfail(strict=True, reason='Deferred: complementary protection verification')
def test_removal_cannot_verify_if_other_protection_lost(
    monkeypatch, side, size, closing_side,
    operation, field, other_field
):
    install_market_contract(monkeypatch)

    install_positions(
        monkeypatch, [position(MARKET, size)]
    )

    dual = protection_ticket(
        "dual-target", MARKET,
        closing_side, field, "55000",
    )

    dual["slTp"][other_field] = "45000"

    # Simulate unintended disappearance of BOTH
    # protection types after editing one.
    snapshots = Mock(
        side_effect=[[dual]] + [[]] * 4
    )

    monkeypatch.setattr(
        A, "_stop_orders_for_markets", snapshots
    )

    post = Mock(return_value={
        "txKind": "synthetic-edit",
    })

    monkeypatch.setattr(A, "_post_json", post)

    submit = Mock(return_value={
        "execution_status": "SUCCESS",
        "effects_digest": "synthetic-effects",
    })

    monkeypatch.setattr(
        A, "_submit_native_sl_tp", submit
    )

    result = A.execute(
        directional_request(
            operation, side, price="0"
        )
    )

    post.assert_called_once()
    submit.assert_called_once()

    assert not result.success


def qualification_order(order_id, side):
    return {
        "id": str(order_id),
        "side": side,
        "symbol": "BTC",
        "type": "limit",
        "status": "open",
        "price": 50000,
        "amount": 1,
        "remaining": 1,
    }


@pytest.mark.parametrize("side,opposite", [
    ("buy", "sell"),
    ("sell", "buy"),
])
def test_actual_directional_group_cancel(
    monkeypatch, side, opposite
):
    install_market_contract(monkeypatch)

    target1 = qualification_order("101", side)
    target2 = qualification_order("102", side)
    untouched = qualification_order("201", opposite)

    monkeypatch.setattr(
        A, "_open_orders_for",
        lambda credentials, market: [
            target1, target2, untouched,
        ],
    )

    snapshots = Mock(side_effect=[
        [target2, untouched],
        [untouched],
    ])

    monkeypatch.setattr(
        A, "_pending_orders_for_market", snapshots
    )

    submit = Mock(
        return_value=accepted_submission()
    )

    monkeypatch.setattr(
        A, "_sign_and_submit", submit
    )

    result = A.execute(
        directional_request(
            "cancel_order_group", side
        )
    )

    submit.assert_called_once()

    credentials, route, payload = (
        submit.call_args.args
    )

    assert credentials == CREDENTIALS
    assert route == "cancelOrders"

    assert payload["chId"] == MARKET
    assert payload["accountId"] == "test-capability"
    assert payload["orderIds"] == ["101", "102"]

    assert "201" not in payload["orderIds"]

    assert result.success, result
    assert result.cancel_group.verified is True
    assert result.cancel_group.cancelled_order_count == 2
    assert result.cancel_group.remaining_target_count == 0

    assert snapshots.call_count == 2

    for call in snapshots.call_args_list:
        assert call.args == (CREDENTIALS, MARKET)
        assert call.kwargs == {"strict": True}


@pytest.mark.parametrize("side,opposite", [
    ("buy", "sell"),
    ("sell", "buy"),
])
def test_opposite_explicit_cancel_id_not_already_absent(
    monkeypatch, side, opposite
):
    install_market_contract(monkeypatch)

    monkeypatch.setattr(
        A, "_open_orders_for",
        lambda credentials, market: [
            qualification_order("101", side),
            qualification_order("201", opposite),
        ],
    )

    # Isolate ID extraction while exercising actual
    # scope filtering and cancellation logic.
    monkeypatch.setattr(
        A, "_order_ids_from_request",
        lambda request: ["201"],
    )

    submit = Mock(
        return_value=accepted_submission()
    )

    monkeypatch.setattr(
        A, "_sign_and_submit", submit
    )

    result = A.execute(
        directional_request(
            "cancel_order_group", side
        )
    )

    submit.assert_not_called()

    assert not result.success


@pytest.mark.parametrize("malformed", [
    None,
    {},
    {"orders": None},
    {"orders": "invalid"},
])
def test_strict_pending_orders_rejects_malformed_payload(
    monkeypatch, malformed
):
    credentials = {
        **CREDENTIALS,
        "account_id": "123",
    }

    post = Mock(return_value=malformed)

    monkeypatch.setattr(A, "_post_json", post)

    with pytest.raises((RuntimeError, ValueError)):
        A._pending_orders_for_market(
            credentials, MARKET, strict=True
        )


def test_strict_pending_orders_accepts_valid_empty_list(
    monkeypatch
):
    credentials = {
        **CREDENTIALS,
        "account_id": "123",
    }

    monkeypatch.setattr(
        A, "_post_json",
        Mock(return_value=[]),
    )

    assert A._pending_orders_for_market(
        credentials, MARKET, strict=True
    ) == []


def test_positions_reject_wrong_account_fallback(
    monkeypatch
):
    credentials = {
        **CREDENTIALS,
        "account_id": "123",
    }

    post = Mock(return_value={
        "accounts": [{
            "accountId": "999n",
            "positions": [
                position(MARKET, "9")
            ],
        }],
    })

    monkeypatch.setattr(A, "_post_json", post)

    with pytest.raises((RuntimeError, ValueError)):
        A._account_positions(credentials)


@pytest.mark.parametrize("side,size1,size2", [
    ("long", "2", "4"),
    ("short", "-3", "-5"),
])
@pytest.mark.xfail(strict=True, reason='Deferred: duplicate same-direction position selection')
def test_ambiguous_same_direction_positions_rejected(
    monkeypatch, side, size1, size2
):
    install_positions(monkeypatch, [
        position(MARKET, size1),
        position(MARKET, size2),
    ])

    with pytest.raises((RuntimeError, ValueError)):
        A._find_position(
            CREDENTIALS, MARKET, side
        )
