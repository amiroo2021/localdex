"""Offline Aftermath signed-transaction storage tests."""

import json
import stat
from datetime import datetime

import pytest
import paths

from plugins.trade.agents import (
    _aftermath_sui_transport as transport,
)


@pytest.fixture(autouse=True)
def root(tmp_path, monkeypatch):
    installation = tmp_path / "PortableDex"
    installation.mkdir()

    monkeypatch.setattr(
        paths, "installation_root", lambda: installation
    )

    return installation


def artifact(execution_id="test-execution", digest="TestDigest123"):
    return {
        "execution_id": execution_id,
        "transaction_digest": digest,
        "signing_digest": "SyntheticSigningDigest",
        "transaction_bytes": "dGVzdA==",
        "signatures": ["synthetic-signature"],
        "transport": "sui_direct",
        "child_indices": [0, 1],
        "client_order_ids": ["test-0", "test-1"],
    }


def test_roundtrip(root):
    original = artifact()

    target = transport.persist_signed_transaction(
        original
    )

    assert target == (
        root / "journals/aftermath/signed-tx"
        / "test-execution/TestDigest123.json"
    )

    stored = transport.load_signed_transaction(
        "test-execution", "TestDigest123"
    )

    assert stored is not None

    timestamp = stored.pop("utc_timestamp")
    assert datetime.fromisoformat(timestamp).tzinfo is not None
    assert stored == original
    assert "utc_timestamp" not in original


def test_private_permissions():
    target = transport.persist_signed_transaction(
        artifact()
    )

    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    for directory in (
        target.parent,
        target.parent.parent,
        target.parent.parent.parent,
        target.parent.parent.parent.parent,
    ):
        assert stat.S_IMODE(
            directory.stat().st_mode
        ) == 0o700


def test_signed_tx_directory(root):
    directory = transport.signed_tx_dir()

    assert directory == (
        root / "journals/aftermath/signed-tx"
    )

    assert directory.is_dir()


@pytest.mark.parametrize("execution_id", [
    ".",
    "..",
    "../foreign",
    "../../foreign",
    "/tmp/foreign",
    "account/subdir",
    "account\\subdir",
    "invalid\x00name",
])
def test_invalid_execution_id_write(root, execution_id):
    with pytest.raises(ValueError):
        transport.persist_signed_transaction(
            artifact(execution_id=execution_id)
        )

    assert not list(root.rglob("*.json"))


@pytest.mark.parametrize("execution_id", [
    "",
    ".",
    "..",
    "../foreign",
    "/tmp/foreign",
    "account/subdir",
])
def test_invalid_execution_id_read(execution_id):
    with pytest.raises(ValueError):
        transport.load_signed_transaction(
            execution_id, "TestDigest123"
        )


@pytest.mark.parametrize("digest", [
    "",
    ".",
    "..",
    "../foreign",
    "/tmp/foreign",
    "digest/subdir",
    "digest\\subdir",
    "invalid\x00name",
])
def test_invalid_digest_write(root, digest):
    with pytest.raises(ValueError):
        transport.persist_signed_transaction(
            artifact(digest=digest)
        )

    assert not list(root.rglob("*.json"))


@pytest.mark.parametrize("digest", [
    "",
    ".",
    "..",
    "../foreign",
    "/tmp/foreign",
    "digest/subdir",
])
def test_invalid_digest_read(digest):
    with pytest.raises(ValueError):
        transport.load_signed_transaction(
            "test-execution", digest
        )


def test_missing_digest():
    payload = artifact()
    payload.pop("transaction_digest")

    with pytest.raises(ValueError):
        transport.persist_signed_transaction(payload)


@pytest.mark.parametrize("execution_id", [
    None,
    "",
    " ",
])
def test_unscoped_fallback(root, execution_id):
    target = transport.persist_signed_transaction(
        artifact(execution_id=execution_id)
    )

    assert target.parent.name == "unscoped"

    assert transport.load_signed_transaction(
        "unscoped", "TestDigest123"
    ) is not None


def test_missing_record_no_directory_creation(root):
    assert transport.load_signed_transaction(
        "missing", "MissingDigest"
    ) is None

    assert not (root / "journals").exists()


def test_execution_isolation():
    transport.persist_signed_transaction(artifact())

    assert transport.load_signed_transaction(
        "other-execution", "TestDigest123"
    ) is None


def test_digest_isolation():
    transport.persist_signed_transaction(artifact())

    assert transport.load_signed_transaction(
        "test-execution", "OtherDigest"
    ) is None


@pytest.mark.parametrize("content", [
    "invalid JSON",
    "[]",
    "null",
    '"string"',
])
def test_invalid_record(content):
    target = transport._signed_transaction_path(
        "test-execution", "TestDigest123"
    )

    paths.atomic_write_text(target, content)

    assert transport.load_signed_transaction(
        "test-execution", "TestDigest123"
    ) is None


def test_symlink_directory_rejected(root):
    external = root.parent / "foreign"
    external.mkdir()

    directory = transport.signed_tx_dir()

    (directory / "test-execution").symlink_to(
        external, target_is_directory=True
    )

    with pytest.raises(ValueError):
        transport.persist_signed_transaction(artifact())

    with pytest.raises(ValueError):
        transport.load_signed_transaction(
            "test-execution", "TestDigest123"
        )

    assert not list(external.iterdir())


def test_symlink_file_rejected(root):
    external = root.parent / "foreign.json"
    external.write_text('{"protected":true}')

    target = transport._signed_transaction_path(
        "test-execution", "TestDigest123"
    )

    paths.private_directory(target.parent)
    target.symlink_to(external)

    with pytest.raises(ValueError):
        transport.persist_signed_transaction(artifact())

    with pytest.raises(ValueError):
        transport.load_signed_transaction(
            "test-execution", "TestDigest123"
        )

    assert external.read_text() == '{"protected":true}'


@pytest.mark.parametrize("operation", [
    "replace",
    "fsync",
])
def test_failed_update_preserves_artifact(
    monkeypatch, operation
):
    target = transport.persist_signed_transaction(
        artifact()
    )

    original = target.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("Synthetic storage failure")

    monkeypatch.setattr(paths.os, operation, fail)

    modified = artifact()
    modified["signatures"] = ["different-signature"]

    with pytest.raises(OSError):
        transport.persist_signed_transaction(modified)

    assert target.read_bytes() == original
    assert not list(
        target.parent.glob(".dex-write-*")
    )


def test_successful_update():
    target = transport.persist_signed_transaction(
        artifact()
    )

    modified = artifact()
    modified["status"] = "updated"

    assert transport.persist_signed_transaction(
        modified
    ) == target

    assert transport.load_signed_transaction(
        "test-execution", "TestDigest123"
    )["status"] == "updated"

    assert not list(
        target.parent.glob(".dex-write-*")
    )


def test_independent_installations(root, monkeypatch):
    transport.persist_signed_transaction(artifact())

    second = root.parent / "AnotherDex"
    second.mkdir()

    monkeypatch.setattr(
        paths, "installation_root", lambda: second
    )

    assert transport.load_signed_transaction(
        "test-execution", "TestDigest123"
    ) is None

    transport.persist_signed_transaction(
        artifact(digest="SecondDigest")
    )

    monkeypatch.setattr(
        paths, "installation_root", lambda: root
    )

    assert transport.load_signed_transaction(
        "test-execution", "TestDigest123"
    ) is not None

    assert transport.load_signed_transaction(
        "test-execution", "SecondDigest"
    ) is None


def test_legacy_environment_cannot_redirect(
    root, monkeypatch
):
    external = root.parent / "foreign"

    monkeypatch.setenv(
        "HERMES_HOME", str(external)
    )

    monkeypatch.setenv(
        "AFTERMATH_SIGNED_TX_DIR", str(external)
    )

    target = transport.persist_signed_transaction(
        artifact()
    )

    assert target.is_relative_to(root)
    assert not external.exists()


def test_public_fields_exclude_signed_payload():
    payload = artifact()

    public = transport.artifact_public_fields(
        payload
    )

    assert "transaction_bytes" not in public
    assert "signatures" not in public
    assert public["transaction_bytes_len"] == 4
    assert public["signatures_count"] == 1

    serialized = json.dumps(public)

    assert "synthetic-signature" not in serialized
    assert "dGVzdA==" not in serialized
