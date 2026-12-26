import unittest
from unittest.mock import patch

from plugins.trade.canonical import CanonicalPosition
from plugins.trade.canonical import format_position_funding
from plugins.trade.agents import x_arcus_agent as A


class TestNativePositionFunding(unittest.TestCase):

    def setUp(self):
        self.row = {
            "marketDisplayName": "HYPE-USD",
            "side": "short",
            "size": "13154.03125",
            "averageEntryPrice": "68.753",
            "markPx": "69.788",
            "unrealizedPnl": "-13507.22",
            "cumulativeFunding": {
                "allTime": "7250.922006912",
                "sinceOpen": "386.220032992",
                "sinceChange": "-540.621410781",
            },
        }

    def normalize(self, row=None):
        positions = A._normalize_positions({
            "hype": self.row if row is None else row
        })
        return positions[0]

    def test_native_since_open_exact(self):
        position = self.normalize()

        self.assertEqual(
            position.funding_amount,
            "386.220032992",
        )

        self.assertEqual(
            position.to_dict()["funding_amount"],
            "386.220032992",
        )

        self.assertEqual(
            format_position_funding(position),
            "+386.22",
        )

        self.assertEqual(
            format_position_funding(position.to_dict()),
            "+386.22",
        )

        self.assertIsNone(position.funding_currency)
        self.assertEqual(position.pnl, "-13507.22")
        self.assertEqual(position.pnl_usd, "-13507.22")

    def test_missing_funding_not_inferred(self):
        row = dict(self.row)
        row["cumulativeFunding"] = {"allTime": "123"}

        position = self.normalize(row)

        self.assertIsNone(position.funding_amount)
        self.assertEqual(format_position_funding(position), "—")

    def test_native_zero_and_negative(self):
        for raw, expected in (
            ("0", "0.00"),
            ("-349.391500503", "-349.39"),
            ("0.0001", "+0.0001"),
        ):
            row = dict(self.row)
            row["cumulativeFunding"] = {"sinceOpen": raw}

            position = self.normalize(row)

            self.assertEqual(position.funding_amount, raw)
            self.assertEqual(format_position_funding(position), expected)

    def test_invalid_funding(self):
        for raw in ("NaN", "Infinity", "", "invalid", None):
            row = dict(self.row)
            row["cumulativeFunding"] = {"sinceOpen": raw}

            position = self.normalize(row)

            self.assertIsNone(position.funding_amount)
            self.assertEqual(format_position_funding(position), "—")

    def test_legacy_position_and_currency(self):
        position = CanonicalPosition(
            symbol="BTC",
            side="long",
            size="1",
            entry_price="100",
            pnl="2",
        )

        self.assertEqual(format_position_funding(position), "—")
        self.assertNotIn("funding_amount", position.to_dict())

        self.assertEqual(
            format_position_funding({
                "funding_amount": "12.35",
                "funding_currency": "USDT",
            }),
            "+12.35 USDT",
        )

    def test_position_state_preserves_funding(self):
        payload = {"positions": {"hype": self.row}}

        with patch.object(
            A, "_lookup_credentials",
            return_value={"account": "bitget"},
        ), patch.object(
            A, "_resolve_identity",
            return_value={"canonical_symbol": "HYPE-USD"},
        ), patch.object(
            A, "_symbol_matches_identity",
            return_value=True,
        ), patch.object(
            A, "_public_get",
            return_value=payload,
        ):
            response = A._execute_position_state({
                "account": "bitget",
                "symbol": "HYPE",
            })

        self.assertTrue(response.success)

        self.assertEqual(
            response.positions[0].funding_amount,
            "386.220032992",
        )

    def test_webtrade_rendering(self):
        from webtrade import futures_positions

        html = futures_positions([self.normalize()])

        self.assertIn("Funding:</strong> +386.22", html)


    def test_native_funding_text(self):
        from plugins.trade.canonical import native_funding_text

        for value in ("0", "-1.235", "386.220032992"):
            self.assertEqual(native_funding_text(value), value)

        for value in (None, "", "NaN", "Infinity", "invalid", True):
            self.assertIsNone(native_funding_text(value))

    def test_native_funding_denomination(self):
        from decimal import Decimal
        from plugins.trade.canonical import native_funding_text

        self.assertEqual(
            native_funding_text(
                "-123456",
                lambda raw: Decimal(str(raw)) / Decimal("1000000"),
            ),
            "-0.123456",
        )

        def invalid_conversion(_):
            raise ValueError("Malformed denomination")

        self.assertIsNone(
            native_funding_text("123", invalid_conversion)
        )

    def test_bulk_native_funding(self):
        from plugins.trade.agents import x_bulk_agent as B

        positions = B._positions_from_account({
            "positions": [{
                "symbol": "BTC-USD",
                "size": "1",
                "price": "100",
                "unrealizedPnl": "2",
                "funding": "-0.106328739",
            }],
            "openOrders": [],
        })

        self.assertEqual(
            positions[0].funding_amount,
            "-0.106328739",
        )

    def test_qfex_native_funding(self):
        from plugins.trade.agents import x_qfex_agent as Q

        positions = Q._normalize_positions([{
            "symbol": "BTC",
            "position": "1",
            "average_price": "100",
            "unrealised_pnl": "2",
            "realised_pnl": "0",
            "net_funding": "0.0498336",
        }])

        self.assertEqual(
            positions[0].funding_amount,
            "0.0498336",
        )

    def test_raydium_native_funding(self):
        from plugins.trade.agents import x_raydium_agent as R

        base = {
            "symbol": "PERP_BTC_USDC",
            "position_qty": "0.07328",
            "average_open_price": "45093.7317822",
            "mark_price": "49000",
            "settle_price": "45000",
            "cost_position": "3300",
            "unsettled_pnl": "250",
        }

        for native, expected in (
            ("5.261504", "5.261504"),
            ("-0.805092", "-0.805092"),
            ("0", "0"),
            (None, None),
        ):
            row = dict(base, accrued_funding_fee=native)
            positions = R._normalize_positions([row])

            self.assertEqual(len(positions), 1)
            position = positions[0]
            self.assertEqual(position.funding_amount, expected)

            baseline = R._normalize_positions([base])[0]
            self.assertEqual(position.pnl, baseline.pnl)
            self.assertIsNone(baseline.funding_amount)

            enriched = R._overlay_position_protection(
                positions, []
            )
            self.assertEqual(
                enriched[0].funding_amount, expected
            )
            self.assertEqual(enriched[0].pnl, position.pnl)




if __name__ == "__main__":
    unittest.main()
