import asyncio
from unittest.mock import AsyncMock

import localdex_bot as B


EXPECTED = [
    ("trade", "Perpetual trading"),
    ("tradespot", "Spot trading"),
    ("backtest", "GoldenFib historical backtest"),
    ("exchange", "Exchange account management"),
        ("restart", "Restart trading service"),
]


def test_exact_command_menu():
    assert [
        (c.command, c.description)
        for c in B.telegram_commands()
    ] == EXPECTED


def test_private_command_scopes(monkeypatch):
    monkeypatch.setattr(B, "ALLOWED_USERS", {12345, 67890})

    bot = AsyncMock()
    bot.set_my_commands.return_value = True

    asyncio.run(B.sync_telegram_commands(bot))

    calls = bot.set_my_commands.call_args_list
    assert len(calls) == 12

    observed = set()

    for call in calls:
        commands = call.args[0]
        scope = call.kwargs["scope"]
        language = call.kwargs["language_code"]

        assert [
            (c.command, c.description)
            for c in commands
        ] == EXPECTED

        observed.add((
            scope.type,
            getattr(scope, "chat_id", None),
            language,
        ))

    expected = {
        (scope, chat, language)
        for scope, chat in [
            ("default", None),
            ("all_private_chats", None),
            ("chat", 12345),
            ("chat", 67890),
        ]
        for language in ("", "en", "fa")
    }

    assert observed == expected


def test_registration_failure_isolated(monkeypatch):
    monkeypatch.setattr(B, "ALLOWED_USERS", {12345})

    bot = AsyncMock()

    bot.set_my_commands.side_effect = [
        RuntimeError("Simulated registration failure"),
        *([True] * 8),
    ]

    asyncio.run(B.sync_telegram_commands(bot))

    assert bot.set_my_commands.call_count == 9
