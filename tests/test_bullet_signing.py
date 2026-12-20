import base64
import copy
import json
import struct

from decimal import Decimal

import base58
import pytest

from plugins.trade.agents import x_bullet_agent as b
from plugins.trade.ladder_math import (
    prepare_futures_ladder_plan,
)


def test_decimal_wire_exact():
    assert b._decimal_wire("12.345") == struct.pack(
        "<IIII", 3 << 16, 0, 12345, 0
    )

    assert b._decimal_wire("0.0001") == struct.pack(
        "<IIII", 4 << 16, 0, 1, 0
    )


@pytest.mark.parametrize(
    "value",
    ["0", "-1", "NaN", "Infinity", "1e-29"],
)
def test_invalid_decimal(value):
    with pytest.raises(ValueError):
        b._decimal_wire(value)


def test_secret_formats():
    seed = bytes(range(32))

    signer, public_key = b._decode_private_key(
        seed.hex()
    )

    for value in (
        base58.b58encode(seed).decode(),
        json.dumps(list(seed)),
        json.dumps(list(seed + public_key)),
    ):
        other, derived = b._decode_private_key(value)

        assert derived == public_key

        assert other.sign(b"test") == signer.sign(b"test")


def test_installation_local_credentials(
    tmp_path, monkeypatch
):
    for key in list(b.os.environ):
        if key.startswith("BULLET_"):
            monkeypatch.delenv(key)

    address = base58.b58encode(
        bytes(range(32))
    ).decode()

    path = tmp_path / ".env"

    path.write_text(
        f"BULLET_ZZZ_ADDRESS={address}\n"
        f"BULLET_ZZZ_PRIVATEKEY={'01' * 32}\n"
        f"BULLET_ALPHA_ADDRESS={address}\n"
        f"BULLET_ALPHA_PRIVATEKEY={'02' * 32}\n"
        f"BULLET_INCOMPLETE_ADDRESS={address}\n"
    )

    monkeypatch.setattr(b, "env_file", lambda: path)

    assert b.list_accounts() == ["alpha", "zzz"]

    assert b._require_credentials("ALPHA")[
        "account"
    ] == "alpha"


def test_native_batch_envelope():
    signer, pubkey = b._decode_private_key(
        bytes(range(32)).hex()
    )

    address = bytes(range(32, 64))
    chain_hash = bytes(range(64, 96))

    credentials = {
        "signer": signer,
        "public_key": pubkey,
        "address_raw": address,
    }

    child = {
        "price": "45000",
        "size": "0.001",
        "client_order_id": 123,
    }

    call = b._place_call(
        1, [child, child], "buy"
    )

    expected_order = (
        struct.pack("<IIII", 0, 0, 45000, 0)
        + struct.pack("<IIII", 3 << 16, 0, 1, 0)
        + b"\x00\x00\x00\x01"
        + struct.pack("<Q", 123)
        + b"\x00"
    )

    assert call == (
        b"\x07\x00\x14"
        + struct.pack("<HI", 1, 2)
        + expected_order * 2
        + b"\x00\x00"
    )

    raw = base64.b64decode(
        b._signed_transaction(
            credentials, call, chain_hash,
            window=123456,
        )
    )

    expected_unsigned = (
        call
        + b"\x02"
        + struct.pack("<Q", 123456)
        + struct.pack("<Q", 0)
        + (10_000_000).to_bytes(16, "little")
        + b"\x00"
        + chain_hash[:8]
        + b"\x00"
    )

    assert raw[0] == 0
    assert raw[65:97] == pubkey
    assert raw[97:] == expected_unsigned

    signer.public_key().verify(
        raw[1:65],
        b"\x00" + expected_unsigned + chain_hash,
    )


def test_native_batch_cancel():
    assert b._cancel_call(
        1, [{"order_id": 123}]
    ) == (
        b"\x07\x00\x16"
        + struct.pack("<HI", 1, 1)
        + b"\x01"
        + struct.pack("<Q", 123)
        + b"\x00\x00"
    )


def test_confirmed_central_children(monkeypatch):
    snapshot = {
        "symbol": "BTC-USD",
        "market_id": 1,
        "account": "alpha",
        "price_increment": "1",
        "size_increment": "0.0001",
        "minimum_size": "0.0001",
        "maximum_size": "0",
        "minimum_notional": "0",
        "maximum_orders": 100,
        "allow_duplicate_prices": True,
        "price_rounding": "nearest",
        "single_order": "midpoint",
    }

    request = {
        "exchange": "bullet",
        "account": "alpha",
        "symbol": "BTC-USD",
        "operation": "ladder",
        "side": "buy",
        "distribution": "uniform",
        "order_count": 2,
        "total_volume": "0.01",
        "start_price": "45000",
        "end_price": "44000",
    }

    plan = prepare_futures_ladder_plan(
        request, snapshot
    )

    request["confirmed_plan"] = plan

    def unexpected_http(*args, **kwargs):
        pytest.fail(
            "Confirmed ladder must not fetch metadata"
        )

    monkeypatch.setattr(
        b, "_get_json", unexpected_http
    )

    native, market, side, children = (
        b._confirmed_orders(request)
    )

    assert (native, market, side) == (
        "BTC-USD", 1, "buy"
    )

    assert [
        (Decimal(c["price"]), Decimal(c["size"]))
        for c in children
    ] == [
        (Decimal(c["price"]), Decimal(c["size"]))
        for c in plan["children"]
    ]

    assert children == b._confirmed_orders(request)[3]

    tampered = copy.deepcopy(request)

    tampered["confirmed_plan"]["children"][0]["price"] = (
        "44001"
    )

    with pytest.raises(ValueError):
        b._confirmed_orders(tampered)


from unittest.mock import Mock


def test_http_receipt():
    session = Mock()

    session.post.return_value.status_code = 200
    session.post.return_value.json.return_value = {
        "id": "test-transaction",
        "status": "processed",
        "receipt": {"result": "successful"},
    }

    result = b._submit_http(session, "offline-test")

    assert result["state"] == "processed"
    assert session.post.call_count == 1


def test_http_explicit_rejection():
    session = Mock()

    session.post.return_value.status_code = 400
    session.post.return_value.json.return_value = {
        "status": 400,
        "message": "validation rejected",
    }

    result = b._submit_http(session, "offline-test")

    assert result["state"] == "rejected"
    assert session.post.call_count == 1


def test_http_unknown_never_resends():
    session = Mock()

    session.post.side_effect = b.requests.Timeout()

    result = b._submit_http(session, "offline-test")

    assert result["state"] == "unknown"
    assert session.post.call_count == 1


def test_ws_native_ack():
    socket = Mock()

    socket.recv.return_value = json.dumps({
        "id": 1,
        "results": {
            "status": "processed",
            "tx_id": "test-transaction",
            "order_ids": [10, 11],
            "client_order_ids": [100, 101],
        },
    })

    receipt = b._submit_ws(
        socket, "offline-test", "ORDER.PLACE", 1
    )

    assert receipt["state"] == "processed"

    assert b._receipt_order_map(receipt) == {
        100: 10,
        101: 11,
    }

    assert socket.send.call_count == 1


def test_ws_unknown_never_resends():
    socket = Mock()

    socket.recv.side_effect = TimeoutError()

    assert b._submit_ws(
        socket, "offline-test", "ORDER.PLACE", 1
    )["state"] == "unknown"

    assert socket.send.call_count == 1




def test_ws_batch_success(monkeypatch):
    children = [
        {
            "price": str(45000 - i),
            "size": "0.001",
            "client_order_id": i + 100,
        }
        for i in range(2)
    ]

    connection = Mock()

    connection.__enter__ = Mock(
        return_value=connection
    )

    connection.__exit__ = Mock(return_value=False)

    connection.submit.return_value = {
        "state": "processed",
        "tx_id": "test",
        "order_ids": [10, 11],
        "client_order_ids": [100, 101],
    }

    monkeypatch.setattr(
        b, "_NativeTransport",
        lambda *args: connection,
    )

    def unexpected_read(*args, **kwargs):
        pytest.fail("Native acknowledgement is sufficient")

    monkeypatch.setattr(
        b, "_open_orders", unexpected_read
    )

    reports, count = b._run_native_batches(
        {},
        "BTC-USD",
        1,
        "buy",
        children,
        transport="websocket",
    )

    assert count == 1

    assert [r["status"] for r in reports] == [
        "accepted", "accepted"
    ]

    assert connection.submit.call_count == 1


def test_bullet_live_side_normalization():
    child = {
        "client_order_id": 8668667650876465953,
        "price": "51.376",
        "size": "0.01",
    }

    row = {
        "symbol": "SOL-USD",
        "marketId": 0,
        "orderId": 12009560739,
        "clientOrderId": "8668667650876465953",
        "side": "BID",
        "orderType": "LIMIT",
        "status": "NEW",
        "price": "51.376",
        "origQty": "0.01",
        "executedQty": "0",
        "isTrigger": False,
        "reduceOnly": False,
        "timeInForce": "GTC",
    }

    expected = {
        child["client_order_id"]: row["orderId"]
    }

    assert b._match_open_orders(
        [row], [child], "SOL-USD", "buy"
    ) == expected

    sell = dict(row, side="ASK")

    assert b._match_open_orders(
        [sell], [child], "SOL-USD", "sell"
    ) == expected

    assert not b._match_open_orders(
        [sell], [child], "SOL-USD", "buy"
    )

    for change in (
        {"price": "51.377"},
        {"origQty": "0.02"},
        {"symbol": "BTC-USD"},
        {"reduceOnly": True},
        {"isTrigger": True},
        {"clientOrderId": "999"},
        {"status": "CANCELED"},
    ):
        invalid = dict(row, **change)

        assert not b._match_open_orders(
            [invalid], [child], "SOL-USD", "buy"
        )


def test_bullet_submitted_successful_http_receipt():
    from unittest.mock import Mock

    session = Mock()
    response = session.post.return_value

    response.status_code = 200

    response.json.return_value = {
        "id": "0x" + "ab" * 32,
        "status": "submitted",
        "receipt": {
            "result": "successful",
            "data": {},
        },
        "tx_number": 123,
    }

    receipt = b._submit_http(session, "test-envelope")

    assert receipt["state"] == "acknowledged"
    assert receipt["tx_status"] == "submitted"
    assert receipt["execution_result"] == "successful"

    session.post.assert_called_once()

    response.json.return_value = {
        "id": "0x" + "ab" * 32,
        "status": "submitted",
    }

    assert b._submit_http(
        session, "test-envelope"
    )["state"] == "unknown"


def test_bullet_acknowledgement_reconciles_real_orders():
    from types import SimpleNamespace
    from unittest.mock import patch

    child = {
        "client_order_id": 123,
        "price": "51.376",
        "size": "0.01",
    }

    row = {
        "symbol": "SOL-USD",
        "orderId": 12009560739,
        "clientOrderId": "123",
        "side": "BID",
        "orderType": "LIMIT",
        "status": "NEW",
        "price": "51.376",
        "origQty": "0.01",
        "isTrigger": False,
        "reduceOnly": False,
    }

    receipt = {
        "state": "acknowledged",
        "tx_id": "test-transaction",
    }

    transport = SimpleNamespace(http=object())

    with patch.object(
        b, "_open_orders", return_value=[row]
    ) as query:

        reports = b._reconcile_batch(
            transport,
            {},
            [child],
            "SOL-USD",
            "buy",
            receipt,
        )

        query.assert_called_once()

    assert reports[0]["status"] == "accepted"
    assert reports[0]["order_id"] == 12009560739


def test_bullet_canonical_short_position():
    rows = [{
        "symbol": "HYPE-USD",
        "positionAmt": "-2.00",
        "entryPrice": "66",
        "markPrice": "67",
        "unrealizedProfit": "-2.0",
    }]

    positions = b._canonical_positions(rows, [])

    assert len(positions) == 1

    position = positions[0]

    assert position.symbol == "HYPE"
    assert position.exchange_instrument == "HYPE-USD"
    assert position.side == "short"
    assert position.size == "2.00"
    assert position.pnl_usd == "-2.0"
    assert position.mark == "67"


def test_bullet_canonical_remaining_order_volume():
    from decimal import Decimal

    row = {
        "symbol": "SOL-USD",
        "side": "BID",
        "orderType": "LIMIT",
        "reduceOnly": False,
        "isTrigger": False,
    }

    rows = [
        dict(
            row,
            orderId=1,
            origQty="0.02",
            executedQty="0.01",
            price="50",
        ),
        dict(
            row,
            orderId=2,
            origQty="0.02",
            executedQty="0",
            price="53",
        ),
    ]

    groups = b._canonical_order_groups(rows)

    assert len(groups) == 1

    group = groups[0]

    assert group.side == "buy"
    assert group.order_count == 2
    assert Decimal(group.total_size) == Decimal("0.03")
    assert Decimal(group.vwap) == Decimal("52")
    assert group.classification == "entry_limit"
    assert group.order_ids == ["1", "2"]


def test_bullet_protection_groups_separate():

    base = {
        "symbol": "SOL-USD",
        "side": "ASK",
        "reduceOnly": True,
        "isTrigger": True,
        "origQty": "1",
        "executedQty": "0",
    }

    rows = [
        dict(
            base, orderId=1,
            orderType="TAKE_PROFIT",
            price="69",
            stopPrice="70",
        ),
        dict(
            base, orderId=1,
            orderType="STOP",
            price="49",
            stopPrice="50",
        ),
    ]

    groups = b._canonical_order_groups(rows)

    assert len(groups) == 2

    assert {
        group.classification for group in groups
    } == {"take_profit", "stop_loss"}


def test_bullet_regular_cancel_excludes_trigger_namespace():

    base = {
        "symbol": "SOL-USD",
        "side": "BID",
        "orderId": 123,
        "reduceOnly": False,
        "orderType": "LIMIT",
        "isTrigger": False,
    }

    trigger = dict(
        base,
        isTrigger=True,
        reduceOnly=True,
        orderType="STOP",
    )

    matches = b._regular_cancel_matches(
        [base, trigger],
        "SOL-USD",
        "buy",
        "limit",
        {"123"},
    )

    assert matches == [base]


def test_bullet_history_matches_exact_transaction():

    child = {
        "price": "60",
        "size": "0.01",
        "client_order_id": 321,
    }

    row = {
        "symbol": "SOL-USD",
        "side": "BID",
        "kind": "MARKET",
        "txHashes": ["correct-tx"],
        "origQty": "0.01",
        "executedQty": "0.01",
        "price": "60",
        "id": 123,
        "status": "FILLED",
    }

    assert b._history_match(
        [row], "correct-tx",
        "SOL-USD", "buy", child, "ioc"
    ) == row

    assert b._history_match(
        [row], "wrong-tx",
        "SOL-USD", "buy", child, "ioc"
    ) is None


def test_bullet_ioc_price_protection():

    from decimal import Decimal
    from unittest.mock import patch

    snapshot = {
        "symbol": "SOL-USD",
        "price_increment": "0.001",
    }

    book = {
        "asks": [["60", "1"]],
        "bids": [["59.99", "1"]],
    }

    with patch.object(
        b, "_get_json", return_value=book
    ):

        buy = b._make_ioc_price(
            None, snapshot, "buy"
        )

        sell = b._make_ioc_price(
            None, snapshot, "sell"
        )

    assert buy == Decimal("60.600")
    assert sell >= Decimal("59.99") * Decimal("0.99")
    assert sell <= Decimal("59.99")


def test_bullet_position_tpsl_wire():

    import struct

    leg = (
        b"\x01"
        + b._decimal_wire("69.3")
        + b._decimal_wire("70")
        + b"\x00\x03"
    )

    assert b._position_tpsl_call(
        7, "set_tp", "70", "69.3"
    ) == (
        b"\x07\x00\x19"
        + struct.pack("<H", 7)
        + leg
        + b"\x00\x00\x00"
    )

    assert b._position_tpsl_call(
        7, "set_sl", "70", "69.3"
    ) == (
        b"\x07\x00\x19"
        + struct.pack("<H", 7)
        + b"\x00"
        + leg
        + b"\x00\x00"
    )


def test_bullet_trigger_cancellation_wire():

    import struct

    assert b._cancel_trigger_call(
        4, [123, 456]
    ) == (
        b"\x07\x00\x1a"
        + struct.pack("<HIQQ", 4, 2, 123, 456)
        + b"\x00"
    )


def test_bullet_protection_direction():

    from decimal import Decimal
    import pytest

    for operation, side, trigger in (
        ("set_tp", "long", "70"),
        ("set_sl", "long", "50"),
        ("set_tp", "short", "50"),
        ("set_sl", "short", "70"),
    ):

        b._validate_protection_direction(
            operation,
            side,
            Decimal(trigger),
            Decimal("60"),
        )

    with pytest.raises(ValueError):

        b._validate_protection_direction(
            "set_tp", "long",
            Decimal("50"), Decimal("60"),
        )


def test_bullet_linked_protection_is_not_cancelled():

    import pytest

    with pytest.raises(
        ValueError, match="LINKED_TPSL"
    ):

        b._assert_unlinked_triggers(
            {123: {"linkedTriggerOrderId": 456}},
            {123},
        )

    b._assert_unlinked_triggers(
        {123: {"linkedTriggerOrderId": None}},
        {123},
    )


def test_bullet_exact_user_trade_fills():

    credentials = {"address": "test-account"}

    child = {
        "price": "61.021",
        "size": "0.01",
        "client_order_id": 4345171281542578849,
    }

    row = {
        "address": "test-account",
        "symbol": "SOL-USD",
        "id": 34825964,
        "orderId": 12010961887,
        "clientOrderId": 4345171281542578849,
        "side": "BUY",
        "price": "60.417",
        "qty": "0.01",
        "isDegen": False,
        "txHash": "test-tx",
    }

    result = b._match_user_trade_fills(
        [row, row],
        credentials,
        "SOL-USD",
        "buy",
        child,
        "test-tx",
    )

    assert result["executed"] == "0.01"
    assert result["average_price"] == "60.417"
    assert result["order_id"] == 12010961887

    for changes in (
        {"address": "another-account"},
        {"side": "SELL"},
        {"clientOrderId": 999},
        {"txHash": "another-transaction"},
        {"isDegen": True},
    ):

        assert b._match_user_trade_fills(
            [dict(row, **changes)],
            credentials,
            "SOL-USD",
            "buy",
            child,
            "test-tx",
        ) is None


def test_bullet_multiple_fills_weighted_execution_price():

    from decimal import Decimal

    credentials = {"address": "test-account"}

    child = {
        "size": "0.01",
        "client_order_id": 321,
    }

    base = {
        "address": "test-account",
        "symbol": "SOL-USD",
        "orderId": 123,
        "clientOrderId": 321,
        "side": "BUY",
        "isDegen": False,
        "txHash": "test-tx",
    }

    rows = [
        dict(base, id=1, qty="0.004", price="60.4"),
        dict(base, id=2, qty="0.006", price="60.5"),
    ]

    result = b._match_user_trade_fills(
        rows, credentials, "SOL-USD",
        "buy", child, "test-tx",
    )

    assert Decimal(result["executed"]) == Decimal("0.01")

    assert Decimal(result["average_price"]) == Decimal("60.46")


def test_bullet_stale_ioc_history_does_not_reject_fill():

    from unittest.mock import patch, MagicMock

    child = {
        "price": "61.021",
        "size": "0.01",
        "client_order_id": 321,
    }

    snapshot = {
        "symbol": "SOL-USD",
        "market_id": 0,
    }

    stale = {
        "symbol": "SOL-USD",
        "side": "BUY",
        "kind": "MARKET",
        "id": 123,
        "txHashes": ["test-tx"],
        "origQty": "0.01",
        "executedQty": "0",
        "avgPrice": "0",
        "status": "CANCELED",
    }

    fill = {
        "order_id": 123,
        "tx_id": "test-tx",
        "executed": "0.01",
        "average_price": "60.417",
    }

    connection = MagicMock()

    connection.submit.return_value = {
        "state": "acknowledged",
        "tx_id": "test-tx",
    }

    with patch.object(
        b, "_NativeTransport"
    ) as transport, patch.object(
        b, "_user_trade_fills",
        side_effect=[None, fill],
    ), patch.object(
        b, "_order_history", return_value=[stale]
    ), patch.object(
        b.time, "sleep"
    ):

        transport.return_value.__enter__.return_value = connection

        result = b._submit_single_order(
            {"address": "test-account"},
            snapshot,
            "buy",
            child,
            "ioc",
        )

    assert result["state"] == "accepted"
    assert result["executed"] == "0.01"

    connection.submit.assert_called_once()



# =====================================================
# Full submission precedes final reconciliation.
# =====================================================

import pytest as _completion_pytest
from unittest.mock import patch as _completion_patch


@_completion_pytest.mark.parametrize(
    "first_outcome",
    ["filled", "unknown", "rejected"],
)
def test_bullet_all_batches_before_reconciliation(first_outcome):
    from plugins.trade.agents import x_bullet_agent as agent

    credentials = {
        "account": "test",
        "address": "test-main-address",
    }

    events = []
    sent = []

    children = [
        {
            "price": "45",
            "size": "0.01",
            "client_order_id": cid,
        }
        for cid in (101, 102)
    ]

    class FakeTransport:

        def __init__(self, credentials, transport):
            self.http = object()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def submit(self, call, method):
            assert method == "ORDER.PLACE"

            events.append("submit")
            sent.extend(call)

            if call == (101,) and first_outcome == "rejected":
                return {
                    "state": "rejected",
                    "reason": "BULLET_HTTP_400",
                }

            return {
                "state": "acknowledged",
                "tx_id": "tx-" + str(call[0]),
            }

    def build_call(market_id, children, side):
        return tuple(
            child["client_order_id"]
            for child in children
        )

    def open_orders(*args):
        events.append("open_orders")

        # First child is absent from the open-orders book.
        # The second child remains resting.
        return [{
            "symbol": "SOL-USD",
            "side": "BID",
            "orderType": "LIMIT",
            "isTrigger": False,
            "reduceOnly": False,
            "status": "NEW",
            "clientOrderId": "102",
            "orderId": 1002,
            "price": "45",
            "origQty": "0.01",
        }]

    def read(session, path, params=None):
        events.append("history")

        if (
            path.endswith("userTrades")
            and first_outcome == "filled"
        ):
            return {
                "data": [{
                    "address": credentials["address"],
                    "symbol": "SOL-USD",
                    "isDegen": False,
                    "side": "BUY",
                    "clientOrderId": 101,
                    "orderId": 1001,
                    "id": 501,
                    "txHash": "tx-101",
                    "qty": "0.01",
                    "price": "44.9",
                }]
            }

        return {"data": []}

    with (
        _completion_patch.object(
            agent, "_NativeTransport", FakeTransport
        ),
        _completion_patch.object(
            agent, "_place_call", side_effect=build_call
        ),
        _completion_patch.object(
            agent, "_open_orders", side_effect=open_orders
        ),
        _completion_patch.object(
            agent, "_get_json", side_effect=read
        ),
        _completion_patch.object(
            agent.time, "sleep"
        ),
    ):
        reports, count = agent._run_native_batches(
            credentials,
            "SOL-USD",
            0,
            "buy",
            children,
            batch_size=1,
        )

    # Both native submissions must occur before
    # the first reconciliation read.
    assert events[:2] == ["submit", "submit"]

    assert sent == [101, 102]
    assert count == 2

    assert len(reports) == 2
    assert reports[1]["status"] == "accepted"

    if first_outcome == "filled":
        assert reports[0]["status"] == "accepted"
        assert reports[0]["fill_status"] == "filled"
        assert reports[0]["order_id"] == 1001
    else:
        assert reports[0]["status"] == first_outcome

    assert not any(
        row["status"] == "unsubmitted"
        for row in reports
    )


def test_bullet_explicit_rate_limit_preserved():
    from plugins.trade.agents import x_bullet_agent as agent

    credentials = {"account": "test"}

    sent = []

    class FakeTransport:

        def __init__(self, credentials, transport):
            self.http = object()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def submit(self, call, method):
            sent.append(call)

            return {
                "state": "unknown",
                "reason": "BULLET_HTTP_429",
            }

    children = [
        {
            "price": "45",
            "size": "0.01",
            "client_order_id": cid,
        }
        for cid in (101, 102)
    ]

    with (
        _completion_patch.object(
            agent, "_NativeTransport", FakeTransport
        ),
        _completion_patch.object(
            agent, "_open_orders"
        ) as query,
        _completion_patch.object(
            agent.time, "sleep"
        ),
    ):
        reports, count = agent._run_native_batches(
            credentials,
            "SOL-USD",
            0,
            "buy",
            children,
            batch_size=1,
        )

    assert count == 1
    assert len(sent) == 1
    assert reports[0]["status"] == "unknown"
    assert reports[1]["status"] == "unsubmitted"

    query.assert_not_called()
