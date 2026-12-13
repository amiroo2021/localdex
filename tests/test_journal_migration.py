"""Offline tests for portable journal migration."""

from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pytest


SOURCE = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "migrate_journals.py"
)

RECORDS = [
    (
        "azverse_journal/execution.json",
        "journals/azverse/execution.json",
    ),
    (
        "cache/tradespot/hyperliquid-spot/test/execution.json",
        "journals/hyperliquid_spot/test/execution.json",
    ),
    (
        "cache/tradespot/mexc-spot/test/execution.json",
        "journals/mexc_spot/test/execution.json",
    ),
    (
        "cache/aftermath/signed-tx/test/digest.json",
        "journals/aftermath/signed-tx/test/digest.json",
    ),
    (
        "cache/aftermath/aftermath-write-diagnostics.jsonl",
        "journals/aftermath/aftermath-write-diagnostics.jsonl",
    ),
]

PAYLOAD = b'{"synthetic":true,"execution_id":"test"}\n'


def installation(tmp_path, name="PortableDex"):
    root = tmp_path / name
    script = root / "scripts" / SOURCE.name

    script.parent.mkdir(parents=True)
    shutil.copyfile(SOURCE, script)

    return root


def write_record(root, relative, content=PAYLOAD):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def run_migration(root, *args):
    return subprocess.run(
        [
            sys.executable,
            str(root / "scripts" / SOURCE.name),
            *args,
        ],
        cwd=root.parent,
        capture_output=True,
        text=True,
        timeout=15,
    )


@pytest.mark.parametrize("name", [
    "localdex",
    "portabledex",
    "dextrade",
    "Trading Instance 01",
    "交易系统",
])
def test_portable_installation(tmp_path, name):
    root = installation(tmp_path, name)
    old, new = RECORDS[0]

    write_record(root, old)

    result = run_migration(root, "--apply")

    assert result.returncode == 0, result.stderr
    assert (root / new).read_bytes() == PAYLOAD
    assert (root / old).read_bytes() == PAYLOAD


@pytest.mark.parametrize("old,new", RECORDS)
def test_read_only_inventory(tmp_path, old, new):
    root = installation(tmp_path)
    write_record(root, old)

    result = run_migration(root)

    assert result.returncode == 0, result.stderr
    assert "COPY_REQUIRED" in result.stdout
    assert "No records modified." in result.stdout
    assert not (root / new).exists()
    assert not (root / "journals").exists()
    assert (root / old).read_bytes() == PAYLOAD


@pytest.mark.parametrize("old,new", RECORDS)
def test_verified_copy(tmp_path, old, new):
    root = installation(tmp_path)
    write_record(root, old)

    result = run_migration(root, "--apply")

    assert result.returncode == 0, result.stderr
    assert (root / new).read_bytes() == PAYLOAD
    assert (root / old).read_bytes() == PAYLOAD

    mode = stat.S_IMODE((root / new).stat().st_mode)
    assert mode == 0o600


@pytest.mark.parametrize("old,new", RECORDS)
def test_repeat_migration(tmp_path, old, new):
    root = installation(tmp_path)
    write_record(root, old)

    first = run_migration(root, "--apply")
    assert first.returncode == 0, first.stderr

    second = run_migration(root, "--apply")

    assert second.returncode == 0, second.stderr
    assert "ALREADY_PRESENT" in second.stdout
    assert "Records copied: 0" in second.stdout
    assert (root / new).read_bytes() == PAYLOAD


@pytest.mark.parametrize("old,new", RECORDS)
def test_conflicting_destination(tmp_path, old, new):
    root = installation(tmp_path)

    write_record(root, old)
    write_record(root, new, b"existing record")

    result = run_migration(root, "--apply")

    assert result.returncode != 0
    assert "Destination conflict" in result.stderr
    assert (root / old).read_bytes() == PAYLOAD
    assert (root / new).read_bytes() == b"existing record"


def test_all_mappings(tmp_path):
    root = installation(tmp_path)

    for old, new in RECORDS:
        write_record(root, old)

    result = run_migration(root, "--apply")

    assert result.returncode == 0, result.stderr
    assert "Records copied: 5" in result.stdout

    for old, new in RECORDS:
        assert (root / old).read_bytes() == PAYLOAD
        assert (root / new).read_bytes() == PAYLOAD


def test_empty_installation(tmp_path):
    root = installation(tmp_path)

    result = run_migration(root, "--apply")

    assert result.returncode == 0, result.stderr
    assert "Records found: 0" in result.stdout
    assert not (root / "journals").exists()


def test_source_directory_symlink(tmp_path):
    root = installation(tmp_path)

    external = tmp_path / "external"
    external.mkdir()
    (external / "execution.json").write_bytes(PAYLOAD)

    (root / "azverse_journal").symlink_to(
        external, target_is_directory=True
    )

    result = run_migration(root, "--apply")

    assert result.returncode != 0
    assert "Symlink rejected" in result.stderr
    assert not (root / "journals").exists()


def test_source_file_symlink(tmp_path):
    root = installation(tmp_path)

    external = tmp_path / "external.json"
    external.write_bytes(PAYLOAD)

    source = root / "azverse_journal"
    source.mkdir()

    (source / "execution.json").symlink_to(external)

    result = run_migration(root, "--apply")

    assert result.returncode != 0
    assert "Symlink rejected" in result.stderr
    assert not (root / "journals").exists()


def test_destination_directory_symlink(tmp_path):
    root = installation(tmp_path)
    write_record(root, RECORDS[0][0])

    external = tmp_path / "external"
    external.mkdir()

    (root / "journals").symlink_to(
        external, target_is_directory=True
    )

    result = run_migration(root, "--apply")

    assert result.returncode != 0
    assert "Symlink rejected" in result.stderr
    assert not list(external.iterdir())


def test_destination_file_symlink(tmp_path):
    root = installation(tmp_path)
    old, new = RECORDS[0]

    write_record(root, old)

    external = tmp_path / "external.json"
    external.write_bytes(b"protected")

    destination = root / new
    destination.parent.mkdir(parents=True)
    destination.symlink_to(external)

    result = run_migration(root, "--apply")

    assert result.returncode != 0
    assert "Symlink rejected" in result.stderr
    assert external.read_bytes() == b"protected"


def test_independent_installations(tmp_path):
    first = installation(tmp_path, "first")
    second = installation(tmp_path, "second")

    old, new = RECORDS[0]

    write_record(first, old, b"first record")
    write_record(second, old, b"second record")

    result = run_migration(first, "--apply")

    assert result.returncode == 0, result.stderr
    assert (first / new).read_bytes() == b"first record"
    assert not (second / new).exists()
    assert (second / old).read_bytes() == b"second record"


def test_conflict_detected_before_copying(tmp_path):
    root = installation(tmp_path)

    for old, new in RECORDS:
        write_record(root, old)

    write_record(root, RECORDS[-1][1], b"conflict")

    result = run_migration(root, "--apply")

    assert result.returncode != 0
    assert "Destination conflict" in result.stderr

    for old, new in RECORDS[:-1]:
        assert not (root / new).exists()
        assert (root / old).read_bytes() == PAYLOAD


def test_no_temporary_files_left(tmp_path):
    root = installation(tmp_path)
    write_record(root, RECORDS[0][0])

    result = run_migration(root, "--apply")

    assert result.returncode == 0, result.stderr
    assert not list(
        root.rglob(".journal-migration-*")
    )
