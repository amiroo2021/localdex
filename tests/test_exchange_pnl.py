from types import SimpleNamespace

from plugins.exchange.exchange_aggregates import (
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

    assert position_pnl_text(group) == "+110.25 USD"

    assert "PnL: +110.25 USD" in (
        render_positions_orders(snap)
    )

    detail = render_position_detail(snap, group)

    assert "Aggregated PnL: +110.25 USD" in detail
    assert "a: +120.50 USD" in detail
    assert "b: -20.25 USD" in detail

    state = Session(
        exchange="bulk",
        accounts=snap.accounts,
        snapshot=snap,
    )

    _, markup = ExchangeWizard().management_menu(state)

    assert "+110.25 USD" in (
        markup.inline_keyboard[0][0].text
    )


def test_combined_usd_stablecoins():
    snap = snapshot_for({
        "a": ("100", "USDC"),
        "b": ("-25", "USDT"),
    })

    assert position_pnl_text(snap.positions[0]) == (
        "+75.00 USD"
    )


def test_missing_pnl_and_failed_account():
    snap = snapshot_for({
        "a": ("100", "USDC"),
        "b": (None, "USDC"),
        "c": None,
    })

    assert position_pnl_text(
        snap.positions[0], snap.position_failures
    ) == "+100.00 USD [partial]"


def test_unknown_currency():
    snap = snapshot_for({
        "a": ("100", None),
        "b": ("50", None),
    }, exchange="unknown_venue")

    text = position_pnl_text(snap.positions[0])

    assert "unknown units" in text
    assert "partial" in text
    assert "+150.00" not in text


def test_zero_pnl():
    snap = snapshot_for({
        "a": ("0", "USDC"),
    })

    assert position_pnl_text(snap.positions[0]) == (
        "+0.00 USD"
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

    assert "-250.00 USD" in position_group_label(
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
        "+120.00 USD"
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
        "+100.00 USD / +0.25 BTC [partial]"
    )


def test_lighter_explicit_currency_has_priority():
    snap = snapshot_for({
        "a": ("0.25", "BTC"),
        "b": ("100", None),
    }, exchange="lighter")

    assert position_pnl_text(snap.positions[0]) == (
        "+100.00 USD / +0.25 BTC [partial]"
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
        "+23.00 USD"
    )


def test_stablecoin_zero_net_total():
    snap = snapshot_for({
        "a": ("34", "USDC"),
        "b": ("-34", "USDT"),
    })

    assert position_pnl_text(snap.positions[0]) == (
        "+0.00 USD"
    )


def test_mixed_stablecoins_with_unknown_currency():
    snap = snapshot_for({
        "a": ("34", "USDC"),
        "b": ("-11", "USDG"),
        "c": ("100", None),
    }, exchange="unknown_venue")

    text = position_pnl_text(snap.positions[0])

    assert "+23.00 USD" in text
    assert "unit unconfirmed" in text
    assert "[partial]" in text


def test_exchange_default_pnl_denominations():
    from plugins.exchange.exchange_aggregates import (
        _EXCHANGE_PNL_DEFAULT_UNITS,
    )

    for exchange in _EXCHANGE_PNL_DEFAULT_UNITS:
        snap = snapshot_for({
            "a": ("100", None),
            "b": ("-25", None),
        }, exchange=exchange)

        assert position_pnl_text(
            snap.positions[0]
        ) == "+75.00 USD", exchange


def test_reya_rusd_and_nado_usdt0():
    snap = snapshot_for({
        "a": ("100", "RUSD"),
        "b": ("-25", "USDT0"),
    })

    assert position_pnl_text(
        snap.positions[0]
    ) == "+75.00 USD"


def test_explicit_cent_denomination():
    snap = snapshot_for({
        "a": ("12345", "USC"),
    }, exchange="mt5")

    assert position_pnl_text(
        snap.positions[0]
    ) == "+123.45 USD"


def test_total_exchange_pnl():
    from decimal import Decimal
    from plugins.exchange.exchange_aggregates import (
        exchange_pnl_summary,
        position_pnl_summary,
    )

    snap = snapshot_for({
        "a": ("100", "USDC"),
        "b": ("-25", "USDT"),
        "c": ("50", "RUSD"),
    })

    result = exchange_pnl_summary(snap)

    assert result.usd == Decimal("125")
    assert result.usd_count == 3
    assert not result.partial

    group = snap.positions[0]

    assert position_pnl_summary(
        group, account=snap.accounts[0]
    ).usd == Decimal("100")

    assert "Total unrealized PnL: +125.00 USD" in (
        render_positions_orders(snap)
    )


def test_exchange_total_multiple_groups():
    from copy import deepcopy
    from decimal import Decimal
    from plugins.exchange.exchange_aggregates import (
        exchange_pnl_summary,
    )

    snap = snapshot_for({
        "a": ("100", "USDC"),
    })

    other = deepcopy(snap.positions[0])
    other.symbol = "ETH"
    other.instrument = "ETH"

    account, row = other.members[0]
    row.pnl = "-25"

    other.pnl_units = {
        (account, id(row)): "USDT"
    }

    snap.positions.append(other)

    result = exchange_pnl_summary(snap)

    assert result.usd == Decimal("75")
    assert not result.partial


def test_exchange_total_failed_coverage():
    from plugins.exchange.exchange_aggregates import (
        exchange_pnl_summary,
        format_pnl_summary,
    )

    snap = snapshot_for({
        "a": ("100", "USDC"),
        "b": None,
    })

    result = exchange_pnl_summary(snap)

    assert result.partial
    assert format_pnl_summary(result) == (
        "+100.00 USD [partial]"
    )


def test_exchange_total_empty_positions():
    from plugins.exchange.exchange_aggregates import (
        ExchangeSnapshot,
        exchange_pnl_summary,
        format_pnl_summary,
    )

    snap = ExchangeSnapshot(
        "arcus", [], [], [], [], []
    )

    assert format_pnl_summary(
        exchange_pnl_summary(snap)
    ) == "+0.00 USD"


def test_explicit_pnl_currency_overrides_default():
    from types import SimpleNamespace
    from plugins.exchange.exchange_aggregates import (
        position_pnl_unit,
    )

    response = SimpleNamespace(
        data={},
        balance=None,
        portfolio_summary=None,
    )

    row = SimpleNamespace(pnl_currency="BTC")

    assert position_pnl_unit(
        response, row, "apex"
    ) == "BTC"
