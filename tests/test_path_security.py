"""Installation-relative filesystem security tests."""

import pytest
import paths


@pytest.fixture
def root(tmp_path, monkeypatch):
    installation = tmp_path / "PortableDex"
    installation.mkdir()

    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: installation,
    )

    return installation


@pytest.mark.parametrize("value", [
    "",
    ".",
    "..",
    "../foreign",
    "../../foreign",
    "/etc/passwd",
    "account/subdir",
    "account\\subdir",
    "account\x00",
    "account\n",
    "account name",
    "a" * 256,
    None,
    123,
])
def test_invalid_component(value):
    with pytest.raises(
        ValueError,
        match="INVALID_PATH_COMPONENT",
    ):
        paths.safe_component(value)


@pytest.mark.parametrize("value", [
    "bitget",
    "metamask",
    "account-01",
    "account_02",
    "account.test",
    ".env",
    "ABC123.json",
    "a" * 255,
])
def test_valid_component(value):
    assert paths.safe_component(value) == value


@pytest.mark.parametrize("directory", [
    "journals",
    "cache",
    "data",
    "logs",
])
def test_storage_directory_symlink(root, directory):
    external = root.parent / "external"
    external.mkdir()

    (root / directory).symlink_to(
        external,
        target_is_directory=True,
    )

    with pytest.raises(
        ValueError,
        match="SYMLINK_PATH_REJECTED",
    ):
        paths.checked_path(directory)


def test_env_symlink(root):
    external = root.parent / "foreign.env"
    external.write_text("SYNTHETIC=true")

    (root / ".env").symlink_to(external)

    with pytest.raises(
        ValueError,
        match="SYMLINK_PATH_REJECTED",
    ):
        paths.env_file()


def test_dangling_symlink(root):
    (root / ".env").symlink_to(
        root.parent / "missing.env"
    )

    with pytest.raises(
        ValueError,
        match="SYMLINK_PATH_REJECTED",
    ):
        paths.env_file()


def test_internal_symlink_also_rejected(root):
    target = root / "other.env"
    target.write_text("SYNTHETIC=true")

    (root / ".env").symlink_to(target)

    with pytest.raises(
        ValueError,
        match="SYMLINK_PATH_REJECTED",
    ):
        paths.env_file()


def test_exchange_directory_symlink(root):
    journals = root / "journals"
    journals.mkdir()

    external = root.parent / "foreign"
    external.mkdir()

    (journals / "azverse").symlink_to(
        external,
        target_is_directory=True,
    )

    with pytest.raises(
        ValueError,
        match="SYMLINK_PATH_REJECTED",
    ):
        paths.journal_dir("azverse")


def test_nested_account_symlink(root):
    base = paths.journal_dir("hyperliquid_spot")
    base.mkdir(parents=True)

    external = root.parent / "foreign"
    external.mkdir()

    (base / "bitget").symlink_to(
        external,
        target_is_directory=True,
    )

    with pytest.raises(
        ValueError,
        match="SYMLINK_PATH_REJECTED",
    ):
        paths.journal_path(
            "hyperliquid_spot",
            "bitget",
            "execution.json",
        )


def test_journal_file_symlink(root):
    base = paths.journal_dir("azverse")
    base.mkdir(parents=True)

    external = root.parent / "foreign.json"
    external.write_text("{}")

    (base / "execution.json").symlink_to(external)

    with pytest.raises(
        ValueError,
        match="SYMLINK_PATH_REJECTED",
    ):
        paths.journal_path(
            "azverse",
            "execution.json",
        )


@pytest.mark.parametrize("component", [
    ".",
    "..",
    "../foreign",
    "/tmp/foreign",
    "account/foreign",
])
def test_nested_traversal_rejected(root, component):
    with pytest.raises(ValueError):
        paths.journal_path(
            "aftermath",
            "signed-tx",
            component,
            "digest.json",
        )


def test_valid_nested_journal(root):
    path = paths.journal_path(
        "aftermath",
        "signed-tx",
        "execution123",
        "digest123.json",
    )

    assert path == (
        root / "journals"
        / "aftermath"
        / "signed-tx"
        / "execution123"
        / "digest123.json"
    )


def test_validation_does_not_create_files(root):
    paths.env_file()
    paths.cache_dir()
    paths.logs_dir()
    paths.data_dir()
    paths.journal_path("azverse", "execution.json")

    assert not list(root.iterdir())


def test_environment_cannot_redirect_checked_path(
    root, monkeypatch
):
    monkeypatch.setenv(
        "HERMES_HOME",
        str(root.parent / "foreign"),
    )

    monkeypatch.setenv(
        "DEX_HOME",
        str(root.parent / "foreign"),
    )

    assert paths.env_file() == root / ".env"

    assert paths.journal_path(
        "azverse",
        "execution.json",
    ) == root / "journals/azverse/execution.json"
