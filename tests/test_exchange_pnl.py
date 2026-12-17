from types import SimpleNamespace

from plugins.exchange.service import (
    Account,
    collect_positions_orders,
    position_pnl_text,
    position_group_label,
    position_fingerprint,
    render_positions_orders,
    render_position_detail,
    direction_emoji,
)
from plugins.exchange.wizard import ExchangeWizard, Session


class Desk:
    def __init__(self, rows):
        self.rows = rows
        self.requests = []

    def execute(self, request):
        self.requests.append(request)
        assert request["operation"] == "positions_orders"

        item = self.rows[request["account"]]

        if item is None:
            return SimpleNamespace(success=False)

        pnl, unit = item

        return SimpleNamespace(
            success=True,
            data={},
            balance=None,
            portfolio_summary=SimpleNamespace(unit=unit),
            positions=[
                SimpleNamespace(
                    symbol="BTC",
                    side="long",
                    size="1",
                    entry_price="60000",
                    pnl=pnl,
                )
            ],
            order_groups=[],
        )


def snapshot_for(rows, exchange="bulk"):
    accounts = [Account(a, a) for a in rows]
    desk = Desk(rows)

    snapshot = collect_positions_orders(
        desk, exchange, accounts
    )

    assert len(desk.requests) == len(accounts)
    return snapshot


def test_aggregate_pnl():
    snap = snapshot_for({
        "a": ("120.50", "USDC"),
        "b": ("-20.25", "USDC"),
        "c": ("10", "USDC"),
    })

    group = snap.positions[0]

    assert position_pnl_text(group) == "+110.25 USDC"

    assert "PnL: +110.25 USDC" in (
        render_positions_orders(snap)
    )

    detail = render_position_detail(snap, group)

    assert "Aggregated PnL: +110.25 USDC" in detail
    assert "a: +120.50 USDC" in detail
    assert "b: -20.25 USDC" in detail

    state = Session(
        exchange="bulk",
        accounts=snap.accounts,
        snapshot=snap,
    )

    _, markup = ExchangeWizard().management_menu(state)

    assert "+110.25 USDC" in (
        markup.inline_keyboard[0][0].text
    )


def test_combined_usd_stablecoins():
    snap = snapshot_for({
        "a": ("100", "USDC"),
        "b": ("-25", "USDT"),
    })

    assert position_pnl_text(snap.positions[0]) == (
        "+100.00 USDC -25.00 USDT; Total: +75.00 USD"
    )


def test_missing_pnl_and_failed_account():
    snap = snapshot_for({
        "a": ("100", "USDC"),
        "b": (None, "USDC"),
        "c": None,
    })

    assert position_pnl_text(
        snap.positions[0], snap.position_failures
    ) == "+100.00 USDC [partial]"


def test_unknown_currency():
    snap = snapshot_for({
        "a": ("100", None),
        "b": ("50", None),
    })

    text = position_pnl_text(snap.positions[0])

    assert "unknown units" in text
    assert "partial" in text
    assert "+150.00" not in text


def test_zero_pnl():
    snap = snapshot_for({
        "a": ("0", "USDC"),
    })

    assert position_pnl_text(snap.positions[0]) == (
        "+0.00 USDC"
    )


def test_direction_icons():
    assert direction_emoji("buy") == "🔵"
    assert direction_emoji("sell") == "🔴"


def test_pnl_does_not_change_confirmation():
    snap = snapshot_for({
        "a": ("100", "USDC"),
    })

    group = snap.positions[0]
    before = position_fingerprint(group)

    group.members[0][1].pnl = "-250"

    assert position_fingerprint(group) == before

    assert "-250.00 USDC" in position_group_label(
        group, 1
    )


def test_multiple_usd_equivalent_units():
    snap = snapshot_for({
        "a": ("100", "USDC"),
        "b": ("-25", "usdt"),
        "c": ("50", "USDG"),
        "d": ("-10", "USD"),
        "e": ("5", "DAI"),
    })

    assert position_pnl_text(snap.positions[0]) == (
        "+100.00 USDC -25.00 USDT +50.00 USDG -10.00 USD +5.00 DAI; Total: +120.00 USD"
    )


def test_lighter_missing_pnl_units():
    snap = snapshot_for({
        "a": ("100", None),
        "b": ("-25", None),
        "c": ("50", None),
    }, exchange="lighter")

    assert position_pnl_text(snap.positions[0]) == (
        "+125.00 USD"
    )


def test_non_usd_currency_remains_separate():
    snap = snapshot_for({
        "a": ("100", "USDC"),
        "b": ("0.25", "BTC"),
    })

    assert position_pnl_text(snap.positions[0]) == (
        "+0.25 BTC / +100.00 USDC"
    )


def test_lighter_explicit_currency_has_priority():
    snap = snapshot_for({
        "a": ("0.25", "BTC"),
        "b": ("100", None),
    }, exchange="lighter")

    assert position_pnl_text(snap.positions[0]) == (
        "+0.25 BTC / +100.00 USD"
    )


def test_lighter_failed_account_remains_partial():
    snap = snapshot_for({
        "a": ("100", None),
        "b": None,
    }, exchange="lighter")

    assert position_pnl_text(
        snap.positions[0], snap.position_failures
    ) == "+100.00 USD [partial]"


def test_usdc_usdg_signed_total():
    snap = snapshot_for({
        "a": ("34", "USDC"),
        "b": ("-11", "USDG"),
    })

    assert position_pnl_text(snap.positions[0]) == (
        "+34.00 USDC -11.00 USDG; Total: +23.00 USD"
    )


def test_stablecoin_zero_net_total():
    snap = snapshot_for({
        "a": ("34", "USDC"),
        "b": ("-34", "USDT"),
    })

    assert position_pnl_text(snap.positions[0]) == (
        "+34.00 USDC -34.00 USDT; Total: +0.00 USD"
    )


def test_mixed_stablecoins_with_unknown_currency():
    snap = snapshot_for({
        "a": ("34", "USDC"),
        "b": ("-11", "USDG"),
        "c": ("100", None),
    })

    text = position_pnl_text(snap.positions[0])

    assert "Total: +23.00 USD" in text
    assert "unit unconfirmed" in text
    assert "[partial]" in text
