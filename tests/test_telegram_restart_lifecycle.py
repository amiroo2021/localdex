import asyncio
from unittest.mock import AsyncMock

import localdex_bot as B

from telegram.ext import Application


def test_real_application_restart_registration():
    app = (
        Application.builder()
        .token("123456:OFFLINE_TEST_TOKEN")
        .concurrent_updates(False)
        .post_init(B.post_init)
        .build()
    )

    assert callable(app.stop_running)
    assert app.post_init is B.post_init
    assert app.update_processor.max_concurrent_updates == 1


def test_telegram_menu_registration():
    async def scenario():
        from unittest.mock import Mock, patch

        app = Mock()
        app.bot.set_my_commands = AsyncMock()
        app.running = True
        app.updater.running = True

        with patch.object(
            B, "post_start", new_callable=AsyncMock
        ) as notify:

            await B.post_init(app)
            await asyncio.sleep(0)

            commands = (
                app.bot.set_my_commands.call_args.args[0]
            )

            assert {c.command for c in commands} == {
                "backtest", "trade", "tradespot", "exchange", "restart"
            }

            notify.assert_awaited_once_with(app)

    asyncio.run(scenario())
