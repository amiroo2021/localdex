"""Offline regression tests for Bitbase trading."""

import json
import unittest

from contextlib import nullcontext
from decimal import Decimal
from unittest.mock import patch, Mock
from urllib.parse import parse_qs

from plugins.trade.agents import x_bitbase_agent as A

from plugins.trade.agents.x_bitbase_agent import (
    BitbaseClient,
    signed_headers,
)

from plugins.trade.ladder_math import (
    confirmed_futures_children,
)


class BitbaseTests(unittest.TestCase):

    def test_signature(self):

        headers = signed_headers(
            "demo-access-key-001",
            "demo-secret-key-001",
            "GET",
            "/openapi/fapi/trade/v1/futures/orders/history",
            "limit=20&symbol=btc_usdt",
            timestamp=1788220800000
        )

        self.assertEqual(
            headers["validate-signature"],
            "915dd16639212b1ca473ca74a11705aeae"
            "76a16ed3aa84b000d871103f329e61"
        )

    def test_exact_contract_conversion(self):

        market = {
            "contractSize": "0.0001",
            "minQty": "1",
        }

        self.assertEqual(
            A._wire_contracts(market, "1"),
            10000
        )

        self.assertEqual(
            A._wire_contracts(market, "0.0002"),
            2
        )

        with self.assertRaises(ValueError):

            A._wire_contracts(
                market, "0.00015"
            )

    def test_exact_batch_body_signing(self):

        with patch(
            "plugins.trade.agents.x_bitbase_agent.credential_map",
            return_value={
                "test": {
                    "accesskey": "mock-access",
                    "privatekey": "mock-secret",
                }
            },
        ):

            client = BitbaseClient("test")

        response = Mock()

        response.status_code = 200

        response.json.return_value = {
            "returnCode": 0,
            "result": True,
        }

        children = [
            {
                "symbol": "btc_usdt",
                "price": 44000,
                "origQty": 2,
                "clientOrderId": "testOrder",
            }
        ]

        try:

            with patch.object(
                client.session,
                "request",
                return_value=response
            ) as request:

                self.assertIs(
                    client.create_batch(children),
                    True
                )

                kwargs = request.call_args.kwargs

                body = kwargs["data"].decode()

                headers = kwargs["headers"]

                self.assertEqual(
                    json.loads(
                        parse_qs(body)["list"][0]
                    ),
                    children
                )

                expected = signed_headers(
                    "mock-access",
                    "mock-secret",
                    "POST",
                    "/openapi/fapi/trade/v2/order/create-batch",
                    body=body,
                    timestamp=headers["validate-timestamp"]
                )

                self.assertEqual(
                    headers["validate-signature"],
                    expected["validate-signature"]
                )

                self.assertNotIn("mock-secret", body)

                self.assertNotIn(
                    "mock-secret",
                    str(headers)
                )

        finally:
            client.close()

    def test_central_ladder_allocation(self):

        snapshot = {
            "symbol": "btc_usdt",
            "account": "test",
            "market_id": 1,
            "contract_size": "0.0001",
            "price_increment": "0.1",
            "size_increment": "0.0001",
            "minimum_size": "0.0001",
            "minimum_notional": "5",
            "maximum_notional": "1000000",
            "maximum_size": "10",
            "minimum_limit_price": "0.1",
            "maximum_limit_price": "100000",
            "minimum_orders": 1,
            "maximum_orders": 200,
            "price_rounding": "nearest",
            "single_order": "midpoint",
            "allow_duplicate_prices": True,
        }

        request = {
            "operation": "ladder",
            "exchange": "bitbase",
            "account": "test",
            "symbol": "BTC",
            "native_symbol": "btc_usdt",
            "side": "buy",
            "distribution": "half_gaussian",
            "order_count": 2,
            "orders": 2,
            "start_price": "44000",
            "end_price": "43000",
            "total_volume": "0.0004",
            "time_in_force": "GTX",
        }

        with patch.object(
            A,
            "ladder_constraints",
            return_value=snapshot
        ):

            plan = A._plan_ladder(request)

        prices, sizes = confirmed_futures_children(
            plan, request, plan["instrument"]
        )

        self.assertEqual(len(prices), 2)

        self.assertEqual(
            sum(sizes),
            Decimal("0.0004")
        )

    def test_batch_first_then_reconcile(self):

        client = Mock()

        client.create_batch.return_value = True

        children = [
            {"clientOrderId": f"test{i}"}
            for i in range(101)
        ]

        def reconcile(
            client, children,
            reports, started_ms, callback
        ):

            sizes = [
                len(call.args[0])
                for call
                in client.create_batch.call_args_list
            ]

            # Complete native batch submission
            # before reconciliation.
            self.assertEqual(sizes, [100, 1])

            for report in reports:
                report["status"] = "accepted"

            return reports

        with (
            patch.object(A, "_save_journal"),
            patch.object(
                A, "_execution_lock",
                side_effect=lambda _: nullcontext()
            ),
            patch.object(A.time, "sleep"),
            patch.object(
                A, "_reconcile_batch_children",
                side_effect=reconcile
            ),
        ):

            reports, count = A._submit_native_ladder(
                client,
                children,
                None,
                {},
                None
            )

        self.assertEqual(count, 2)

        self.assertEqual(len(reports), 101)

        self.assertTrue(all(
            row["status"] == "accepted"
            for row in reports
        ))

    def test_selective_cancel_scope(self):

        row = {
            "symbol": "btc_usdt",
            "orderSide": "BUY",
            "positionSide": "LONG",
            "orderType": "LIMIT",
            "_bitbase_source": "regular",
        }

        self.assertTrue(
            A._cancel_matches(
                row, "btc_usdt",
                "buy", "entry_limit"
            )
        )

        self.assertFalse(
            A._cancel_matches(
                row, "btc_usdt",
                "sell", "entry_limit"
            )
        )

        self.assertFalse(
            A._cancel_matches(
                row, "eth_usdt",
                "buy", "all"
            )
        )

    def test_tp_removal_preserves_sl(self):

        row = {
            "triggerProfitPrice": "65",
            "triggerStopPrice": "50",
            "triggerPriceType": "MARK_PRICE",
            "stopDelegateOrderType": "MARKET",
            "stopDelegateTimeInForce": "IOC",
        }

        payload, tp, sl = A._protection_payload(
            {"symbol": "sol_usdt"},
            "LONG",
            row,
            "set_tp",
            Decimal("0")
        )

        self.assertEqual(tp, Decimal("0"))
        self.assertEqual(sl, Decimal("50"))

        self.assertNotIn(
            "triggerProfitPrice", payload
        )

        self.assertEqual(
            payload["triggerStopPrice"], 50
        )

        self.assertEqual(
            payload["stopDelegateOrderType"],
            "MARKET"
        )

    def test_dry_run_not_supported(self):

        for operation in (
            "ladder",
            "new_order",
            "market_order",
            "cancel_orders",
            "cancel_order_group",
            "close_position",
            "set_tp",
            "set_sl",
        ):

            result = A.execute({
                "operation": operation,
                "account": "test",
                "dry_run": True,
            }).to_dict()

            self.assertFalse(result["success"])

            self.assertEqual(
                result["error"]["code"],
                "DRY_RUN_UNSUPPORTED"
            )


if __name__ == "__main__":
    unittest.main()
