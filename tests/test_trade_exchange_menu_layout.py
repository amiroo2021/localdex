from types import SimpleNamespace

import pytest

from plugins.trade import wizard


def render_menu(exchanges):
    classes = [
        cls
        for cls in vars(wizard).values()
        if isinstance(cls, type)
        and cls.__module__ == wizard.__name__
        and "_render_select_exchange" in cls.__dict__
    ]

    assert len(classes) == 1

    state = SimpleNamespace(state=None)

    fake = SimpleNamespace(
        _desk=SimpleNamespace(
            list_exchanges=lambda: list(exchanges)
        ),
        _state_for=lambda key: state,
    )

    screen = classes[0]._render_select_exchange(
        fake, (1, 1)
    )

    assert state.state == "select_exchange"
    assert screen.state == "select_exchange"

    return screen.buttons


@pytest.mark.parametrize("count", [1, 2, 3, 4, 25, 26, 27])
def test_exchange_layout(count):
    exchanges = [
        f"Exchange{i:02d}"
        for i in reversed(range(count))
    ]

    rows = render_menu(exchanges)
    exchange_rows = rows[:-1]

    assert len(exchange_rows) == (count + 2) // 3
    assert all(
        len(row) == 3
        for row in exchange_rows[:-1]
    )
    assert 1 <= len(exchange_rows[-1]) <= 3

    expected = [
        wizard._button_row(ex, f"exchange:{ex}")
        for ex in sorted(exchanges, key=str.casefold)
    ]

    actual = [
        button
        for row in exchange_rows
        for button in row
    ]

    assert actual == expected

    assert rows[-1] == [
        wizard._button_row(
            *wizard.BUTTON_SUMMATIVE_REPORT
        ),
        wizard._button_row(*wizard.BUTTON_EXIT),
    ]


def test_case_insensitive_sorting():
    exchanges = [
        "Vestmarkets",
        "arcus",
        "AZverse",
        "Aftermath",
        "hyperliquid",
        "ApeX",
    ]

    rows = render_menu(exchanges)

    expected = [
        "Aftermath",
        "ApeX",
        "arcus",
        "AZverse",
        "hyperliquid",
        "Vestmarkets",
    ]

    assert [
        button
        for row in rows[:-1]
        for button in row
    ] == [
        wizard._button_row(ex, f"exchange:{ex}")
        for ex in expected
    ]


def test_empty_exchange_registry():
    assert render_menu([]) == [
        [wizard._button_row(*wizard.BUTTON_EXIT)]
    ]
