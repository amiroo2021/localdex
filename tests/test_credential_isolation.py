"""Installation-local exchange credential isolation tests."""

import importlib
import pytest
import paths


TARGETS = [
    ("aftermath", "_combined_env", "AFTERMATH_", ()),
    ("apex", "_combined_casefold_env", "APEX_", ()),
    ("arcus", "_combined_env", "ARCUS_", ("ARCUS_",)),
    ("aster", "_combined_aster_env", "ASTER_", ()),
    ("azverse", "_combined_azverse_env", "AZVERSE_", ()),
    ("bulk", "_combined_bulk_env", "BULK_", ()),
    ("edgex", "_env", "EDGEX_", ()),
    ("hibachi", "_combined_hibachi_env", "HIBACHI_", ()),
    ("lighter", "_combined_lighter_env", "LIGHTER_", ()),
    ("mexc", "_combined_mexc_env", "MEXC_", ()),
    ("mexc_spot", "_combined_mexc_env", "MEXC_", ()),
    ("mt5", "_combined_mt5_env", "MT5_", ()),
    ("nado", "_combined_nado_env", "NADO_", ()),
    ("ondoperps", "_combined_ondoperps_env", "ONDOPERPS_", ()),
    ("pacifica", "_combined_pacifica_env", "PACIFICA_", ()),
    ("phemex", "_combined_phemex_env", "PHEMEX_", ()),
    ("qfex", "_combined_qfex_env", "QFEX_", ()),
    ("raydium", "_combined_env", "RAYDIUM_", ("RAYDIUM_",)),
    ("reya", "_env", "REYA_", ()),
    ("vestmarkets", "_combined_vest_env", "VEST_", ()),
    ("weex", "_combined_weex_env", "WEEX_", ()),
]

SINGLE_KEY_TARGETS = [
    ("aftermath", "AFTERMATH_"),
    ("hyperliquid", "HYPERLIQUID_"),
    ("ondoperps", "ONDOPERPS_"),
    ("rise", "RISE_"),
    ("vestmarkets", "VEST_"),
]


def agent(exchange):
    return importlib.import_module(
        f"plugins.trade.agents.x_{exchange}_agent"
    )


@pytest.fixture(autouse=True)
def root(tmp_path, monkeypatch):
    installation = tmp_path / "PortableDex"
    installation.mkdir()

    monkeypatch.setattr(
        paths, "installation_root", lambda: installation
    )

    return installation


def write_env(root, values):
    paths.atomic_write_text(
        root / ".env",
        "".join(
            f"{key}={value}\n"
            for key, value in values.items()
        ),
    )


def load(exchange, function, args):
    result = getattr(agent(exchange), function)(*args)

    assert isinstance(result, dict)

    return {
        key.upper(): (
            value[1] if isinstance(value, tuple) else value
        )
        for key, value in result.items()
    }


@pytest.mark.parametrize(
    "exchange,function,prefix,args", TARGETS
)
def test_local_credentials_win(
    root, monkeypatch, exchange, function, prefix, args
):
    key = prefix + "TEST_API_KEY"

    monkeypatch.setenv(key, "foreign-value")
    write_env(root, {key: "local-value"})

    result = load(exchange, function, args)

    assert result[key] == "local-value"


@pytest.mark.parametrize(
    "exchange,function,prefix,args", TARGETS
)
def test_inherited_credentials_ignored(
    root, monkeypatch, exchange, function, prefix, args
):
    key = prefix + "FOREIGN_API_KEY"

    monkeypatch.setenv(key, "foreign-secret")
    write_env(root, {})

    result = load(exchange, function, args)

    assert key not in result


@pytest.mark.parametrize(
    "exchange,function,prefix,args", TARGETS
)
def test_missing_env_no_fallback(
    root, monkeypatch, exchange, function, prefix, args
):
    key = prefix + "TEST_API_KEY"

    monkeypatch.setenv(key, "foreign-secret")

    assert not (root / ".env").exists()

    result = load(exchange, function, args)

    assert key not in result


@pytest.mark.parametrize(
    "exchange,function,prefix,args", TARGETS
)
def test_independent_installations(
    root, monkeypatch, exchange, function, prefix, args
):
    key = prefix + "TEST_API_KEY"

    write_env(root, {key: "first-installation"})

    assert load(exchange, function, args)[key] == (
        "first-installation"
    )

    second = root.parent / "AnotherDex"
    second.mkdir()

    monkeypatch.setattr(
        paths, "installation_root", lambda: second
    )

    write_env(second, {key: "second-installation"})

    assert load(exchange, function, args)[key] == (
        "second-installation"
    )

    monkeypatch.setattr(
        paths, "installation_root", lambda: root
    )

    assert load(exchange, function, args)[key] == (
        "first-installation"
    )


@pytest.mark.parametrize(
    "exchange,function,prefix,args", TARGETS
)
def test_no_external_env_file(
    root, monkeypatch, exchange, function, prefix, args
):
    key = prefix + "TEST_API_KEY"

    external = root.parent / "ForeignDex"
    external.mkdir()

    (external / ".env").write_text(
        f"{key}=foreign-secret\n"
    )

    monkeypatch.setenv("HERMES_HOME", str(external))
    monkeypatch.setenv("DEX_HOME", str(external))
    monkeypatch.setenv("HOME", str(external))

    result = load(exchange, function, args)

    assert key not in result


@pytest.mark.parametrize(
    "exchange,prefix", SINGLE_KEY_TARGETS
)
def test_single_key_local_wins(
    root, monkeypatch, exchange, prefix
):
    key = prefix + "TEST_SECRET"

    monkeypatch.setenv(key, "foreign-secret")
    write_env(root, {key: "local-secret"})

    assert agent(exchange)._read_env(key) == "local-secret"


@pytest.mark.parametrize(
    "exchange,prefix", SINGLE_KEY_TARGETS
)
def test_single_key_missing(
    root, monkeypatch, exchange, prefix
):
    key = prefix + "TEST_SECRET"

    monkeypatch.setenv(key, "foreign-secret")

    assert agent(exchange)._read_env(key) == ""


@pytest.mark.parametrize(
    "exchange,prefix,secret_suffix",
    [
        ("hyperliquid", "HYPERLIQUID_", "SECRET"),
        ("rise", "RISE_", "APISIGNERPRIVATE"),
    ],
)
def test_account_discovery_isolation(
    root, monkeypatch, exchange, prefix, secret_suffix
):
    wallet = "0x" + "1" * 40

    monkeypatch.setenv(
        prefix + "FOREIGN_WALLET", wallet
    )

    monkeypatch.setenv(
        prefix + "FOREIGN_" + secret_suffix,
        "synthetic-foreign-secret",
    )

    write_env(root, {
        prefix + "LOCAL_WALLET": wallet,
        prefix + "LOCAL_" + secret_suffix:
            "synthetic-local-secret",
    })

    accounts = agent(exchange)._discover_accounts()

    assert "LOCAL" in accounts
    assert "FOREIGN" not in accounts


@pytest.mark.parametrize(
    "exchange,prefix,secret_suffix",
    [
        ("hyperliquid", "HYPERLIQUID_", "SECRET"),
        ("rise", "RISE_", "APISIGNERPRIVATE"),
    ],
)
def test_incomplete_local_account_not_completed(
    root, monkeypatch, exchange, prefix, secret_suffix
):
    write_env(root, {
        prefix + "LOCAL_WALLET": "0x" + "1" * 40,
    })

    monkeypatch.setenv(
        prefix + "LOCAL_" + secret_suffix,
        "synthetic-foreign-secret",
    )

    assert "LOCAL" not in (
        agent(exchange)._discover_accounts()
    )
