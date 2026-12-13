"""Offline Lighter nonce and cross-process coordination tests."""

import os
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import paths

from plugins.trade.agents import x_lighter_agent as lighter


NonceUnavailable = lighter._LighterNonceLeaseUnavailable
QuotaUnavailable = lighter._LighterQuotaLedgerUnavailable

CREDS = {
    "chain": "ARBITRUM",
    "account_index": 12345,
}

KEY = 7


@pytest.fixture
def root(tmp_path, monkeypatch):
    directory = tmp_path / "PortableDex"
    directory.mkdir()

    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: directory,
    )

    return directory


def lease(credentials=None, key=KEY, timeout=0.15):
    return lighter._lighter_account_lease(
        credentials or CREDS,
        key,
        timeout_seconds=timeout,
    )


def run_child(root, code, *args):
    prefix = """
import sys
from pathlib import Path
import paths

root = Path(sys.argv[1])
paths.installation_root = lambda: root

from plugins.trade.agents import x_lighter_agent as lighter
"""

    return subprocess.run(
        [
            sys.executable,
            "-c",
            prefix + code,
            str(root),
            *map(str, args),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    ).stdout.strip()


def test_nonce_directory(root):
    assert lighter._lighter_nonce_directory() == (
        root / "data" / "lighter" / "nonce-leases"
    )


def test_nonce_external_override_ignored(root, monkeypatch):
    monkeypatch.setenv(
        "LIGHTER_NONCE_LEASE_DIR",
        "/tmp/foreign-nonce-leases",
    )

    assert lighter._lighter_nonce_directory() == (
        root / "data" / "lighter" / "nonce-leases"
    )


def test_nonce_lock_permissions(root):
    with lease():
        directory = lighter._lighter_nonce_directory()
        files = list(directory.glob("*.lock"))

        assert len(files) == 1
        assert stat.S_IMODE(
            files[0].stat().st_mode
        ) == 0o600

        assert stat.S_IMODE(
            directory.stat().st_mode
        ) == 0o700


def test_nonce_lock_filename(root):
    with lease():
        files = list(
            lighter._lighter_nonce_directory().glob("*.lock")
        )

        assert len(files) == 1
        assert files[0].name == "arbitrum_12345_7.lock"


def test_nonce_repeated_acquisition(root):
    with lease():
        target = next(
            lighter._lighter_nonce_directory().glob("*.lock")
        )
        inode = target.stat().st_ino

    with lease():
        assert target.stat().st_ino == inode


def test_nonce_released_after_exception(root):
    with pytest.raises(RuntimeError, match="synthetic"):
        with lease():
            raise RuntimeError("synthetic failure")

    with lease():
        pass


def test_nonce_same_key_thread_exclusion(root):
    results = []

    def contender():
        try:
            with lease():
                results.append("ACQUIRED")
        except NonceUnavailable:
            results.append("BLOCKED")

    with lease():
        thread = threading.Thread(target=contender)
        thread.start()
        thread.join(timeout=5)

        assert not thread.is_alive()
        assert results == ["BLOCKED"]

    with lease():
        pass


@pytest.mark.parametrize(
    "credentials,key",
    [
        (CREDS, 8),
        ({"chain": "ARBITRUM", "account_index": 12346}, 7),
        ({"chain": "ROBINHOOD", "account_index": 12345}, 7),
    ],
)
def test_independent_nonce_scopes(root, credentials, key):
    with lease():
        with lease(credentials, key):
            pass


def test_chain_case_normalization(root):
    lower = {
        "chain": "arbitrum",
        "account_index": 12345,
    }

    assert lighter._nonce_scope_key(
        lower, KEY
    ) == lighter._nonce_scope_key(
        CREDS, KEY
    )


def test_nonce_storage_failure(root, monkeypatch):
    def fail(path):
        raise PermissionError("synthetic failure")

    monkeypatch.setattr(
        lighter,
        "open_private_lock",
        fail,
    )

    with pytest.raises(NonceUnavailable):
        with lease():
            pytest.fail("Lease must not be acquired")


@pytest.mark.parametrize("kind", [
    "symlink",
    "hardlink",
    "fifo",
])
def test_unsafe_nonce_lock_rejected(root, kind):
    directory = paths.private_directory(
        lighter._lighter_nonce_directory()
    )

    target = directory / "arbitrum_12345_7.lock"
    original = root / "original"
    original.write_text("unchanged")

    if kind == "symlink":
        target.symlink_to(original)
    elif kind == "hardlink":
        os.link(original, target)
    else:
        os.mkfifo(target)

    with pytest.raises(NonceUnavailable):
        with lease():
            pytest.fail("Unsafe lock must not be acquired")

    assert original.read_text() == "unchanged"


CHILD_NONCE = """
credentials = {
    "chain": "ARBITRUM",
    "account_index": 12345,
}

try:
    with lighter._lighter_account_lease(
        credentials,
        int(sys.argv[2]),
        timeout_seconds=0.2,
    ):
        print("ACQUIRED")
except lighter._LighterNonceLeaseUnavailable:
    print("BLOCKED")
"""


def test_cross_process_nonce_exclusion(root):
    with lease():
        assert run_child(
            root, CHILD_NONCE, KEY
        ) == "BLOCKED"

    assert run_child(
        root, CHILD_NONCE, KEY
    ) == "ACQUIRED"


def test_cross_process_different_keys(root):
    with lease():
        assert run_child(
            root, CHILD_NONCE, KEY + 1
        ) == "ACQUIRED"


def test_cross_process_independent_installations(root):
    second = root.parent / "AnotherDex"
    second.mkdir()

    with lease():
        assert run_child(
            second, CHILD_NONCE, KEY
        ) == "ACQUIRED"


CHILD_QUOTA = """
ledger = lighter._LighterQuotaLedger("0xabc")

try:
    ledger.reserve(
        int(sys.argv[2]),
        remaining_hint=100,
        ceiling=30,
    )
    print("RESERVED")
except lighter._LighterQuotaLedgerUnavailable:
    print("BLOCKED")
"""


def test_cross_process_quota_accounting(root):
    ledger = lighter._LighterQuotaLedger("0xabc")
    ledger.reserve(20, ceiling=30)

    assert run_child(
        root, CHILD_QUOTA, 11
    ) == "BLOCKED"

    assert run_child(
        root, CHILD_QUOTA, 10
    ) == "RESERVED"

    assert ledger.used_in_window() == 30


def test_cross_process_quota_independent_installations(root):
    ledger = lighter._LighterQuotaLedger("0xabc")
    ledger.reserve(30, ceiling=30)

    second = root.parent / "AnotherDex"
    second.mkdir()

    assert run_child(
        second, CHILD_QUOTA, 30
    ) == "RESERVED"

    assert ledger.used_in_window() == 30


def test_simultaneous_quota_reservations(root):
    code = """
import time

deadline = float(sys.argv[2])

while time.monotonic() < deadline:
    time.sleep(0.005)

ledger = lighter._LighterQuotaLedger("0xabc")

try:
    ledger.reserve(20, ceiling=30)
    print("RESERVED")
except lighter._LighterQuotaLedgerUnavailable:
    print("BLOCKED")
"""

    prefix = """
import sys
from pathlib import Path
import paths

root = Path(sys.argv[1])
paths.installation_root = lambda: root

from plugins.trade.agents import x_lighter_agent as lighter
"""

    import time

    deadline = str(time.monotonic() + 2.0)

    processes = []

    try:
        for _ in range(2):
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    prefix + code,
                    str(root),
                    deadline,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            processes.append(process)

        results = []

        for process in processes:
            stdout, stderr = process.communicate(timeout=20)

            assert process.returncode == 0, stderr
            results.append(stdout.strip())

        assert sorted(results) == [
            "BLOCKED",
            "RESERVED",
        ]

        ledger = lighter._LighterQuotaLedger("0xabc")

        assert ledger.used_in_window() == 20

    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.communicate()


def test_quota_lock_timeout(root, monkeypatch):
    import fcntl

    ledger = lighter._LighterQuotaLedger("0xabc")

    monkeypatch.setattr(
        lighter,
        "LIGHTER_QUOTA_LEDGER_TIMEOUT_SECONDS",
        0.1,
    )

    fd = paths.open_private_lock(ledger.lock_path)

    try:
        fcntl.flock(fd, fcntl.LOCK_EX)

        with pytest.raises(QuotaUnavailable):
            ledger.reserve(10, ceiling=30)

        assert not ledger.path.exists()

    finally:
        os.close(fd)

    assert ledger.reserve(10, ceiling=30) == 10
