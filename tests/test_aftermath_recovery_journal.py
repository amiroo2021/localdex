"""Offline Aftermath recovery journal integration tests."""

import json
import stat
import logging
from concurrent.futures import ThreadPoolExecutor

import pytest
import paths

from plugins.trade.agents import x_aftermath_agent as agent


@pytest.fixture(autouse=True)
def root(tmp_path, monkeypatch):
    installation = tmp_path / "PortableDex"
    installation.mkdir()

    monkeypatch.setattr(
        paths, "installation_root", lambda: installation
    )

    return installation


def event(execution_id="test-execution", **extra):
    return {
        "operation": "ladder_journal",
        "execution_id": execution_id,
        "transaction_digest": "SyntheticDigest123",
        "status": "UNKNOWN",
        **extra,
    }


def journal():
    return agent._aftermath_write_log_path()


def append(**extra):
    agent._append_aftermath_write_log(event(**extra))


def test_dynamic_journal_path(root):
    assert journal() == (
        root / "journals/aftermath"
        / "aftermath-write-diagnostics.jsonl"
    )


def test_missing_journal(root):
    assert agent._aftermath_ladder_load_journal(
        "missing"
    ) == []

    assert not (root / "journals").exists()


def test_append_and_recover():
    append()

    records = agent._aftermath_ladder_load_journal(
        "test-execution"
    )

    assert len(records) == 1
    assert records[0]["execution_id"] == "test-execution"
    assert records[0]["transaction_digest"] == (
        "SyntheticDigest123"
    )
    assert records[0]["status"] == "UNKNOWN"
    assert records[0]["utc_timestamp"]


def test_multiple_events_preserved():
    append(sequence=1)
    append(sequence=2)
    append(sequence=3)

    records = agent._aftermath_ladder_load_journal(
        "test-execution"
    )

    assert [r["sequence"] for r in records] == [1, 2, 3]


def test_execution_isolation():
    append(execution_id="first")
    append(execution_id="second")

    records = agent._aftermath_ladder_load_journal(
        "first"
    )

    assert len(records) == 1
    assert records[0]["execution_id"] == "first"


def test_exact_execution_match():
    append(execution_id="test")
    append(execution_id="test-extra")

    records = agent._aftermath_ladder_load_journal(
        "test"
    )

    assert len(records) == 1
    assert records[0]["execution_id"] == "test"


def test_operation_filter():
    append()
    append(operation="diagnostic_only")

    records = agent._aftermath_ladder_load_journal(
        "test-execution"
    )

    assert len(records) == 1
    assert records[0]["operation"] == "ladder_journal"


def test_legacy_ladder_id():
    agent._append_aftermath_write_log({
        "operation": "ladder_journal",
        "ladder_id": "legacy-execution",
        "status": "UNKNOWN",
    })

    records = agent._aftermath_ladder_load_journal(
        "legacy-execution"
    )

    assert len(records) == 1
    assert records[0]["ladder_id"] == "legacy-execution"


def test_timestamp_sorting():
    records = [
        event(utc_timestamp="2026-12-13T12:00:02+00:00"),
        event(utc_timestamp="2026-12-13T12:00:01+00:00"),
    ]

    paths.atomic_write_text(
        journal(),
        "".join(json.dumps(r) + "\n" for r in records),
    )

    loaded = agent._aftermath_ladder_load_journal(
        "test-execution"
    )

    assert loaded == list(reversed(records))


def test_malformed_lines_skipped():
    append(sequence=1)

    paths.secure_append_text(
        journal(),
        "invalid JSON test-execution\n"
        '["test-execution"]\n'
        '{"execution_id":"test-execution"\n',
    )

    append(sequence=2)

    records = agent._aftermath_ladder_load_journal(
        "test-execution"
    )

    assert [r["sequence"] for r in records] == [1, 2]


def test_private_permissions():
    append()

    assert stat.S_IMODE(
        journal().stat().st_mode
    ) == 0o600

    assert stat.S_IMODE(
        journal().parent.stat().st_mode
    ) == 0o700

    assert stat.S_IMODE(
        journal().parent.parent.stat().st_mode
    ) == 0o700


@pytest.mark.parametrize("key", [
    "private_key",
    "privateKey",
    "privatekey",
    "secret_key",
    "secretKey",
    "signature",
    "signatures",
    "transactionBytes",
    "transaction_bytes",
    "transaction_bytes_b64",
    "signingDigest",
    "signing_digest",
    "sponsorSignature",
    "sponsor_signature",
    "signed_transaction",
    "signedTransaction",
    "txKind",
    "tx_kind",
    "bytes",
])
def test_sensitive_fields_redacted(key):
    secret = "SYNTHETIC_SECRET_DO_NOT_PERSIST"

    append(**{key: secret})

    raw = journal().read_text()

    assert secret not in raw

    stored = json.loads(raw)

    assert stored[key].startswith("[REDACTED:")
    assert stored["transaction_digest"] == (
        "SyntheticDigest123"
    )


def test_nested_redaction():
    secret = "SYNTHETIC_NESTED_SECRET"

    append(details={
        "children": [
            {"signature": secret},
            {"transaction_bytes": secret},
            {"transaction_digest": "PublicDigest"},
        ],
    })

    raw = journal().read_text()

    assert secret not in raw
    assert "PublicDigest" in raw


def test_empty_sensitive_fields_preserved():
    append(signature=None, private_key="")

    stored = json.loads(journal().read_text())

    assert stored["signature"] is None
    assert stored["private_key"] == ""


def test_input_not_mutated():
    original = event(signature="synthetic")

    agent._append_aftermath_write_log(original)

    assert original["signature"] == "synthetic"
    assert "utc_timestamp" not in original


def test_unicode():
    append(message="آزمایش 交易")

    records = agent._aftermath_ladder_load_journal(
        "test-execution"
    )

    assert records[0]["message"] == "آزمایش 交易"


def test_symlink_journal_rejected(root, caplog):
    external = root.parent / "foreign.jsonl"

    original = json.dumps(event()) + "\n"
    external.write_text(original)

    target = journal()
    paths.private_directory(target.parent)
    target.symlink_to(external)

    with caplog.at_level(logging.WARNING):
        append()

    assert external.read_text() == original

    assert agent._aftermath_ladder_load_journal(
        "test-execution"
    ) == []

    assert "recovery journal append failed" in caplog.text


def test_symlink_directory_rejected(root, caplog):
    external = root.parent / "foreign"
    external.mkdir()

    journals = root / "journals"
    journals.mkdir()

    (journals / "aftermath").symlink_to(
        external, target_is_directory=True
    )

    with caplog.at_level(logging.WARNING):
        append()

    assert not list(external.iterdir())

    assert agent._aftermath_ladder_load_journal(
        "test-execution"
    ) == []


def test_append_failure_warning(monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise OSError("SYNTHETIC_SECRET_ERROR")

    monkeypatch.setattr(
        agent, "secure_append_text", fail
    )

    with caplog.at_level(logging.WARNING):
        append()

    assert "recovery journal append failed" in caplog.text
    assert "SYNTHETIC_SECRET_ERROR" not in caplog.text


def test_independent_installations(root, monkeypatch):
    append(sequence=1)

    first = journal()

    second = root.parent / "AnotherDex"
    second.mkdir()

    monkeypatch.setattr(
        paths, "installation_root", lambda: second
    )

    assert agent._aftermath_ladder_load_journal(
        "test-execution"
    ) == []

    append(sequence=2)

    records = agent._aftermath_ladder_load_journal(
        "test-execution"
    )

    assert records[0]["sequence"] == 2

    assert json.loads(first.read_text())["sequence"] == 1


def test_environment_cannot_redirect(root, monkeypatch):
    external = root.parent / "foreign"

    monkeypatch.setenv(
        "HERMES_HOME", str(external)
    )

    append()

    assert journal().is_relative_to(root)
    assert not external.exists()


def test_concurrent_recovery_events():
    def write(index):
        append(sequence=index)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(100)))

    records = agent._aftermath_ladder_load_journal(
        "test-execution"
    )

    assert len(records) == 100

    assert {
        record["sequence"] for record in records
    } == set(range(100))


@pytest.mark.parametrize("execution_id", ["", None, " "])
def test_empty_execution_lookup(execution_id):
    append()

    assert agent._aftermath_ladder_load_journal(
        execution_id
    ) == []
