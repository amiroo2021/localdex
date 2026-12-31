import ast
import inspect
from unittest.mock import patch

import pytest

from plugins.trade.agents import x_apex_agent as A


@pytest.mark.parametrize("name", [
    "_apex_resolve_instrument",
    "_apex_list_instruments",
    "_apex_market_price",
    "_apex_get_tickers",
])
def test_market_operations_avoid_private_client(name):
    source = inspect.getsource(getattr(A, name))
    tree = ast.parse(source)

    calls = [
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
    ]

    assert "_public_market_client" in calls
    assert "_client_for_credentials" not in calls
    assert "get_account_v3()" not in source


def test_public_client_configuration_cache():

    class FakePublic:

        def __init__(self, endpoint, **kwargs):
            assert not kwargs

        def configs_v3(self):
            return {
                "data": {
                    "contractConfig": {
                        "perpetualContract": []
                    }
                }
            }

    with patch(
        "apexomni.http_public.HttpPublic",
        FakePublic,
    ):
        client = A._public_market_client()
        client.configs_v3()

        assert client.configV3 == {
            "contractConfig": {
                "perpetualContract": []
            }
        }
