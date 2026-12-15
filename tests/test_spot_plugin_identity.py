import importlib


def test_spot_plugin_module_identity():
    current = importlib.import_module(
        "plugins.tradespot.wizard"
    )
    legacy = importlib.import_module(
        "plugins.trade.tradespot_wizard"
    )

    assert current is legacy
    assert current._WIZARD is legacy._WIZARD

    from plugins.trade import tradespot_wizard

    assert tradespot_wizard is current


def test_spot_plugin_handler_identity():
    current = importlib.import_module(
        "plugins.tradespot.wizard"
    )
    legacy = importlib.import_module(
        "plugins.trade.tradespot_wizard"
    )

    for name in (
        "TradeSpotWizard",
        "Screen",
        "SpotWizardState",
        "handle_tradespot_command",
        "handle_tradespot_callback",
        "handle_tradespot_text",
    ):
        assert getattr(current, name) is getattr(legacy, name)
