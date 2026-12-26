"""Offline PopDEX adapter tests; run in LocalDex without network or credentials."""
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from plugins.trade.agents import x_popdex_agent as p

MARKET = dict(symbol='BTCUSDT', symbolId='20000', baseToken='BTC', quoteToken='USDT',
              category='Futures', status='Trading', tickSize='1', lotSize='0.0001',
              minQty='0.0001', maxQty='100', minNotional='10', maxNotional='10000000',
              defaultLeverage='20', buyLimitPriceRatio='0.1', sellLimitPriceRatio='0.1')
TICKER = dict(symbol='BTCUSDT', symbolId='20000', category='Futures', markPrice='50000',
              indexPrice='50001', lastPrice='49999', bid1Price='49999', ask1Price='50001',
              price24hPcnt='0.025', volume24h='100', turnover24h='5000000')
REGULAR = dict(category='Futures', orderId='1', symbolId='20000', side='Buy', type='Limit',
               reduceOnly=False, price='49000', qty='0.03', remainingQty='0.02', _conditional=False)
COND = dict(category='Futures', orderId='2', symbolId='20000', side='Sell', positionSide='Long',
            marginMode='Cross', orderType='Tpsl', isReduceOnly=True, qty='0.1', _conditional=True,
            positionId='123', tpsl=dict(takeProfitPrice='55000', stopLossPrice='47000'))
POS = dict(category='Futures', id='123', symbolId='20000', holdQty='0.1', positionSide='Long',
           marginMode='Cross', avgOpenPrice='49000', markPrice='50000', unPnl='100', settleToken='USDT')

class Client:
    def get(self, path, query=None):
        assert path == "/api/v1/config/futures-tier"
        assert query == {"symbol": MARKET["symbol"]}
        return [{
            "symbol": MARKET["symbol"],
            "symbolId": MARKET["symbolId"],
            "tiers": [
                {"leverage": "100"},
                {"leverage": "20"},
            ],
        }]

    def markets(self): return [MARKET]
    def ticker(self, market): return TICKER
    def active_orders(self): return [REGULAR, COND]
    def positions(self): return [POS]
    def overview(self): return dict(accountEquity='1000', initialMargin='100', availableMargin='900',
                              totalCollateral='1000', balances=[dict(token='USDT', usdExchangeRate='0.999')])

class TestPopdex(unittest.TestCase):
    def setUp(self): self.client = Client()

    def test_symbol_aliases(self):
        for query in ('BTC', 'BTCUSDT', 'BTC-USDT', 'BTCUSDT.P', 'BTC-PERP', '20000'):
            self.assertEqual(p._market(self.client, query)['symbolId'], '20000')

    def test_ladder_constraints_and_combined_cap(self):
        result = p._constraint_snapshot(self.client, 'bitget', dict(symbol='BTC', side='buy', start_price='50000', end_price='40000'))
        self.assertEqual(result['maximum_orders'], 498)
        self.assertEqual(result['current_open_orders'], 2)
        self.assertEqual(result['max_open_orders'], 500)
        self.assertEqual(result['maximum_batch_orders'], 1)
        self.assertEqual(result['minimum_notional'], '10')
        p._validate_children(['50000'], ['0.0002'], result)
        with self.assertRaises(p.PopdexError): p._validate_children(['50000'], ['0.0001'], result)
        with self.assertRaises(p.PopdexError): p._validate_children(['50000.1'], ['0.0002'], result)
        with patch.object(self.client, 'active_orders', return_value=[REGULAR]*500):
            with self.assertRaisesRegex(p.PopdexError, 'OPEN_ORDER_CAP_REACHED'):
                p._constraint_snapshot(self.client, 'bitget', dict(symbol='BTC',side='buy'))

    def test_remaining_volume_and_combined_protection(self):
        groups = p._groups(self.client, [REGULAR, COND])
        self.assertEqual(len(groups), 2)
        by_type = {group.display_type: group for group in groups}
        self.assertEqual(Decimal(str(by_type['LIMIT'].total_size)), Decimal('0.02'))
        self.assertEqual(Decimal(str(by_type['LIMIT'].vwap)), Decimal('49000'))
        self.assertEqual(by_type['TPSL'].order_count, 1)
        self.assertIsNone(by_type['TPSL'].trigger_price)
        self.assertEqual(sum(group.order_count for group in groups), 2)

    def test_positions_and_settlement_pnl(self):
        result = p._positions(self.client)
        self.assertEqual(len(result), 1)
        row = result[0]
        self.assertEqual(Decimal(str(row.pnl_usd)), Decimal('99.9'))
        self.assertEqual(Decimal(str(row.tp)), Decimal('55000'))
        self.assertEqual(Decimal(str(row.sl)), Decimal('47000'))
        self.assertEqual(row.tp_count, 1)
        self.assertEqual(row.sl_count, 1)

    def test_ticker_identity_with_optional_fields(self):
        self.assertTrue(p._ticker_matches_market(
            {"symbol": "BTCUSDT"}, MARKET))
        self.assertTrue(p._ticker_matches_market(
            {"symbolId": "20000"}, MARKET))
        self.assertFalse(p._ticker_matches_market(
            {"symbol": "ETHUSDT"}, MARKET))
        self.assertFalse(p._ticker_matches_market(
            {"symbol": "BTCUSDT", "symbolId": "999"}, MARKET))
        self.assertFalse(p._ticker_matches_market(
            {"symbol": "BTCUSDT", "category": "Spot"}, MARKET))
        self.assertFalse(p._ticker_matches_market({}, MARKET))

    def test_qualified_write_operations_advertised(self):
        self.assertTrue(p._NATIVE_WRITES <= set(p.capabilities()))
        self.assertTrue({"close_position","set_tp","set_sl"} <= set(p.capabilities()))

    def test_transport_stops_on_403(self):
        with patch.object(p.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout='forbidden\n403')) as run:
            with self.assertRaisesRegex(p.PopdexError, 'HTTP_403'):
                p._http('/api/v1/config/symbols')
            self.assertEqual(run.call_count, 1)

    def test_missing_ticker_fails_planning(self):
        with patch.object(self.client, 'ticker', return_value=dict(TICKER, ask1Price='')):
            with self.assertRaisesRegex(p.PopdexError, 'EMPTY_ORDERBOOK'):
                p._constraint_snapshot(self.client, 'bitget', dict(symbol='BTC',side='buy'))


    def test_native_order_calldata(self):
        from eth_abi import decode
        from eth_utils import keccak

        wallet = "0x" + "12" * 20

        target, data = p._native_order_call(
            wallet,
            20000,
            "pd-test-1",
            side="sell",
            quantity="0.0003",
            price="50000",
            time_in_force="GTX",
        )

        self.assertEqual(
            target,
            "0x" + "0"*36 + "1000",
        )

        raw = bytes.fromhex(data[2:])

        signature = (
            "placeOrder(address,bytes32,uint16,bytes32,"
            "uint256,uint256,uint256,address,uint256)"
        )

        self.assertEqual(
            raw[:4],
            keccak(text=signature)[:4],
        )

        account, cid, mid, flags, price, qty, slip, builder, fee = (
            decode(p._ORDER_TYPES, raw[4:])
        )

        self.assertEqual(account, wallet)
        self.assertEqual(
            cid,
            b"pd-test-1".ljust(32, bytes(1)),
        )
        self.assertEqual(mid, 20000)

        self.assertEqual(
            flags,
            bytes([2,0,1,4,0,0,0,0,0,0]) + bytes(22),
        )

        self.assertEqual(price, 50000 * 10**18)
        self.assertEqual(qty, 3 * 10**14)

        self.assertEqual(
            (slip, builder, fee),
            (0, "0x" + "0"*40, 0),
        )

        _, market_data = p._native_order_call(
            wallet,
            20000,
            "pd-test-2",
            side="buy",
            quantity="0.1",
            market_order=True,
            time_in_force="GTC",
            reduce_only=True,
            position_side="short",
            slippage="0.01",
        )

        decoded = decode(
            p._ORDER_TYPES,
            bytes.fromhex(market_data[10:]),
        )

        self.assertEqual(
            decoded[3],
            bytes([2,1,0,1,0,0,1,2,0,0]) + bytes(22),
        )

        self.assertEqual(decoded[4], 0)
        self.assertEqual(decoded[6], 10**16)

        with self.assertRaises(p.PopdexError):
            p._native_order_call(
                wallet,
                20000,
                "pd-test-3",
                side="buy",
                quantity="0.1",
                market_order=True,
                time_in_force="GTC",
            )

        with self.assertRaises(p.PopdexError):
            p._native_u18("0.0000000000000000001")


    def test_native_default_leverage_and_cancel(self):
        from eth_abi import decode
        from eth_utils import keccak

        wallet = "0x" + "12" * 20

        target, data = p._native_leverage_call(
            wallet,
            20000,
        )

        self.assertEqual(
            target,
            "0x" + "0"*36 + "1009",
        )

        raw = bytes.fromhex(data[2:])

        self.assertEqual(
            raw[:4],
            keccak(
                text="updateLeverage(address,(uint8,uint16,address,uint8))"
            )[:4],
        )

        self.assertEqual(
            decode(p._LEVERAGE_TYPES, raw[4:]),
            (
                wallet,
                (20, 20000, "0x" + "0"*40, 2),
            ),
        )

        self.assertEqual(
            p._constraint_snapshot(
                self.client,
                "bitget",
                {"symbol":"BTC", "side":"buy"},
            )["default_leverage"],
            "20",
        )

        for conditional, function in (
            (False, "cancelOrder"),
            (True, "cancelTriggerOrder"),
        ):
            target, data = p._native_cancel_call(
                wallet,
                "123",
                conditional=conditional,
            )

            raw = bytes.fromhex(data[2:])

            self.assertEqual(
                target,
                "0x" + "0"*36 + "1000",
            )

            self.assertEqual(
                raw[:4],
                keccak(
                    text=function+"(address,uint128,bytes32)"
                )[:4],
            )

            self.assertEqual(
                decode(
                    ("address","uint128","bytes32"),
                    raw[4:],
                ),
                (wallet, 123, bytes(32)),
            )


    def test_native_leverage_read_policy(self):
        from unittest.mock import Mock

        client = Mock()
        client.get.return_value = [{
            "symbol": MARKET["symbol"],
            "symbolId": MARKET["symbolId"],
            "tiers": [{"leverage": "100"}],
        }]

        client.account_get.return_value = [{
            "symbolId": "20000",
            "symbol": "BTCUSDT",
            "leverage": "20",
        }]

        self.assertFalse(
            p._native_leverage_required(client, MARKET)
        )

        client.positions.assert_not_called()

        client.account_get.return_value[0]["leverage"] = "100"
        client.positions.return_value = []

        self.assertTrue(
            p._native_leverage_required(client, MARKET)
        )

        client.positions.return_value = [POS]

        with self.assertRaisesRegex(
            p.PopdexError,
            "LEVERAGE_REDUCTION_WITH_OPEN_POSITIONS",
        ):
            p._native_leverage_required(client, MARKET)



    def test_native_signed_transaction_and_receipt(self):
        from eth_account import Account
        from eth_abi import encode
        from eth_utils import keccak

        signer = Account.from_key("0x" + "01" * 32)
        wallet = "0x" + "12" * 20

        client = SimpleNamespace(
            signer=signer,
            wallet=wallet,
        )

        target, data = p._native_order_call(
            wallet, 20000, "pd-test-1",
            side="buy",
            quantity="0.001",
            price="49000",
        )

        raw, tx_hash = p._native_sign(
            client, target, data,
            1798300000000, 21000, 0,
        )

        self.assertEqual(
            Account.recover_transaction(raw),
            signer.address,
        )

        self.assertEqual(
            tx_hash,
            "0x" + keccak(bytes.fromhex(raw[2:])).hex(),
        )

        expected = dict(
            tx_hash=tx_hash,
            to=target,
            wallet=wallet,
            event="OrderCreate",
            market_id=20000,
            client_oid="pd-test-1",
        )

        topic = "0x" + keccak(
            text="OrderCreate(address,uint16,uint128,bytes32,int256,int256,int256,uint8,bool,uint32)"
        ).hex()

        log = dict(
            address=target,

            topics=[
                topic,
                "0x" + wallet[2:].rjust(64, "0"),
                "0x" + format(20000, "064x"),
            ],

            data="0x" + encode(
                p._EVENT_TYPES["OrderCreate"],
                [
                    123,
                    p._native_client_oid("pd-test-1"),
                    49000 * 10**18,
                    10**15,
                    0,
                    3,
                    True,
                    0,
                ],
            ).hex(),
        )

        receipt = dict(
            transactionHash=tx_hash,
            status="0x1",
            logs=[log],
        )

        self.assertEqual(
            p._native_receipt(receipt, expected)["status"],
            "accepted",
        )

        self.assertEqual(
            p._native_receipt(receipt, expected)["order_id"],
            "123",
        )

        self.assertEqual(
            p._native_receipt(
                receipt,
                dict(expected, client_oid="wrong"),
            )["status"],
            "unknown",
        )

        self.assertEqual(
            p._native_receipt(
                dict(receipt, status="0x0"),
                expected,
            )["status"],
            "rejected",
        )

        bad = dict(
            log,
            data="0x" + encode(
                p._EVENT_TYPES["OrderCreate"],
                [
                    0,
                    p._native_client_oid("pd-test-1"),
                    0, 0, 0, 0, False, 9,
                ],
            ).hex(),
        )

        self.assertEqual(
            p._native_receipt(
                dict(receipt, logs=[bad]),
                expected,
            )["status"],
            "rejected",
        )


    def test_native_transport_never_rebroadcasts_unknown(self):
        import json
        import tempfile

        from pathlib import Path
        from unittest.mock import Mock

        client = Mock()

        client.wallet = "0x" + "12" * 20
        client.signer.address = "0x" + "34" * 20

        tx_hash = "0x" + "ab" * 32

        def rpc(method, params=None):
            return {
                "eth_estimateGas": "0x5208",
                "eth_gasPrice": "0x0",
            }.get(method)

        client.rpc_read.side_effect = rpc

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "state.json"

            def save(path, obj):
                path.write_text(json.dumps(obj))

            with patch.object(
                p, "_native_state_path",
                return_value=path,
            ), patch.object(
                p, "_native_save",
                side_effect=save,
            ), patch.object(
                p, "_native_sign",
                return_value=("0x01", tx_hash),
            ), patch.object(
                p, "_native_poll",
                return_value={
                    "status": "unknown",
                    "tx_hash": tx_hash,
                },
            ), patch.object(
                p, "_http",
                side_effect=p.PopdexError("HTTP_429"),
            ) as send:

                result = p._native_send(
                    client,
                    p._ORDER_CONTRACT,
                    "0x00",
                    "OrderCreate",
                    market_id=20000,
                    client_oid="pd-test-1",
                )

                self.assertEqual(
                    result["status"],
                    "unknown",
                )

                self.assertEqual(
                    json.loads(path.read_text())["pending"]["tx_hash"],
                    tx_hash,
                )

                with self.assertRaisesRegex(
                    p.PopdexError,
                    "PRIOR_TRANSACTION_UNRESOLVED",
                ):
                    p._native_send(
                        client,
                        p._ORDER_CONTRACT,
                        "0x00",
                        "OrderCreate",
                        market_id=20000,
                        client_oid="pd-test-2",
                    )

                self.assertEqual(send.call_count, 1)


    def test_native_market_uses_gtc(self):
        wallet = "0x" + "12" * 20

        with self.assertRaisesRegex(
            p.PopdexError,
            "INVALID_MARKET_TIF",
        ):
            p._native_order_call(
                wallet, 20000, "test",
                side="buy",
                quantity="0.001",
                market_order=True,
                time_in_force="IOC",
                slippage="0.01",
            )

        p._native_order_call(
            wallet, 20000, "test",
            side="buy",
            quantity="0.001",
            market_order=True,
            time_in_force="GTC",
            slippage="0.01",
        )



    def test_native_tpsl_codec_and_receipt(self):
        from eth_abi import decode, encode
        from eth_utils import keccak

        wallet = "0x" + "12"*20

        target, data = p._native_tpsl_call(
            wallet, 20000, "protect",
            "sell", "none", "55000", "47000",
        )

        raw = bytes.fromhex(data[2:])

        signature = (
            "placeTpslOrder(address,bytes32,uint16,bytes32,"
            "uint256,uint256,uint256,uint256,uint256,address,uint256)"
        )

        self.assertEqual(
            raw[:4],
            keccak(text=signature)[:4],
        )

        args = decode(p._TPSL_TYPES, raw[4:])

        self.assertEqual(args[4], 0)

        self.assertEqual(
            args[5:9],
            (55000*10**18, 0, 47000*10**18, 0),
        )

        flags = bytearray(32)
        flags[:3] = bytes([2,3,1])
        flags[8] = 0
        flags[18:23] = bytes([1,1,1,1,1])

        self.assertEqual(args[3], bytes(flags))

        tx_hash = "0x" + "af"*32

        topic = "0x" + keccak(
            text="TriggerOrderCreate(address,uint16,uint128,uint8,bytes32,uint8,bool,uint32)"
        ).hex()

        log = dict(
            address=target,

            topics=[
                topic,
                "0x" + wallet[2:].rjust(64,"0"),
                "0x" + format(20000,"064x"),
            ],

            data="0x" + encode(
                p._EVENT_TYPES["TriggerOrderCreate"],
                [
                    321,
                    3,
                    p._native_client_oid("protect"),
                    0,
                    True,
                    0,
                ],
            ).hex(),
        )

        expected = dict(
            tx_hash=tx_hash,
            event="TriggerOrderCreate",
            wallet=wallet,
            to=target,
            market_id=20000,
            client_oid="protect",
        )

        receipt = dict(
            transactionHash=tx_hash,
            status="0x1",
            logs=[log],
        )

        self.assertEqual(
            p._native_receipt(receipt, expected)["status"],
            "accepted",
        )

        self.assertEqual(
            p._native_receipt(receipt, expected)["order_id"],
            "321",
        )

        self.assertEqual(
            p._native_receipt(
                receipt,
                dict(expected, client_oid="wrong"),
            )["status"],
            "unknown",
        )


    def test_native_combined_protection_preservation(self):
        row = dict(
            COND,
            tpsl=dict(
                COND["tpsl"],
                isFullPositionTpsl=True,
                takeProfitPriceType="MarkPrice",
                takeProfitExecuteOrderType="Market",
                stopLossPriceType="MarkPrice",
                stopLossExecuteOrderType="Market",
            ),
        )

        old, tp, sl = p._native_protection_plan(
            [row], True, Decimal(0)
        )

        self.assertEqual(old, [row])
        self.assertEqual(tp, 0)
        self.assertEqual(sl, Decimal("47000"))

        old, tp, sl = p._native_protection_plan(
            [row], False, Decimal("46000")
        )

        self.assertEqual(
            (tp, sl),
            (Decimal("55000"), Decimal("46000")),
        )

        bad = dict(
            row,
            tpsl=dict(
                row["tpsl"],
                isFullPositionTpsl=False,
            ),
        )

        with self.assertRaisesRegex(
            p.PopdexError,
            "COMBINED_PROTECTION_REQUIRES_MANUAL_REVIEW",
        ):
            p._native_protection_plan(
                [bad], True, Decimal(0)
            )


    def test_native_protection_rejection_never_cancels(self):
        from unittest.mock import Mock

        client = Mock()

        client.wallet = "0x" + "12"*20
        client.markets.return_value = [MARKET]
        client.ticker.return_value = TICKER
        client.positions.return_value = [POS]

        client.account_get.return_value = {
            "positionMode":"Oneway"
        }

        row = dict(
            COND,
            tpsl=dict(
                COND["tpsl"],
                isFullPositionTpsl=True,
                takeProfitPriceType="MarkPrice",
                takeProfitExecuteOrderType="Market",
                stopLossPriceType="MarkPrice",
                stopLossExecuteOrderType="Market",
            ),
        )

        client.active_orders.return_value = [row]

        with patch.object(
            p, "_native_send",
            return_value={"status":"rejected"},
        ), patch.object(
            p, "_native_cancel_protection",
        ) as cancel, patch.object(
            p, "make_failure",
        ) as fail:

            p._native_protection(
                client,
                "bitget",
                "set_tp",
                {
                    "symbol":"BTC",
                    "side":"long",
                    "price":"56000",
                },
            )

            cancel.assert_not_called()
            fail.assert_called_once()


    def test_native_close_is_reduce_only_without_leverage_change(self):
        from unittest.mock import Mock
        from eth_abi import decode

        client = Mock()
        client.wallet = "0x" + "12"*20
        client.markets.return_value = [MARKET]
        client.ticker.return_value = TICKER
        client.positions.side_effect = [[POS], []]

        client.account_get.return_value = {
            "positionMode":"Oneway"
        }

        with patch.object(
            p, "_native_send",
            return_value={
                "status":"filled",
                "order_id":"123",
            },
        ) as send, patch.object(
            p, "_native_prepare_entry",
        ) as leverage, patch.object(
            p, "make_success",
        ) as success:

            p._native_close_position(
                client,
                "bitget",
                {
                    "symbol":"BTC",
                    "side":"long",
                    "expected_position_size":"0.1",
                },
            )

            leverage.assert_not_called()

            data = send.call_args.args[2]

            fields = decode(
                p._ORDER_TYPES,
                bytes.fromhex(data[10:]),
            )

            self.assertEqual(
                fields[3][:10],
                bytes([2,0,1,2,0,0,1,0,0,0]),
            )

            success.assert_called_once()



    def test_native_revert_reason(self):
        from unittest.mock import Mock

        client = Mock()
        tx_hash = "0x" + "ab"*32

        client.rpc_read.side_effect = [
            {
                "transactionHash": tx_hash,
                "status": "0x0",
                "logs": [],
            },
            {
                "message": "Invalid input: Byte [8] must be zero (reserved)"
            },
        ]

        report = p._native_poll(
            client,
            {"tx_hash": tx_hash},
        )

        self.assertEqual(
            report["status"],
            "rejected",
        )

        self.assertIn(
            "Byte [8] must be zero",
            report["failure_reason"],
        )



    def test_native_ioc_price_bounds(self):

        client = Client()

        self.assertEqual(
            p._native_ioc_price(
                client, MARKET, "buy", "0.01"
            ),
            Decimal("50501"),
        )

        self.assertEqual(
            p._native_ioc_price(
                client, MARKET, "sell", "0.01"
            ),
            Decimal("49500"),
        )


    def test_logical_market_uses_native_ioc_limit(self):

        client = Client()

        with patch.object(
            p,
            "_native_prepare_entry",
            return_value="Oneway",
        ), patch.object(
            p,
            "_native_place",
            return_value={
                "status": "accepted",
                "order_id": "123",
            },
        ) as place, patch.object(
            p,
            "make_success",
        ) as success:

            p._native_single(
                client,
                "bitget",
                "market_order",
                {
                    "symbol": "BTC",
                    "side": "buy",
                    "volume": "0.0003",
                },
            )

            args = place.call_args.args

            self.assertEqual(
                args[5],
                Decimal("50501"),
            )

            self.assertEqual(args[7], "IOC")
            self.assertEqual(args[8], 0)

            success.assert_called_once()



    def test_native_implicit_cross_protection(self):
        from unittest.mock import Mock

        row = dict(
            COND,
            marginMode=None,
            positionSide=None,
            positionId=None,
            tpsl={
                "isFullPositionTpsl": True,
                "takeProfitPriceType": "MarkPrice",
                "takeProfitExecuteOrderType": "Market",
                "takeProfitPrice": "55000",
            },
        )

        client = Mock()

        client.active_orders.return_value = [row]

        rows = p._native_protection_rows(
            client,
            MARKET,
            "long",
            POS,
        )

        self.assertEqual(rows, [row])

        self.assertTrue(
            p._native_protection_confirmed(
                rows,
                row["orderId"],
                Decimal("55000"),
                Decimal(0),
            )
        )

        positions = p._positions(
            self.client,
            [row],
        )

        self.assertEqual(
            positions[0].tp_count,
            1,
        )

        self.assertEqual(
            Decimal(str(positions[0].tp)),
            Decimal("55000"),
        )

        client.active_orders.return_value = [
            dict(row, marginMode="Isolated")
        ]

        self.assertEqual(
            p._native_protection_rows(
                client,
                MARKET,
                "long",
                POS,
            ),
            [],
        )



    def test_native_full_position_counterpart_preserved(self):

        tp_only = dict(
            COND,
            tpsl={
                "isFullPositionTpsl": True,
                "takeProfitPriceType": "MarkPrice",
                "takeProfitExecuteOrderType": "Market",
                "takeProfitPrice": "55000",
            },
        )

        sl_only = dict(
            COND,
            tpsl={
                "isFullPositionTpsl": True,
                "stopLossPriceType": "MarkPrice",
                "stopLossExecuteOrderType": "Market",
                "stopLossPrice": "47000",
            },
        )

        # Adding SL to a TP-only order must retain TP.
        old, tp, sl = p._native_protection_plan(
            [tp_only],
            False,
            Decimal("46000"),
        )

        self.assertEqual(old, [tp_only])

        self.assertEqual(
            (tp, sl),
            (
                Decimal("55000"),
                Decimal("46000"),
            ),
        )

        # Adding TP to an SL-only order must retain SL.
        old, tp, sl = p._native_protection_plan(
            [sl_only],
            True,
            Decimal("56000"),
        )

        self.assertEqual(old, [sl_only])

        self.assertEqual(
            (tp, sl),
            (
                Decimal("56000"),
                Decimal("47000"),
            ),
        )

        # Removing the absent TP must retain existing SL.
        old, tp, sl = p._native_protection_plan(
            [sl_only],
            True,
            Decimal(0),
        )

        self.assertEqual(old, [sl_only])

        self.assertEqual(
            (tp, sl),
            (Decimal(0), Decimal("47000")),
        )

        # Removing the last remaining leg cancels protection.
        old, tp, sl = p._native_protection_plan(
            [sl_only],
            False,
            Decimal(0),
        )

        self.assertEqual(old, [sl_only])

        self.assertEqual(
            (tp, sl),
            (Decimal(0), Decimal(0)),
        )

        # Multiple full-position orders must not be modified
        # without resolving the ambiguity.
        with self.assertRaisesRegex(
            p.PopdexError,
            "MULTIPLE_FULL_POSITION_PROTECTIONS",
        ):
            p._native_protection_plan(
                [tp_only, sl_only],
                True,
                Decimal("56000"),
            )


    def test_native_leverage_tier_cap(self):
        from unittest.mock import Mock
        from eth_abi import decode, encode
        from eth_utils import keccak

        restricted = dict(
            MARKET,
            symbol="AAOIUSDT",
            symbolId="21122",
            defaultLeverage="20",
        )

        c = Mock(wallet="0x"+"12"*20)

        c.get.return_value = [{
            "symbol": "AAOIUSDT",
            "symbolId": "21122",
            "tiers": [
                {"leverage": "5"},
                {"leverage": "2"},
            ],
        }]

        c.account_get.return_value = [{
            "symbol": "AAOIUSDT",
            "symbolId": "21122",
            "leverage": "5",
        }]

        self.assertEqual(p._target_leverage(c, restricted), 5)
        self.assertFalse(p._native_leverage_required(c, restricted))
        c.positions.assert_not_called()

        self.assertEqual(
            p._target_leverage(self.client, MARKET),
            20,
        )

        target, data = p._native_leverage_call(
            c.wallet, 21122, 5
        )

        self.assertEqual(
            decode(
                p._LEVERAGE_TYPES,
                bytes.fromhex(data[10:]),
            ),
            (c.wallet, (5, 21122, "0x"+"0"*40, 2)),
        )

        tx = "0x"+"ab"*32

        event = (
            "LeverageUpdated"
            "(address,uint8,uint16,address,uint8,bool,uint32)"
        )

        expected = dict(
            tx_hash=tx,
            wallet=c.wallet,
            to=target,
            event="LeverageUpdated",
            market_id=21122,
            leverage=5,
        )

        receipt = dict(
            transactionHash=tx,
            status="0x1",
            logs=[dict(
                address=target,
                topics=[
                    "0x"+keccak(text=event).hex(),
                    "0x"+c.wallet[2:].rjust(64, "0"),
                ],
                data="0x"+encode(
                    p._EVENT_TYPES["LeverageUpdated"],
                    [2, 21122, "0x"+"0"*40, 5, True, 0],
                ).hex(),
            )],
        )

        self.assertEqual(
            p._native_receipt(receipt, expected)["status"],
            "accepted",
        )

        self.assertEqual(
            p._native_receipt(
                receipt, dict(expected, leverage=20)
            )["status"],
            "unknown",
        )

        c.verify_agent.return_value = {"isGlobal": True}

        c.account_get.side_effect = [
            {"positionMode": "Oneway"},
            [{
                "symbol": "AAOIUSDT",
                "symbolId": "21122",
                "leverage": "2",
            }],
            [{
                "symbol": "AAOIUSDT",
                "symbolId": "21122",
                "leverage": "5",
            }],
        ]

        with patch.object(
            p,
            "_native_send",
            return_value={"status": "accepted"},
        ) as send:
            self.assertEqual(
                p._native_prepare_entry(c, restricted),
                "Oneway",
            )

        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["leverage"], 5)

    def test_native_leverage_capped_snapshot(self):
        with patch.object(
            self.client,
            "get",
            return_value=[{
                "symbol": MARKET["symbol"],
                "symbolId": MARKET["symbolId"],
                "tiers": [{"leverage": "5"}],
            }],
        ):
            result = p._constraint_snapshot(
                self.client,
                "bitget",
                {"symbol": "BTC", "side": "buy"},
            )

        self.assertEqual(result["default_leverage"], "5")
        self.assertEqual(result["maximum_leverage"], "5")

    def test_native_central_ladder_routing(self):
        from plugins.trade.tradedesk import (
            uses_agent_ladder_planning,
        )

        self.assertTrue(
            uses_agent_ladder_planning("popdex")
        )




if __name__ == '__main__': unittest.main()
