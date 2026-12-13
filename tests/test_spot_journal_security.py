"""Offline security tests for both spot journal implementations."""

import json
import stat
from decimal import Decimal

import pytest
import paths

from plugins.trade.agents import x_hyperliquid_spot_agent as hl
from plugins.trade.agents import x_mexc_spot_agent as mexc


@pytest.fixture(params=[
    ("hyperliquid_spot", hl),
    ("mexc_spot", mexc),
])
def agent(request):
    return request.param


@pytest.fixture(autouse=True)
def root(tmp_path, monkeypatch):
    installation = tmp_path / "PortableDex"
    installation.mkdir()

    monkeypatch.setattr(
        paths, "installation_root", lambda: installation
    )

    return installation


def record(execution_id="test"):
    return {
        "execution_id": execution_id,
        "account": "TEST",
        "symbol": "BTC",
        "submission_state": "PARTIAL_UNKNOWN",
        "children": [
            {
                "client_order_id": "synthetic",
                "submission_classification": "UNKNOWN",
            }
        ],
    }


def persist(module, execution_id="test", account="TEST"):
    target = module._ladder_record_path(
        account, execution_id
    )

    module._ladder_persist_atomic(
        target, record(execution_id)
    )

    return target


def test_journal_roundtrip(agent, root):
    exchange, module = agent
    target = persist(module)

    assert target == (
        root / "journals" / exchange
        / "TEST" / "test.json"
    )

    assert module._ladder_load_record(
        "TEST", "test"
    ) == record()


def test_private_permissions(agent):
    _, module = agent
    target = persist(module)

    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    for directory in (
        target.parent,
        target.parent.parent,
        target.parent.parent.parent,
    ):
        assert stat.S_IMODE(
            directory.stat().st_mode
        ) == 0o700


def test_account_isolation(agent):
    _, module = agent

    persist(module, account="TEST")

    assert module._ladder_load_record(
        "OTHER", "test"
    ) is None


def test_exchange_isolation(root):
    persist(hl)

    assert mexc._ladder_load_record(
        "TEST", "test"
    ) is None


@pytest.mark.parametrize("account", [
    "",
    ".",
    "..",
    "../foreign",
    "/tmp/foreign",
    "account/subdir",
    "account\\subdir",
    "account name",
    "invalid\x00name",
])
def test_invalid_account(agent, account):
    _, module = agent

    with pytest.raises(ValueError):
        module._ladder_record_dir(account)


@pytest.mark.parametrize("execution_id", [
    "",
    ".",
    "..",
    "../foreign",
    "/tmp/foreign",
    "account/subdir",
    "account\\subdir",
    "invalid\x00name",
])
def test_invalid_execution_id(agent, execution_id):
    _, module = agent

    with pytest.raises(ValueError):
        module._ladder_record_path(
            "TEST", execution_id
        )


@pytest.mark.parametrize("account", [
    "TEST",
    "bitget",
    "metamask",
    "account_01",
    "account-01",
    "account.01",
])
def test_valid_account(agent, account):
    exchange, module = agent

    assert module._ladder_record_dir(account) == (
        paths.journal_path(exchange, account)
    )


def test_missing_record(agent, root):
    _, module = agent

    assert module._ladder_load_record(
        "TEST", "missing"
    ) is None

    assert not (root / "journals").exists()


def test_corrupt_record(agent):
    _, module = agent

    target = module._ladder_record_path(
        "TEST", "corrupt"
    )

    paths.atomic_write_text(target, "invalid JSON")

    assert module._ladder_load_record(
        "TEST", "corrupt"
    ) is None


def test_non_dictionary_record(agent):
    _, module = agent

    target = module._ladder_record_path(
        "TEST", "invalid"
    )

    paths.atomic_write_text(target, "[]")

    assert module._ladder_load_record(
        "TEST", "invalid"
    ) is None


def test_symlink_account_rejected(agent, root):
    exchange, module = agent

    external = root.parent / "foreign"
    external.mkdir()

    base = paths.private_directory(
        paths.journal_dir(exchange)
    )

    (base / "TEST").symlink_to(
        external, target_is_directory=True
    )

    with pytest.raises(ValueError):
        persist(module)

    assert not list(external.iterdir())


def test_symlink_record_rejected(agent, root):
    _, module = agent

    external = root.parent / "foreign.json"
    external.write_text('{"protected":true}')

    directory = paths.private_directory(
        module._ladder_record_dir("TEST")
    )

    (directory / "test.json").symlink_to(external)

    with pytest.raises(ValueError):
        module._ladder_load_record("TEST", "test")

    with pytest.raises(ValueError):
        persist(module)

    assert external.read_text() == '{"protected":true}'


def test_unresolved_recovery(agent):
    _, module = agent
    persist(module)

    records = module.list_unresolved_ladders("TEST")

    assert len(records) == 1
    assert records[0]["execution_id"] == "test"


def test_recovery_skips_symlinks(agent, root):
    _, module = agent
    target = persist(module)

    external = root.parent / "foreign.json"
    external.write_text(
        json.dumps(record("foreign"))
    )

    (target.parent / "foreign.json").symlink_to(
        external
    )

    records = module.list_unresolved_ladders("TEST")

    assert len(records) == 1
    assert records[0]["execution_id"] == "test"


def test_recovery_skips_invalid_entries(agent):
    _, module = agent
    target = persist(module)

    (target.parent / "directory.json").mkdir()

    (target.parent / "corrupt.json").write_text(
        "invalid JSON"
    )

    (target.parent / "array.json").write_text("[]")

    records = module.list_unresolved_ladders("TEST")

    assert len(records) == 1
    assert records[0]["execution_id"] == "test"


def test_recovery_missing_directory(agent, root):
    _, module = agent

    assert module.list_unresolved_ladders("TEST") == []
    assert not (root / "journals").exists()


@pytest.mark.parametrize("operation", [
    "replace",
    "fsync",
])
def test_failed_update_preserves_record(
    agent, monkeypatch, operation
):
    _, module = agent
    target = persist(module)

    original = target.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("Synthetic storage failure")

    monkeypatch.setattr(paths.os, operation, fail)

    with pytest.raises(OSError):
        module._ladder_persist_atomic(
            target, {"status": "modified"}
        )

    assert target.read_bytes() == original
    assert not list(
        target.parent.glob(".dex-write-*")
    )


def test_independent_installations(
    agent, root, monkeypatch
):
    _, module = agent

    persist(module)

    second = root.parent / "AnotherDex"
    second.mkdir()

    monkeypatch.setattr(
        paths, "installation_root", lambda: second
    )

    assert module._ladder_load_record(
        "TEST", "test"
    ) is None

    persist(module, execution_id="second")

    monkeypatch.setattr(
        paths, "installation_root", lambda: root
    )

    assert module._ladder_load_record(
        "TEST", "test"
    ) == record()

    assert module._ladder_load_record(
        "TEST", "second"
    ) is None


def test_hyperliquid_decimal_serialization():
    target = hl._ladder_record_path(
        "TEST", "decimal"
    )

    hl._ladder_persist_atomic(
        target, {"price": Decimal("123.4500")}
    )

    assert hl._ladder_load_record(
        "TEST", "decimal"
    ) == {"price": "123.45"}


def test_mexc_unicode_serialization():
    target = mexc._ladder_record_path(
        "TEST", "unicode"
    )

    payload = {"message": "交易 آزمایش"}

    mexc._ladder_persist_atomic(target, payload)

    assert payload["message"] in target.read_text()

    assert mexc._ladder_load_record(
        "TEST", "unicode"
    ) == payload
