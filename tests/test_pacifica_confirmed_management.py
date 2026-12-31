from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace

import pytest

from plugins.trade.agents import x_pacifica_agent as P
from plugins.exchange import exchange_aggregates as E


def row(oid, symbol="BTC", side="bid", reduce_only=False):
    return {
        "order_id": oid,
        "symbol": symbol,
        "side": side,
        "order_type": "limit",
        "price": "40000",
        "initial_amount": "0.01",
        "filled_amount": "0",
        "cancelled_amount": "0",
        "reduce_only": reduce_only,
        "stop_parent_order_id": None,
    }


@pytest.fixture
def api(monkeypatch):
    P.reset_pacifica_rate_limit_state()

    book = {}
    reads = []
    writes = []

    monkeypatch.setattr(
        P, "_lookup_credentials",
        lambda account: {
            "account": account,
            "address": "test-wallet",
            "agent_wallet": "test-agent",
            "agent_private_key": "test-key",
        },
    )

    monkeypatch.setattr(
        P, "_get_market_info",
        lambda symbol: None,
    )

    monkeypatch.setattr(
        P, "_pacifica_cancel_wait_budget",
        lambda required: True,
    )

    def get(url, params=None):
        assert url.endswith("/orders")

        reads.append((url, params))

        return {
            "success": True,
            "data": list(book.values()),
        }

    def sign(**kwargs):
        assert kwargs["operation_type"] == "cancel_order"
        return dict(kwargs["payload"])

    def post(actions):
        assert 1 <= len(actions) <= 10

        writes.append(actions)

        for action in actions:
            assert action["type"] == "Cancel"
            book.pop(action["data"]["order_id"])

        return {
            "success": True,
            "data": {
                "results": [
                    {
                        "success": True,
                        "order_id": None,
                    }
                    for _ in actions
                ]
            },
        }

    monkeypatch.setattr(P, "_http_get_json", get)
    monkeypatch.setattr(P, "_build_signed_body", sign)
    monkeypatch.setattr(P, "_post_ladder_batch", post)

    yield book, reads, writes

    P.reset_pacifica_rate_limit_state()


def request(ids):
    return {
        "symbol": "BTC",
        "side": "buy",
        "classification": "entry_limit",
        "confirmed_route_scope": True,
        "order_ids": ids,
    }


@pytest.mark.parametrize("count", [1, 10, 25, 245])
def test_native_batch_cancellation(api, count):
    book, reads, writes = api

    ids = list(range(1, count + 1))

    for oid in ids:
        book[oid] = row(oid)

    # These orders must not be cancelled.
    book[1001] = row(1001, side="ask")
    book[1002] = row(1002, symbol="ETH")
    book[1003] = row(1003, reduce_only=True)
    book[1004] = row(1004)

    result = P._execute_cancel_order_group(
        "fibo", request(ids)
    )

    assert result.success
    assert result.cancel_group.verified
    assert result.cancel_group.confirmed_absent_count == count

    assert len(reads) == 2
    assert len(writes) == (count + 9) // 10

    submitted = [
        action["data"]["order_id"]
        for batch in writes
        for action in batch
    ]

    assert submitted == ids
    assert set(book) == {1001, 1002, 1003, 1004}


@pytest.mark.parametrize("scenario", [
    "missing",
    "wrong_side",
    "reduce_only",
    "wrong_market",
])
def test_changed_scope_never_writes(api, scenario):
    book, reads, writes = api

    book[1] = row(1)

    if scenario == "missing":
        book.clear()
    elif scenario == "wrong_side":
        book[1]["side"] = "ask"
    elif scenario == "reduce_only":
        book[1]["reduce_only"] = True
    else:
        book[1]["symbol"] = "ETH"

    result = P._execute_cancel_order_group(
        "fibo", request([1])
    )

    assert not result.success
    assert result.data["write_attempted"] is False
    assert len(reads) == 1
    assert not writes


@pytest.mark.parametrize("ids", [
    [],
    [1, 1],
    [True],
    ["1"],
    [-1],
])
def test_invalid_confirmed_ids_never_query(api, ids):
    book, reads, writes = api

    result = P._execute_cancel_order_group(
        "fibo", request(ids)
    )

    assert not result.success
    assert not reads
    assert not writes


def test_trade_uses_same_batch_engine(api):
    book, reads, writes = api

    for oid in range(1, 22):
        book[oid] = row(oid)

    book[1001] = row(1001, reduce_only=True)

    result = P._execute_cancel_order_group(
        "fibo",
        {"symbol": "BTC", "side": "buy"},
    )

    assert result.success
    assert len(writes) == 3
    assert len(reads) == 2
    assert set(book) == {1001}


def test_rate_limit_stops_without_retry(api, monkeypatch):
    book, reads, writes = api

    ids = list(range(1, 26))

    for oid in ids:
        book[oid] = row(oid)

    def rejected(actions):
        writes.append(actions)
        raise P._PacificaHTTPError(
            status=429,
            path="/orders/batch",
            body="Rate limit exceeded",
        )

    monkeypatch.setattr(P, "_post_ladder_batch", rejected)

    result = P._execute_cancel_order_group(
        "fibo", request(ids)
    )

    assert not result.success
    assert result.error.code == "PACIFICA_RATE_LIMITED"

    assert len(writes) == 1
    assert len(reads) == 1
    assert result.data["verification_complete"] is False


def test_uncertain_write_never_replayed(api, monkeypatch):
    book, reads, writes = api

    ids = list(range(1, 26))

    for oid in ids:
        book[oid] = row(oid)

    def uncertain(actions):
        writes.append(actions)

        for action in actions:
            book.pop(action["data"]["order_id"])

        raise TimeoutError("Response lost")

    monkeypatch.setattr(P, "_post_ladder_batch", uncertain)

    result = P._execute_cancel_order_group(
        "fibo", request(ids)
    )

    assert not result.success
    assert len(writes) == 1
    assert len(reads) == 2

    assert result.cancel_group.confirmed_absent_count == 10
    assert result.cancel_group.remaining_target_count == 15
    assert result.data["verification_complete"] is True


def test_malformed_verification_never_reports_success(
    api, monkeypatch
):
    book, reads, writes = api
    book[1] = row(1)

    original = P._http_get_json

    def get(url, params=None):
        if reads:
            reads.append((url, params))
            return {"success": True}

        return original(url, params)

    monkeypatch.setattr(P, "_http_get_json", get)

    result = P._execute_cancel_order_group(
        "fibo", request([1])
    )

    assert not result.success
    assert len(reads) == 2
    assert len(writes) == 1
    assert result.data["verification_complete"] is False


def test_aggregation_preserves_confirmed_ids(api):
    groups = P._aggregate_open_orders([
        row(1),
        row(2),
        row(3, reduce_only=True),
    ])

    entry = next(g for g in groups if not g.reduce_only)
    protective = next(g for g in groups if g.reduce_only)

    assert entry.order_ids == [1, 2]
    assert entry.order_count == 2
    assert protective.order_ids is None


def test_one_order_query_per_account_snapshot(api, monkeypatch):
    book, reads, writes = api

    book[1] = row(1)

    monkeypatch.setattr(P, "_get_positions", lambda address: [])
    monkeypatch.setattr(P, "_get_mark_prices", lambda: {})

    result = P._execute_positions_orders("fibo")

    assert result.success
    assert len(reads) == 1
    assert not writes
    assert result.order_groups[0].order_ids == [1]


def test_coordinator_delegates_without_account_snapshot(
    api, monkeypatch
):
    book, reads, writes = api

    for oid in range(1, 26):
        book[oid] = row(oid)

    account = E.Account("fibo", "fibo")

    canonical = P._aggregate_open_orders(
        list(book.values())
    )[0]

    group = E.OrderGroup(
        "BTC", "BTC", "buy",
        "entry_limit", "LIMIT", False,
        [(account, canonical)],
    )

    requests = []

    def execute(req):
        requests.append(req)

        assert req["operation"] == "cancel_order_group"
        assert req["confirmed_route_scope"] is True

        return P._execute_cancel_order_group(
            req["account"], req
        )

    runtime = SimpleNamespace(operation=nullcontext)

    monkeypatch.setattr(
        "plugins.trade.runtime.get_runtime",
        lambda: runtime,
    )

    if hasattr(E, "get_runtime"):
        monkeypatch.setattr(
            E, "get_runtime", lambda: runtime
        )

    desk = SimpleNamespace(
        list_accounts=lambda exchange: ["fibo"],
        capabilities=lambda exchange: [
            "positions_orders", "cancel_order_group",
        ],
        supports_confirmed_management_scope=(
            lambda exchange, operation: True
        ),
        execute=execute,
    )

    result = E.execute_group_cancellation(
        desk, "pacifica", [account], group,
        E.cancellation_fingerprint(group),
    )

    assert len(requests) == 1
    assert len(reads) == 2
    assert len(writes) == 3
    assert "Verified accounts: 1/1" in result


def test_credit_wait_without_api_probes(monkeypatch):
    P.reset_pacifica_rate_limit_state()

    clock = [100.0]
    sleeps = []

    monkeypatch.setattr(
        P.time, "monotonic",
        lambda: clock[0],
    )

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(P.time, "sleep", sleep)

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected quota-probing API request")

    monkeypatch.setattr(P, "_http_get_json", forbidden)

    P.record_pacifica_ratelimit_headers(
        {
            "ratelimit": "r=100;t=60",
            "ratelimit-policy": "q=1000;w=60",
        },
        now=clock[0],
        kind="get",
    )

    assert P._pacifica_cancel_wait_budget(Decimal("18"))
    assert len(sleeps) == 1
    assert sleeps[0] >= 60

    P.reset_pacifica_rate_limit_state()
