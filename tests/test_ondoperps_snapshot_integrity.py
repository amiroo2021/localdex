from decimal import Decimal
from urllib.parse import urlsplit, parse_qs

import pytest

from plugins.trade.agents import x_ondoperps_agent as agent


CREDENTIALS = {}


def order(oid="1", **kwargs):
    row = {
        "orderId": str(oid),
        "market": "VVV-USD.P",
        "side": "sell",
        "status": "open",
        "type": "limit",
        "size": "10",
        "filledSize": "0",
        "price": "30",
        "closePosition": False,
        "reduceOnly": False,
    }
    row.update(kwargs)
    return row


def protection(oid, kind, trigger):
    return order(
        oid,
        side="buy",
        status="untriggered",
        type=(
            "stopMarket"
            if kind == "stopLoss"
            else "takeProfitMarket"
        ),
        size=None,
        filledSize="0",
        price="0",
        triggerPrice=str(trigger),
        closePosition=True,
        reduceOnly=None,
        stopOrderType=kind,
    )


def page(rows, cursor=""):
    return {
        "success": True,
        "result": rows,
        "pageInfo": {
            "nextCursor": cursor,
            "prevCursor": "",
        },
    }


@pytest.fixture(autouse=True)
def prohibit_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Live network access prohibited")

    monkeypatch.setattr(agent, "_signed_request", blocked)
    monkeypatch.setattr(agent.time, "sleep", lambda _: None)


def install_pages(monkeypatch, pages, counts=None):
    calls = []
    count_iter = iter(counts or [])

    def fake_get(credentials, path, **kwargs):
        assert kwargs.get("preserve_envelope") is True

        url = urlsplit(path)

        if url.path == "/v1/counts/orders":
            value = next(count_iter)
            return {
                "success": True,
                "result": {"perps": {"open": value}},
            }

        assert url.path == "/v1/perps/orders"

        query = parse_qs(url.query)
        status = query["status"][0]
        cursor = query.get("cursor", [None])[0]

        assert query["limit"] == ["1000"]

        calls.append((status, cursor))

        return pages.get((status, cursor), page([]))

    monkeypatch.setattr(agent, "_signed_get", fake_get)

    return calls


def test_pagination_all_active_statuses(monkeypatch):
    first = [order(i) for i in range(1000)]
    second = [order(i) for i in range(1000, 1250)]

    pending = order("pending-1", status="pending")

    sl = protection("sl", "stopLoss", 50)
    tp = protection("tp", "takeProfit", 20)

    cursor = "next+/=cursor"

    calls = install_pages(
        monkeypatch,
        {
            ("open", None): page(first, cursor),
            ("open", cursor): page(second),
            ("pending", None): page([pending]),
            ("untriggered", None): page([sl, tp]),
        },
        counts=[1253, 1253],
    )

    rows = agent._fetch_open_orders_snapshot(CREDENTIALS)

    assert len(rows) == 1253
    assert len({r["orderId"] for r in rows}) == 1253

    assert calls == [
        ("open", None),
        ("open", cursor),
        ("pending", None),
        ("untriggered", None),
    ]


def test_confirmed_empty_snapshot(monkeypatch):
    install_pages(monkeypatch, {}, counts=[0, 0])

    assert agent._fetch_open_orders_snapshot(
        CREDENTIALS
    ) == []


def test_duplicate_order_across_pages(monkeypatch):
    install_pages(monkeypatch, {
        ("open", None): page([order()], "next"),
        ("open", "next"): page([order()]),
    })

    with pytest.raises(agent.OndoSubmitFailure):
        agent._fetch_open_order_pages(CREDENTIALS)


def test_duplicate_order_across_statuses(monkeypatch):
    install_pages(monkeypatch, {
        ("open", None): page([order()]),
        ("pending", None): page([
            order(status="pending")
        ]),
    })

    with pytest.raises(agent.OndoSubmitFailure):
        agent._fetch_open_order_pages(CREDENTIALS)


def test_repeated_cursor(monkeypatch):
    install_pages(monkeypatch, {
        ("open", None): page([order("1")], "next"),
        ("open", "next"): page([order("2")], "next"),
    })

    with pytest.raises(agent.OndoSubmitFailure):
        agent._fetch_open_order_pages(CREDENTIALS)


def test_empty_nonterminal_page(monkeypatch):
    install_pages(monkeypatch, {
        ("open", None): page([], "next"),
    })

    with pytest.raises(agent.OndoSubmitFailure):
        agent._fetch_open_order_pages(CREDENTIALS)


@pytest.mark.parametrize("payload", [
    None,
    [],
    {"success": False, "result": []},
    {"success": True, "result": []},
    {"success": True, "result": {}, "pageInfo": {}},
    page([None]),
    page([order(orderId="")]),
    page([order(market="")]),
    page([order(side="invalid")]),
    page([order(status="fullyfilled")]),
    page([order(size=None)]),
    page([order(filledSize=None)]),
    page([order(filledSize="11")]),
    page([order(size="NaN")]),
    page([order(price="0")]),
    page([order(filledSize="10")]),
    page([order()], 123),
])
def test_malformed_snapshot_rejected(monkeypatch, payload):
    install_pages(monkeypatch, {
        ("open", None): payload,
    })

    with pytest.raises(agent.OndoSubmitFailure):
        agent._fetch_open_order_pages(CREDENTIALS)


def test_count_mismatch_rejected(monkeypatch):
    install_pages(
        monkeypatch,
        {("open", None): page([order()])},
        counts=[2, 2, 2, 2, 2, 2],
    )

    with pytest.raises(agent.OndoSubmitFailure):
        agent._fetch_open_orders_snapshot(CREDENTIALS)


def test_count_mismatch_recovery(monkeypatch):
    install_pages(
        monkeypatch,
        {("open", None): page([order()])},
        counts=[2, 2, 1, 1],
    )

    rows = agent._fetch_open_orders_snapshot(CREDENTIALS)

    assert len(rows) == 1


@pytest.mark.parametrize("value", [
    -1, None, True, "10",
])
def test_invalid_independent_count(monkeypatch, value):
    install_pages(monkeypatch, {}, counts=[value])

    with pytest.raises(agent.OndoSubmitFailure):
        agent._fetch_open_order_count(CREDENTIALS)


def test_remaining_quantity_and_vwap():
    rows = [
        order("1", size="10", filledSize="4", price="30"),
        order("2", size="10", filledSize="8", price="40"),
    ]

    groups = agent._normalize_open_orders(rows)

    assert len(groups) == 1
    assert groups[0].order_count == 2
    assert Decimal(str(groups[0].total_size)) == Decimal("8")
    assert Decimal(str(groups[0].vwap)) == Decimal("32.5")


def test_native_markets_not_merged():
    rows = [
        order("1", market="VVV-USD.P"),
        order("2", market="VVV-USDC.P"),
    ]

    groups = agent._normalize_open_orders(rows)

    assert len(groups) == 2


def test_live_protection_schema(monkeypatch):
    sl = protection("sl", "stopLoss", 50)
    tp = protection("tp", "takeProfit", 20)

    install_pages(
        monkeypatch,
        {
            ("open", None): page([order()]),
            ("untriggered", None): page([sl, tp]),
        },
        counts=[3, 3],
    )

    rows = agent._fetch_open_orders_snapshot(CREDENTIALS)

    assert len(rows) == 3

    groups = agent._normalize_open_orders(rows)

    assert sum(g.order_count for g in groups) == 1
    assert not agent._is_group_cancellable_order(sl)
    assert not agent._is_group_cancellable_order(tp)


@pytest.mark.parametrize("changes", [
    {"triggerPrice": None},
    {"triggerPrice": "0"},
    {"triggerPrice": "NaN"},
    {"filledSize": "1"},
    {"type": "limit"},
])
def test_invalid_unsized_protection(monkeypatch, changes):
    row = protection("sl", "stopLoss", 50)
    row.update(changes)

    install_pages(monkeypatch, {
        ("untriggered", None): page([row]),
    })

    with pytest.raises(agent.OndoSubmitFailure):
        agent._fetch_open_order_pages(CREDENTIALS)


def test_reduce_only_excluded():
    row = order(reduceOnly=True)

    assert not agent._is_group_cancellable_order(row)
    assert agent._normalize_open_orders([row]) == []


def test_position_protection_mapping(monkeypatch):
    def fake_get(*args, **kwargs):
        return {
            "success": True,
            "result": [{
                "market": "VVV-USD.P",
                "positionDirection": "short",
                "stopLoss": "50",
                "takeProfit": "20",
            }],
        }

    monkeypatch.setattr(agent, "_signed_get", fake_get)

    result = agent._safe_fetch_stop_protections(CREDENTIALS)

    assert result == {
        ("VVV-USD.P", "short"): {
            "tp": "20",
            "sl": "50",
        },
    }


def test_confirmed_empty_protections(monkeypatch):
    monkeypatch.setattr(
        agent,
        "_signed_get",
        lambda *a, **k: {"success": True, "result": []},
    )

    assert agent._safe_fetch_stop_protections(
        CREDENTIALS
    ) == {}


@pytest.mark.parametrize("payload", [
    None,
    [],
    {"success": False, "result": []},
    {"success": True, "result": {}},
    {"success": True, "result": [None]},
])
def test_malformed_protections_rejected(monkeypatch, payload):
    monkeypatch.setattr(
        agent,
        "_signed_get",
        lambda *a, **k: payload,
    )

    with pytest.raises(agent.OndoSubmitFailure):
        agent._safe_fetch_stop_protections(CREDENTIALS)


def test_response_envelope_preservation():
    raw = (
        '{"success":true,"result":[],'
        '"pageInfo":{"nextCursor":"next"}}'
    )

    assert agent._parse_response(raw, path="/test") == []

    preserved = agent._parse_response(
        raw,
        path="/test",
        preserve_envelope=True,
    )

    assert preserved["pageInfo"]["nextCursor"] == "next"


# ===== Exact-scope cancellation safety =====


def cancel_setup(monkeypatch, before, after, ack=None):
    calls = []

    monkeypatch.setattr(
        agent,
        "_lookup_credentials",
        lambda account: {"mock": True},
    )

    monkeypatch.setattr(
        agent,
        "_resolve_market_metadata",
        lambda *a, **k: (
            {"market": "VVV-USD.P"}, None
        ),
    )

    def snapshot(*args, **kwargs):
        if isinstance(before, Exception):
            raise before
        return before

    def verification(*args, **kwargs):
        if isinstance(after, Exception):
            raise after
        return after

    def delete(credentials, path):
        url = urlsplit(path)

        assert url.path == "/v1/perps/orders/batch"

        ids = parse_qs(url.query)["orderIDs"][0].split(",")

        assert 0 < len(ids) <= agent._CANCEL_BATCH_LIMIT
        assert len(ids) == len(set(ids))

        calls.append(ids)

        if ack is not None:
            return ack(ids)

        return {
            "successfulCancels": [
                {"orderId": oid} for oid in ids
            ],
            "failedCancels": [],
        }

    monkeypatch.setattr(
        agent, "_fetch_open_orders_snapshot", snapshot
    )
    monkeypatch.setattr(
        agent, "_fetch_orders_for_verification", verification
    )
    monkeypatch.setattr(agent, "_signed_delete", delete)

    return calls


def run_cancel():
    return agent._cancel_order_group(
        "mock-account",
        {"symbol": "VVV", "side": "sell"},
    )


def cancel_result(response):
    return response.cancel_group


def test_cancel_native_batches(monkeypatch):
    targets = [order(f"target-{i}") for i in range(125)]

    preserved = [
        order("opposite", side="buy"),
        order("other-market", market="BTC-USD.P"),
        order("other-native", market="VVV-USDC.P"),
        order("reduce-only", reduceOnly=True),
        protection("sl", "stopLoss", 50),
        protection("tp", "takeProfit", 20),
    ]

    calls = cancel_setup(
        monkeypatch,
        targets + preserved,
        preserved,
    )

    result = cancel_result(run_cancel())

    assert agent._CANCEL_BATCH_LIMIT == 20
    assert [len(c) for c in calls] == [20] * 6 + [5]

    submitted = [oid for batch in calls for oid in batch]

    assert submitted == [r["orderId"] for r in targets]

    assert result.targeted_order_count == 125
    assert result.cancelled_order_count == 125
    assert result.confirmed_absent_count == 125
    assert result.remaining_target_count == 0
    assert result.batch_count == 7
    assert result.verified is True
    assert result.partial is False


def test_cancel_no_matching_targets(monkeypatch):
    preserved = [
        order("opposite", side="buy"),
        order("reduce-only", reduceOnly=True),
        protection("sl", "stopLoss", 50),
    ]

    calls = cancel_setup(
        monkeypatch, preserved, preserved
    )

    response = run_cancel()

    assert calls == []
    assert response.error.code == "NO_TARGET_ORDERS"
    assert response.cancel_group.verified is False


def test_cancel_incomplete_initial_snapshot(monkeypatch):
    calls = cancel_setup(
        monkeypatch,
        RuntimeError("Incomplete initial snapshot"),
        [],
    )

    response = run_cancel()

    assert calls == []
    assert response.error.code == "OPEN_ORDERS_UNAVAILABLE"


@pytest.mark.parametrize("ack", [
    None,
    [],
    {},
    {"successfulCancels": [], "failedCancels": []},
    {
        "successfulCancels": [{"orderId": "unexpected"}],
        "failedCancels": [],
    },
    {
        "successfulCancels": [
            {"orderId": "1"},
            {"orderId": "1"},
        ],
        "failedCancels": [],
    },
    {
        "successfulCancels": [{"orderId": "1"}],
        "failedCancels": [{"orderId": "1"}],
    },
])
def test_cancel_invalid_acknowledgement(monkeypatch, ack):
    calls = cancel_setup(
        monkeypatch,
        [order("1")],
        [],
        ack=lambda ids: ack,
    )

    response = run_cancel()
    result = cancel_result(response)

    assert len(calls) == 1
    assert response.error.code == "INVALID_CANCEL_ACK"
    assert result.verified is False
    assert result.partial is True


def test_cancel_partial_rejection_stops_batches(monkeypatch):
    targets = [order(str(i)) for i in range(25)]

    def ack(ids):
        return {
            "successfulCancels": [
                {"orderId": oid} for oid in ids[:-1]
            ],
            "failedCancels": [{
                "orderId": ids[-1],
                "errorCode": "permission_denied",
            }],
        }

    calls = cancel_setup(
        monkeypatch,
        targets,
        targets[19:],
        ack=ack,
    )

    response = run_cancel()
    result = cancel_result(response)

    assert len(calls) == 1
    assert response.error.code == "CANCEL_REJECTED"
    assert result.targeted_order_count == 25
    assert result.cancelled_order_count == 19
    assert result.confirmed_absent_count == 19
    assert result.remaining_target_count == 6
    assert result.verified is False
    assert result.partial is True


def test_cancel_already_gone_requires_verification(monkeypatch):
    calls = cancel_setup(
        monkeypatch,
        [order("1")],
        [],
        ack=lambda ids: {
            "successfulCancels": [],
            "failedCancels": [{
                "orderId": "1",
                "errorCode": "order_already_filled",
            }],
        },
    )

    result = cancel_result(run_cancel())

    assert len(calls) == 1
    assert result.cancelled_order_count == 0
    assert result.confirmed_absent_count == 1
    assert result.verified is True


def test_cancel_verification_unavailable(monkeypatch):
    calls = cancel_setup(
        monkeypatch,
        [order("1"), order("2")],
        RuntimeError("Snapshot unavailable"),
    )

    response = run_cancel()
    result = cancel_result(response)

    assert len(calls) == 1
    assert response.error.code == "VERIFY_UNAVAILABLE"
    assert result.cancelled_order_count == 2
    assert result.confirmed_absent_count == 0
    assert result.remaining_target_count == 2
    assert result.verified is False
    assert result.partial is True


def test_cancel_target_still_present(monkeypatch):
    calls = cancel_setup(
        monkeypatch,
        [order("1"), order("2")],
        [order("2")],
    )

    response = run_cancel()
    result = cancel_result(response)

    assert len(calls) == 1
    assert response.error.code == "VERIFICATION_FAILED"
    assert result.confirmed_absent_count == 1
    assert result.remaining_target_count == 1
    assert result.verified is False


def test_cancel_non_target_disappears(monkeypatch):
    calls = cancel_setup(
        monkeypatch,
        [order("1"), protection("sl", "stopLoss", 50)],
        [],
    )

    response = run_cancel()
    result = cancel_result(response)

    assert calls == [["1"]]
    assert response.error.code == "NON_TARGET_CHANGED"
    assert result.verified is False
    assert result.partial is True


@pytest.mark.parametrize("after", [
    None,
    {},
    [None],
    [order("1"), order("1")],
])
def test_cancel_malformed_verification(monkeypatch, after):
    cancel_setup(
        monkeypatch,
        [order("1")],
        after,
    )

    response = run_cancel()
    result = cancel_result(response)

    assert response.error.code == "VERIFY_UNAVAILABLE"
    assert result.confirmed_absent_count == 0
    assert result.verified is False


def mock_http_error(status):
    exc = agent.OndoHTTPError.__new__(
        agent.OndoHTTPError
    )
    Exception.__init__(exc, f"Mock HTTP {status}")
    exc.status = status
    exc.body = "too_many_requests"
    return exc


def test_cancel_rate_limit_preserved(monkeypatch):
    def ack(ids):
        raise mock_http_error(429)

    calls = cancel_setup(
        monkeypatch,
        [order("1")],
        RuntimeError("Verification unavailable"),
        ack=ack,
    )

    response = run_cancel()
    result = cancel_result(response)

    assert len(calls) == 1
    assert result.rate_limited is True
    assert result.verified is False
    assert result.confirmed_absent_count == 0


def test_verification_429_recovers(monkeypatch):
    attempts = []
    sleeps = []

    def snapshot(credentials):
        attempts.append(1)
        if len(attempts) < 3:
            raise mock_http_error(429)
        return [order("1")]

    monkeypatch.setattr(
        agent, "_fetch_open_orders_snapshot", snapshot
    )
    monkeypatch.setattr(
        agent.time, "sleep", sleeps.append
    )

    result = agent._fetch_orders_for_verification({})

    assert len(result) == 1
    assert len(attempts) == 3
    assert sleeps == [1, 2]


def test_verification_429_exhausted(monkeypatch):
    attempts = []

    def snapshot(credentials):
        attempts.append(1)
        raise mock_http_error(429)

    monkeypatch.setattr(
        agent, "_fetch_open_orders_snapshot", snapshot
    )

    with pytest.raises(agent.OndoHTTPError):
        agent._fetch_orders_for_verification({})

    assert len(attempts) == 3



# =========================================================
# Phase 9F: Exact confirmed order identity qualification
# =========================================================

def cancel_with_ids(ids):
    return agent._cancel_order_group(
        "mock-account",
        {
            "symbol": "VVV-USD.P",
            "side": "sell",
            "order_ids": ids,
        },
    )


def test_exact_confirmed_ids_cancel(monkeypatch):
    before = [
        order("a"),
        order("b"),
        order("c"),
    ]

    calls = cancel_setup(monkeypatch, before, [])

    response = cancel_with_ids(["c", "a", "b"])

    assert response.success
    assert response.cancel_group.verified
    assert response.cancel_group.targeted_order_count == 3
    assert response.cancel_group.confirmed_absent_count == 3

    assert calls == [["c", "a", "b"]]


def test_exact_ids_preserve_native_batches(monkeypatch):
    ids = [f"order-{i}" for i in range(125)]

    protected = [
        protection("tp", "takeProfit", "20"),
        protection("sl", "stopLoss", "50"),
        order("opposite", side="buy"),
        order("other", market="BTC-USD.P"),
        order("reduce", reduceOnly=True),
        order("other-native", market="VVV-USDC.P"),
    ]

    before = [order(oid) for oid in ids] + protected

    calls = cancel_setup(
        monkeypatch, before, protected
    )

    response = cancel_with_ids(ids)

    assert response.success
    assert response.cancel_group.verified
    assert agent._CANCEL_BATCH_LIMIT == 20

    assert [len(batch) for batch in calls] == [
        20, 20, 20, 20, 20, 20, 5
    ]

    assert [
        oid for batch in calls for oid in batch
    ] == ids


@pytest.mark.parametrize(
    "confirmed,current",
    [
        (["a", "b"], ["a", "c"]),
        (["a", "b"], ["a", "b", "c"]),
        (["a", "b"], ["a"]),
        (["a", "b"], []),
        (["a"], ["b"]),
    ],
)
def test_exact_ids_scope_changed(
    monkeypatch, confirmed, current
):
    before = [order(oid) for oid in current]

    calls = cancel_setup(monkeypatch, before, [])

    response = cancel_with_ids(confirmed)

    assert not response.success
    assert response.error.code == (
        "CANCELLATION_SCOPE_CHANGED"
    )
    assert calls == []


@pytest.mark.parametrize(
    "confirmed",
    [
        None,
        [],
        "",
        "a",
        123,
        ["a", "a"],
        ["a", None],
        ["a", 1],
        ["a", ""],
        ["a", " "],
        ["a", " b"],
        ["a", "b "],
        {"a": True},
    ],
)
def test_exact_ids_malformed_confirmation(
    monkeypatch, confirmed
):
    calls = cancel_setup(
        monkeypatch,
        [order("a"), order("b")],
        [],
    )

    response = cancel_with_ids(confirmed)

    assert not response.success
    assert response.error.code == (
        "CANCELLATION_SCOPE_CHANGED"
    )
    assert calls == []


def test_exact_ids_cannot_include_protection(monkeypatch):
    before = [
        order("a"),
        protection("tp", "takeProfit", "20"),
    ]

    calls = cancel_setup(monkeypatch, before, [])

    response = cancel_with_ids(["a", "tp"])

    assert not response.success
    assert calls == []


def test_exact_ids_cannot_include_other_market(monkeypatch):
    before = [
        order("a"),
        order("b", market="VVV-USDC.P"),
    ]

    calls = cancel_setup(monkeypatch, before, [])

    response = cancel_with_ids(["a", "b"])

    assert not response.success
    assert calls == []


def test_exact_ids_cannot_include_reduce_only(monkeypatch):
    before = [
        order("a"),
        order("b", reduceOnly=True),
    ]

    calls = cancel_setup(monkeypatch, before, [])

    response = cancel_with_ids(["a", "b"])

    assert not response.success
    assert calls == []


def test_exact_ids_cannot_include_opposite_side(monkeypatch):
    before = [
        order("a"),
        order("b", side="buy"),
    ]

    calls = cancel_setup(monkeypatch, before, [])

    response = cancel_with_ids(["a", "b"])

    assert not response.success
    assert calls == []




@pytest.mark.parametrize(
    "changes,expected",
    [
        ({}, True),
        ({"price": "31"}, False),
        ({"size": "11"}, False),
        ({"market": "VVV-USDC.P"}, False),
        ({"side": "buy"}, False),
        ({"status": "canceled"}, False),
        ({"type": "stopMarket"}, False),
        ({"closePosition": True}, False),
        ({"stopOrderType": "stopLoss"}, False),
        ({"filledSize": "2"}, True),
    ],
)
def test_ondo_strict_order_attributes(changes, expected):
    row = order("a", **changes)

    assert agent._order_matches(
        row,
        market="VVV-USD.P",
        side="sell",
        price=Decimal("30"),
        size=Decimal("10"),
    ) is expected


def test_ondo_native_market_ambiguity(monkeypatch):
    usd = {"market": "VVV-USD.P"}
    usdc = {"market": "VVV-USDC.P"}

    monkeypatch.setattr(
        agent,
        "_fetch_market_metadata",
        lambda credentials: {
            "VVV": usdc,
            "VVV-USD.P": usd,
            "VVV-USDC.P": usdc,
        },
    )

    metadata, error = agent._resolve_market_metadata(
        {}, "VVV"
    )

    assert metadata is None
    assert error.error.code == "AMBIGUOUS_INSTRUMENT"

    metadata, error = agent._resolve_market_metadata(
        {}, "VVV-USD.P"
    )

    assert metadata == usd
    assert error is None

    metadata, error = agent._resolve_market_metadata(
        {}, "VVV-USDC.P"
    )

    assert metadata == usdc
    assert error is None


def test_ondo_canonical_group_exact_ids():
    groups = agent._normalize_open_orders([
        order("b"),
        order("a"),
        order("c", market="VVV-USDC.P"),
    ])

    by_market = {
        row.exchange_instrument: row
        for row in groups
    }

    assert by_market["VVV-USD.P"].order_ids == [
        "a", "b"
    ]

    assert by_market["VVV-USDC.P"].order_ids == [
        "c"
    ]



# Telegram confirmation lifecycle.

def ondo_telegram_fixture(monkeypatch):
    from unittest.mock import Mock
    from plugins.trade.wizard import TradeWizard
    from plugins.trade.canonical import (
        CanonicalResponse,
        CanonicalCancelGroupResult,
    )

    desk = Mock()
    wizard = TradeWizard(tradedesk=desk)

    chat = ("ondo-offline-test",)
    state = wizard._state_for(chat)

    state.exchange = "ondoperps"
    state.account = "offline"
    state.state = "cancel_group_confirm"
    state.cancel = {
        "symbol": "VVV",
        "side": "sell",
        "order_type": "LIMIT",
    }

    rows = [order("a"), order("b")]
    writes = []

    def execute(request):
        if request["operation"] == "positions_orders":
            return CanonicalResponse(
                success=True,
                operation="positions_orders",
                exchange="ondoperps",
                account="offline",
                positions=[],
                order_groups=agent._normalize_open_orders(rows),
                open_order_count=len(rows),
            )

        assert request["operation"] == "cancel_order_group"
        writes.append(dict(request))

        return CanonicalResponse(
            success=True,
            operation="cancel_order_group",
            exchange="ondoperps",
            account="offline",
            cancel_group=CanonicalCancelGroupResult(
                symbol="VVV",
                side="sell",
                targeted_order_count=2,
                cancelled_order_count=2,
                confirmed_absent_count=2,
                remaining_target_count=0,
                verified=True,
                partial=False,
                status="success",
            ),
        )

    desk.execute.side_effect = execute

    return wizard, chat, state, rows, writes


def test_ondo_telegram_exact_ids(monkeypatch):
    wizard, chat, state, rows, writes = (
        ondo_telegram_fixture(monkeypatch)
    )

    preview = wizard._render_cancel_confirm(chat)

    assert "VVV-USD.P" in preview.text
    assert "_ondo_cancel_snapshot" in state.cancel
    assert writes == []

    result = wizard._handle_cancel_group_confirm(
        chat, "confirm"
    )

    assert len(writes) == 1
    assert writes[0]["symbol"] == "VVV-USD.P"
    assert writes[0]["order_ids"] == ["a", "b"]
    assert writes[0]["dry_run"] is False
    assert "Verification: Passed" in result.text

    assert "_ondo_cancel_snapshot" not in state.cancel

    # Replaying confirmation must not submit another write.
    wizard._handle_cancel_group_confirm(chat, "confirm")

    assert len(writes) == 1


@pytest.mark.parametrize(
    "change",
    ["replacement", "added", "removed", "native", "price"],
)
def test_ondo_telegram_stale_confirmation(monkeypatch, change):
    wizard, chat, state, rows, writes = (
        ondo_telegram_fixture(monkeypatch)
    )

    wizard._render_cancel_confirm(chat)

    assert "_ondo_cancel_snapshot" in state.cancel

    if change == "replacement":
        rows[0]["orderId"] = "replacement"
    elif change == "added":
        rows.append(order("c"))
    elif change == "removed":
        rows.pop()
    elif change == "native":
        for row in rows:
            row["market"] = "VVV-USDC.P"
    elif change == "price":
        rows[0]["price"] = "31"

    result = wizard._handle_cancel_group_confirm(
        chat, "confirm"
    )

    assert writes == []
    assert "No cancellation submitted" in result.text
    assert "_ondo_cancel_snapshot" not in state.cancel


def test_ondo_telegram_ambiguous_market(monkeypatch):
    wizard, chat, state, rows, writes = (
        ondo_telegram_fixture(monkeypatch)
    )

    rows.append(order("c", market="VVV-USDC.P"))

    result = wizard._render_cancel_confirm(chat)

    assert "ambiguous" in result.text.lower()
    assert "_ondo_cancel_snapshot" not in state.cancel
    assert writes == []
