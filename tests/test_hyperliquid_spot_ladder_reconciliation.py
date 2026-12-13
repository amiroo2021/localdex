
import paths
from unittest.mock import Mock

import pytest

from plugins.trade.agents import x_hyperliquid_spot_agent as ladder


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "installation_root", lambda: tmp_path)

    monkeypatch.setattr(
        ladder, "_lookup_credentials",
        Mock(return_value=("test-wallet", "test-secret"))
    )

    forbidden = Mock(
        side_effect=AssertionError(
            "Reconciliation attempted a trading operation"
        )
    )

    monkeypatch.setattr(
        ladder, "_build_exchange_client", forbidden
    )
    monkeypatch.setattr(
        ladder, "_submit_batch", forbidden
    )

    yield forbidden

    forbidden.assert_not_called()


def test_reconcile_all_classifications(
    monkeypatch, isolated
):
    execution_id = ladder._ladder_new_execution_id()

    ids = [
        ladder._ladder_new_client_order_id(
            execution_id, i
        )
        for i in range(5)
    ]

    def post_info(payload):
        assert payload["user"] == "test-wallet"

        if payload["type"] == "openOrders":
            return [
                {
                    "cloid": ids[0],
                    "coin": "@107",
                    "oid": 101,
                    "sz": "1",
                }
            ]

        assert payload["type"] == "historicalOrders"

        return [
            {
                "order": {
                    "cloid": ids[1],
                    "coin": "@107",
                    "oid": 102,
                },
                "status": "canceled",
                "statusTimestamp": 100,
            },
            {
                "order": {
                    "cloid": ids[1],
                    "coin": "@107",
                    "oid": 102,
                },
                "status": "filled",
                "statusTimestamp": 200,
            },
            {
                "order": {
                    "cloid": ids[2],
                    "coin": "@107",
                    "oid": 103,
                },
                "status": "canceled",
                "statusTimestamp": 200,
            },
            {
                "order": {
                    "cloid": ids[3],
                    "coin": "@107",
                    "oid": 104,
                },
                "status": "marginCanceled",
                "statusTimestamp": 200,
            },
        ]

    reader = Mock(side_effect=post_info)

    monkeypatch.setattr(
        ladder, "_post_info", reader
    )

    rows = ladder.reconcile_batch(
        account="TEST",
        symbol="SOLUSDC",
        expected_client_order_ids=ids,
    )

    assert len(rows) == 5

    assert [
        row["classification"] for row in rows
    ] == [
        "FOUND_OPEN",
        "FOUND_FILLED",
        "FOUND_CANCELED",
        "FOUND_OTHER_TERMINAL",
        "NOT_FOUND",
    ]

    assert [
        row["exchange_order_id"] for row in rows
    ] == ["101", "102", "103", "104", None]

    assert reader.call_count == 2


@pytest.mark.parametrize("failed_endpoint", [
    "openOrders",
    "historicalOrders",
    "both",
])
def test_query_failure(
    monkeypatch, isolated, failed_endpoint
):
    def post_info(payload):
        if failed_endpoint in (
            payload["type"], "both"
        ):
            raise TimeoutError("Simulated read timeout")

        return []

    monkeypatch.setattr(
        ladder, "_post_info",
        Mock(side_effect=post_info)
    )

    rows = ladder.reconcile_batch(
        account="TEST",
        symbol="SOLUSDC",
        expected_client_order_ids=["test-cloid"],
    )

    assert len(rows) == 1
    assert rows[0]["classification"] == "QUERY_UNKNOWN"
    assert rows[0]["query_error"]


def test_reconciliation_persistence(
    monkeypatch, isolated
):
    execution_id = ladder._ladder_new_execution_id()

    cid = ladder._ladder_new_client_order_id(
        execution_id, 0
    )

    record = {
        "execution_id": execution_id,
        "account": "TEST",
        "submission_state": "STOPPED_EARLY",
        "children": [
            {
                "client_order_id": cid,
                "exchange_order_id": None,
                "submission_classification": "UNKNOWN",
                "reconciliation_classification": None,
            }
        ],
    }

    ladder._ladder_persist_atomic(
        ladder._ladder_record_path(
            "TEST", execution_id
        ),
        record,
    )

    assert len(
        ladder.list_unresolved_ladders("TEST")
    ) == 1

    ladder.update_ladder_reconciliation(
        "TEST",
        execution_id,
        [
            {
                "client_order_id": cid,
                "exchange_order_id": "12345",
                "classification": "FOUND_OPEN",
                "exchange_status": "open",
            }
        ],
    )

    stored = ladder._ladder_load_record(
        "TEST", execution_id
    )

    child = stored["children"][0]

    assert child["exchange_order_id"] == "12345"
    assert child["reconciliation_classification"] == "FOUND_OPEN"
    assert child["last_reconciled_status"] == "open"
    assert stored["last_reconciliation_at"] is not None


def test_open_orders_skip_unnecessary_history(
    monkeypatch, isolated
):
    reader = Mock(return_value=[
        {
            "cloid": "test-cloid",
            "coin": "@107",
            "oid": 101,
        }
    ])

    monkeypatch.setattr(
        ladder, "_post_info", reader
    )

    rows = ladder.reconcile_batch(
        account="TEST",
        symbol="SOLUSDC",
        expected_client_order_ids=["test-cloid"],
    )

    assert rows[0]["classification"] == "FOUND_OPEN"
    assert reader.call_count == 1
    assert reader.call_args.args[0]["type"] == "openOrders"
