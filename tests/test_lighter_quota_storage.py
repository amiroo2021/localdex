"""Offline tests for installation-local Lighter quota storage."""

import json
import os
import stat

import pytest
import paths

from plugins.trade.agents import x_lighter_agent as lighter


BOOT = "11111111-1111-4111-8111-111111111111"
OLD_BOOT = "22222222-2222-4222-8222-222222222222"

Unavailable = lighter._LighterQuotaLedgerUnavailable


@pytest.fixture
def root(tmp_path, monkeypatch):
    directory = tmp_path / "PortableDex"
    directory.mkdir()

    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: directory,
    )

    monkeypatch.setattr(
        lighter,
        "_lighter_boot_id",
        lambda: BOOT,
    )

    return directory


@pytest.fixture
def ledger(root):
    return lighter._LighterQuotaLedger(
        "0x1234567890abcdef"
    )


def store(ledger, records, boot=BOOT):
    paths.atomic_write_text(
        ledger.path,
        json.dumps({
            "version": 1,
            "boot_id": boot,
            "records": records,
        }),
    )


def test_installation_local_paths(root, ledger):
    assert ledger.directory == (
        root / "data" / "lighter" / "quota"
    )
    assert ledger.path.parent == ledger.directory
    assert ledger.lock_path.parent == ledger.directory


def test_external_override_ignored(root, monkeypatch):
    monkeypatch.setenv(
        "LIGHTER_QUOTA_LEDGER_DIR",
        "/tmp/foreign-quota",
    )

    ledger = lighter._LighterQuotaLedger("0xabc")

    assert ledger.directory == (
        root / "data" / "lighter" / "quota"
    )


def test_missing_ledger(ledger):
    assert ledger._read() == []
    assert not ledger.path.exists()


def test_reserve_and_persist(ledger):
    assert ledger.reserve(
        10,
        remaining_hint=100,
        ceiling=30,
    ) == 10

    assert ledger.used_in_window() == 10

    data = json.loads(ledger.path.read_text())

    assert data["version"] == 1
    assert data["boot_id"] == BOOT
    assert data["records"][0][1] == 10


def test_private_permissions(ledger):
    ledger.reserve(10, ceiling=30)

    assert stat.S_IMODE(
        ledger.path.stat().st_mode
    ) == 0o600

    assert stat.S_IMODE(
        ledger.lock_path.stat().st_mode
    ) == 0o600

    assert stat.S_IMODE(
        ledger.directory.stat().st_mode
    ) == 0o700


def test_multiple_instances_share_ledger(ledger):
    ledger.reserve(20, ceiling=30)

    second = lighter._LighterQuotaLedger(
        ledger.l1_address
    )

    assert second.used_in_window() == 20

    with pytest.raises(Unavailable):
        second.reserve(11, ceiling=30)

    assert second.reserve(10, ceiling=30) == 10
    assert ledger.used_in_window() == 30


def test_different_addresses_independent(ledger):
    ledger.reserve(30, ceiling=30)

    second = lighter._LighterQuotaLedger("0xdef")

    assert second.reserve(30, ceiling=30) == 30
    assert ledger.used_in_window() == 30


def test_address_case_normalized(ledger):
    second = lighter._LighterQuotaLedger(
        ledger.l1_address.upper()
    )

    assert second.path == ledger.path
    assert second.lock_path == ledger.lock_path


def test_ceiling_enforced(ledger):
    ledger.reserve(25, ceiling=30)

    with pytest.raises(Unavailable):
        ledger.reserve(6, ceiling=30)

    assert ledger.used_in_window() == 25


def test_remaining_hint_enforced(ledger):
    with pytest.raises(Unavailable):
        ledger.reserve(
            10,
            remaining_hint=5,
            ceiling=30,
        )


def test_exhausted_hint(ledger):
    with pytest.raises(Unavailable):
        ledger.reserve(
            1,
            remaining_hint=0,
            ceiling=30,
        )


def test_release_partial(ledger):
    ledger.reserve(20, ceiling=30)
    ledger.release(7)

    assert ledger.used_in_window() == 13


def test_release_all(ledger):
    ledger.reserve(20, ceiling=30)
    ledger.release(20)

    assert ledger.used_in_window() == 0


def test_release_cannot_make_negative(ledger):
    ledger.reserve(5, ceiling=30)
    ledger.release(100)

    assert ledger.used_in_window() == 0


@pytest.mark.parametrize("amount", [0, -1])
def test_nonpositive_reservation(ledger, amount):
    assert ledger.reserve(amount) == 0
    assert not ledger.path.exists()


def test_expired_records_pruned(ledger, monkeypatch):
    monkeypatch.setattr(
        lighter.time,
        "monotonic",
        lambda: 1000.0,
    )

    store(ledger, [
        [900.0, 20],
        [990.0, 5],
    ])

    assert ledger.used_in_window() == 5

    assert ledger.reserve(
        25,
        ceiling=30,
    ) == 25

    assert ledger.used_in_window() == 30


def test_previous_boot_early_recovery(ledger, monkeypatch):
    store(ledger, [[1000.0, 30]], OLD_BOOT)

    monkeypatch.setattr(
        lighter.time,
        "monotonic",
        lambda: 10.0,
    )

    with pytest.raises(Unavailable):
        ledger.reserve(10, ceiling=30)

    assert json.loads(
        ledger.path.read_text()
    )["boot_id"] == OLD_BOOT


def test_previous_boot_expired_recovery(ledger, monkeypatch):
    store(ledger, [[1000.0, 30]], OLD_BOOT)

    monkeypatch.setattr(
        lighter.time,
        "monotonic",
        lambda: 61.0,
    )

    assert ledger.reserve(
        10,
        ceiling=30,
    ) == 10

    data = json.loads(ledger.path.read_text())

    assert data["boot_id"] == BOOT
    assert data["records"] == [[61.0, 10]]


@pytest.mark.parametrize("payload", [
    "",
    "{broken",
    "[]",
    "null",
    "{}",
    '{"version": 2, "records": []}',
])
def test_invalid_ledger(ledger, payload):
    paths.atomic_write_text(
        ledger.path,
        payload,
    )

    with pytest.raises(Unavailable):
        ledger.reserve(10, ceiling=30)


@pytest.mark.parametrize("record", [
    [],
    [1],
    [1, 2, 3],
    ["invalid", 10],
    [-1, 10],
    [float("nan"), 10],
    [float("inf"), 10],
    [True, 10],
    [1, -10],
    [1, 0],
    [1, 1.5],
    [1, True],
    [1, "10"],
])
def test_invalid_record(ledger, record):
    store(ledger, [record])

    with pytest.raises(Unavailable):
        ledger.reserve(10, ceiling=30)


def test_invalid_boot_identifier(ledger):
    store(ledger, [], "invalid")

    with pytest.raises(Unavailable):
        ledger.reserve(10, ceiling=30)


def test_future_timestamp(ledger, monkeypatch):
    monkeypatch.setattr(
        lighter.time,
        "monotonic",
        lambda: 1000.0,
    )

    store(ledger, [[1001.0, 10]])

    with pytest.raises(Unavailable):
        ledger.reserve(10, ceiling=30)


def test_read_failure(ledger, monkeypatch):
    def fail(path):
        raise PermissionError("synthetic read failure")

    monkeypatch.setattr(
        lighter,
        "read_private_text",
        fail,
    )

    with pytest.raises(Unavailable):
        ledger.reserve(10, ceiling=30)


def test_write_failure_preserves_record(ledger, monkeypatch):
    ledger.reserve(10, ceiling=30)

    before = ledger.path.read_bytes()

    def fail(path, content):
        raise OSError("synthetic write failure")

    monkeypatch.setattr(
        lighter,
        "atomic_write_text",
        fail,
    )

    with pytest.raises(Unavailable):
        ledger.reserve(10, ceiling=30)

    assert ledger.path.read_bytes() == before


def test_lock_failure(ledger, monkeypatch):
    def fail(path):
        raise PermissionError("synthetic lock failure")

    monkeypatch.setattr(
        lighter,
        "open_private_lock",
        fail,
    )

    with pytest.raises(Unavailable):
        ledger.reserve(10, ceiling=30)

    assert not ledger.path.exists()


def test_symlink_ledger_rejected(root, ledger):
    original = root / "original.json"
    original.write_text("unchanged")

    paths.private_directory(ledger.directory)
    ledger.path.symlink_to(original)

    with pytest.raises(Unavailable):
        ledger.reserve(10, ceiling=30)

    assert original.read_text() == "unchanged"


def test_hardlink_ledger_rejected(root, ledger):
    original = root / "original.json"
    original.write_text("unchanged")

    paths.private_directory(ledger.directory)
    os.link(original, ledger.path)

    with pytest.raises(Unavailable):
        ledger.reserve(10, ceiling=30)

    assert original.read_text() == "unchanged"


def test_independent_installations(root, ledger, monkeypatch):
    ledger.reserve(30, ceiling=30)

    second_root = root.parent / "AnotherDex"
    second_root.mkdir()

    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: second_root,
    )

    second = lighter._LighterQuotaLedger(
        ledger.l1_address
    )

    assert second.used_in_window() == 0
    assert second.reserve(30, ceiling=30) == 30
    assert second.path != ledger.path
