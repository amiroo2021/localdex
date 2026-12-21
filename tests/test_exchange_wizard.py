from decimal import Decimal
from types import SimpleNamespace

from plugins.exchange.wizard import (
    ExchangeWizard,
    Session,
)

from plugins.exchange.exchange_aggregates import (
    Account,
    PositionGroup,
    ExchangeSnapshot,
    position_fingerprint,
)


def make_state():
    accounts = [
        Account("amiroo", "amiroo"),
        Account("dramiroo", "dramiroo"),
    ]

    group = PositionGroup(
        "HYPE",
        "HYPE",
        "sell",
        [
            (
                account,
                SimpleNamespace(
                    symbol="HYPE",
                    side="short",
                    size="100",
                    entry_price="68",
                    tp="60",
                    sl="75",
                ),
            )
            for account in accounts
        ],
    )

    snapshot = ExchangeSnapshot(
        "bulk",
        accounts,
        [group],
        [],
        [],
        [],
    )

    return Session(
        exchange="bulk",
        accounts=accounts,
        snapshot=snapshot,
        selected_position=group,
        position_confirmation=position_fingerprint(group),
    )


def test_three_column_exchange_menu():
    wizard = ExchangeWizard()

    state = Session(
        exchanges=[
            "apex", "arcus", "bulk",
            "edgex", "hibachi", "rise",
            "vestmarkets",
        ]
    )

    text, markup = wizard.exchange_menu(state)

    assert "Select exchange" in text

    assert [
        len(row) for row in markup.inline_keyboard
    ] == [3, 3, 1, 1]


def test_tp_confirmation():
    wizard = ExchangeWizard()
    state = make_state()

    state.position_operation = "set_tp"
    state.position_price = Decimal("62.5")

    text, markup = wizard.position_confirm_screen(state)

    assert "Confirm Set TP" in text
    assert "amiroo, dramiroo" in text
    assert "62.5" in text
    assert state.screen == "position_confirm"

    assert markup.inline_keyboard[0][0].callback_data.endswith(
        state.position_token
    )


def test_sl_confirmation():
    wizard = ExchangeWizard()
    state = make_state()

    state.position_operation = "set_sl"
    state.position_price = Decimal("76")

    text, markup = wizard.position_confirm_screen(state)

    assert "Confirm Set SL" in text
    assert "Set SL price: 76" in text


def test_full_close_confirmation():
    wizard = ExchangeWizard()
    state = make_state()

    state.position_operation = "close_position"

    text, markup = wizard.position_confirm_screen(state)

    assert "Close 100%" in text
    assert "amiroo, dramiroo" in text
    assert "Confirm Close Positions" in text


def test_confirmation_token_rotates():
    wizard = ExchangeWizard()
    state = make_state()

    state.position_operation = "close_position"

    wizard.position_confirm_screen(state)
    first = state.position_token

    wizard.position_confirm_screen(state)

    assert first != state.position_token


def test_price_prompt():
    wizard = ExchangeWizard()
    state = make_state()

    state.position_operation = "set_tp"

    text, markup = wizard.position_price_screen(state)

    assert "Enter Set TP price (0 to remove):" in text
    assert state.screen == "position_price"


def test_lighter_chain_position_menu(monkeypatch):
    from plugins.exchange import wizard as module
    from plugins.trade.agents import x_lighter_agent as agent

    state = make_state()

    accounts = [
        Account("amiroo", "amiroo", "ARBITRUM"),
        Account("bitget", "bitget", "ROBINHOOD"),
        Account("robin", "robin", "ROBINHOOD"),
    ]

    template = state.selected_position.members[0][1]

    group = PositionGroup(
        "HYPE", "HYPE", "sell",
        [(account, template) for account in accounts],
    )

    state.exchange = "lighter"
    state.accounts = accounts
    state.selected_position = group
    state.snapshot = ExchangeSnapshot(
        "lighter", accounts, [group], [], [], [],
    )

    monkeypatch.setattr(
        module,
        "get_futures_desk",
        lambda: SimpleNamespace(
            capabilities=lambda exchange: agent.capabilities()
        ),
    )

    wizard = ExchangeWizard()

    text, markup = wizard.position_detail(state, 0)

    labels = [
        button.text
        for row in markup.inline_keyboard
        for button in row
    ]

    assert "Set TP" in labels
    assert "Set SL" in labels
    assert "Close Positions" in labels

    # Ambiguous aliases must not expose write actions.

    state.snapshot.accounts.append(
        Account("amiroo", "amiroo", "ROBINHOOD")
    )

    text, markup = wizard.position_detail(state, 0)

    labels = [
        button.text
        for row in markup.inline_keyboard
        for button in row
    ]

    assert "Ambiguous account identity" in text
    assert "Set TP" not in labels
    assert "Set SL" not in labels
    assert "Close Positions" not in labels
