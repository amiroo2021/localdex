import importlib.util
import shutil
from pathlib import Path

import pytest
import paths


def load_relocated_module(root):
    root.mkdir(parents=True, exist_ok=True)
    target = root / "paths.py"
    shutil.copyfile(paths.__file__, target)

    spec = importlib.util.spec_from_file_location(
        "relocated_paths", target
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_actual_root():
    assert paths.installation_root() == (
        Path(paths.__file__).resolve().parent
    )


@pytest.mark.parametrize("name", [
    "localdex",
    "portabledex",
    "dextrade",
    "arbitrary-installation",
    "Trading Instance 01",
    "交易系统",
])
def test_relocated_installation(tmp_path, name):
    root = tmp_path / name
    module = load_relocated_module(root)

    assert module.installation_root() == root
    assert module.env_file() == root / ".env"
    assert module.config_dir() == root
    assert module.journals_dir() == root / "journals"
    assert module.cache_dir() == root / "cache"
    assert module.data_dir() == root / "data"
    assert module.logs_dir() == root / "logs"


def test_working_directory_independence(
    tmp_path, monkeypatch
):
    root = tmp_path / "installation"
    module = load_relocated_module(root)
    monkeypatch.chdir(tmp_path)
    assert module.env_file() == root / ".env"


@pytest.mark.parametrize("variable", [
    "HERMES_HOME",
    "HERMES_ROOT",
    "KAM_HOME",
    "KAM_ROOT",
    "DEX_HOME",
    "DEX_CONFIG_DIR",
    "DEX_ENV_FILE",
    "DEX_CACHE_DIR",
    "DEX_DATA_DIR",
    "DEX_STATE_DIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "HOME",
])
def test_environment_cannot_redirect(
    tmp_path, monkeypatch, variable
):
    root = tmp_path / "installation"
    module = load_relocated_module(root)

    monkeypatch.setenv(
        variable, str(tmp_path / "foreign")
    )

    assert module.env_file() == root / ".env"
    assert module.journals_dir() == root / "journals"
    assert module.cache_dir() == root / "cache"
    assert module.data_dir() == root / "data"
    assert module.logs_dir() == root / "logs"


def test_independent_installations(tmp_path):
    first = load_relocated_module(tmp_path / "first")
    second = load_relocated_module(tmp_path / "second")

    first.env_file().write_text("TEST_VALUE=first")
    second.env_file().write_text("TEST_VALUE=second")

    assert first.env_file().read_text() == (
        "TEST_VALUE=first"
    )
    assert second.env_file().read_text() == (
        "TEST_VALUE=second"
    )

    assert first.journal_dir("azverse") != (
        second.journal_dir("azverse")
    )


def test_no_external_env_fallback(tmp_path):
    module = load_relocated_module(
        tmp_path / "installation"
    )

    (tmp_path / ".env").write_text("TEST_VALUE=foreign")

    assert not module.env_file().exists()


def test_resolution_creates_no_directories(tmp_path):
    root = tmp_path / "installation"
    module = load_relocated_module(root)

    module.env_file()
    module.journal_dir("azverse")
    module.cache_dir()
    module.data_dir()
    module.logs_dir()

    assert not (root / ".env").exists()
    assert not (root / "journals").exists()
    assert not (root / "cache").exists()
    assert not (root / "data").exists()
    assert not (root / "logs").exists()


@pytest.mark.parametrize("exchange", [
    "azverse",
    "aftermath",
    "hyperliquid",
    "hyperliquid_spot",
    "mexc_spot",
    "mt5",
])
def test_exchange_journal_path(tmp_path, exchange):
    root = tmp_path / "installation"
    module = load_relocated_module(root)

    assert module.journal_dir(exchange) == (
        root / "journals" / exchange
    )


@pytest.mark.parametrize("exchange", [
    "",
    ".",
    "..",
    "../foreign",
    "/root",
    "exchange/subdir",
    "exchange\\subdir",
    "exchange name",
    "AZVERSE",
    None,
    123,
])
def test_invalid_exchange_directory(exchange):
    with pytest.raises(
        ValueError, match="INVALID_EXCHANGE_DIRECTORY"
    ):
        paths.journal_dir(exchange)
