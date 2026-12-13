"""Offline tests for installation-local secure append."""

import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest
import paths


@pytest.fixture(autouse=True)
def root(tmp_path, monkeypatch):
    installation = tmp_path / "PortableDex"
    installation.mkdir()

    monkeypatch.setattr(
        paths, "installation_root", lambda: installation
    )

    return installation


def target():
    return paths.journal_path(
        "aftermath", "events.jsonl"
    )


def test_first_append():
    path = target()

    paths.secure_append_text(path, "first\n")

    assert path.read_text() == "first\n"


def test_append_preserves_existing_content():
    path = target()

    paths.secure_append_text(path, "first\n")
    paths.secure_append_text(path, "second\n")

    assert path.read_text() == "first\nsecond\n"


def test_private_permissions():
    path = target()

    paths.secure_append_text(path, "test\n")

    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    assert stat.S_IMODE(
        path.parent.stat().st_mode
    ) == 0o700

    assert stat.S_IMODE(
        path.parent.parent.stat().st_mode
    ) == 0o700


def test_existing_file_permissions_corrected():
    path = target()

    paths.atomic_write_text(path, "first\n")
    path.chmod(0o644)

    paths.secure_append_text(path, "second\n")

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text() == "first\nsecond\n"


def test_unicode():
    path = target()
    content = "آزمایش 交易\n"

    paths.secure_append_text(path, content)

    assert path.read_text() == content


def test_external_path_rejected(root):
    external = root.parent / "foreign.jsonl"

    with pytest.raises(ValueError):
        paths.secure_append_text(external, "test\n")

    assert not external.exists()


def test_relative_path_rejected():
    from pathlib import Path

    with pytest.raises(ValueError):
        paths.secure_append_text(
            Path("relative.jsonl"), "test\n"
        )


def test_installation_root_rejected(root):
    with pytest.raises(ValueError):
        paths.secure_append_text(root, "test\n")


def test_symlink_rejected(root):
    external = root.parent / "foreign.jsonl"
    external.write_text("protected\n")

    path = target()
    paths.private_directory(path.parent)

    path.symlink_to(external)

    with pytest.raises((ValueError, OSError)):
        paths.secure_append_text(path, "test\n")

    assert external.read_text() == "protected\n"


def test_dangling_symlink_rejected(root):
    external = root.parent / "missing.jsonl"

    path = target()
    paths.private_directory(path.parent)
    path.symlink_to(external)

    with pytest.raises((ValueError, OSError)):
        paths.secure_append_text(path, "test\n")

    assert not external.exists()


def test_symlink_parent_rejected(root):
    external = root.parent / "foreign"
    external.mkdir()

    journals = root / "journals"
    journals.mkdir()

    (journals / "aftermath").symlink_to(
        external, target_is_directory=True
    )

    with pytest.raises((ValueError, OSError)):
        paths.secure_append_text(
            journals / "aftermath/events.jsonl",
            "test\n",
        )

    assert not list(external.iterdir())


def test_hardlink_rejected(root):
    external = root.parent / "foreign.jsonl"
    external.write_text("protected\n")

    path = target()
    paths.private_directory(path.parent)

    os.link(external, path)

    with pytest.raises(ValueError):
        paths.secure_append_text(path, "test\n")

    assert external.read_text() == "protected\n"


def test_directory_rejected():
    path = target()
    paths.private_directory(path)

    with pytest.raises((ValueError, OSError)):
        paths.secure_append_text(path, "test\n")


def test_fifo_rejected_without_blocking():
    path = target()
    paths.private_directory(path.parent)

    os.mkfifo(path)

    with pytest.raises((ValueError, OSError)):
        paths.secure_append_text(path, "test\n")


def test_short_writes(monkeypatch):
    path = target()
    original_write = os.write

    def short_write(fd, data):
        return original_write(fd, data[:3])

    monkeypatch.setattr(paths.os, "write", short_write)

    paths.secure_append_text(path, "complete record\n")

    assert path.read_text() == "complete record\n"


def test_write_failure_propagates(monkeypatch):
    path = target()

    paths.secure_append_text(path, "original\n")

    def fail(*args):
        raise OSError("Synthetic write failure")

    monkeypatch.setattr(paths.os, "write", fail)

    with pytest.raises(OSError):
        paths.secure_append_text(path, "second\n")

    assert path.read_text() == "original\n"


def test_fsync_failure_propagates(monkeypatch):
    path = target()

    def fail(*args):
        raise OSError("Synthetic fsync failure")

    monkeypatch.setattr(paths.os, "fsync", fail)

    with pytest.raises(OSError):
        paths.secure_append_text(path, "test\n")


def test_concurrent_appends():
    path = target()

    def append(index):
        paths.secure_append_text(
            path,
            json.dumps({
                "index": index,
                "payload": "x" * 4096,
            }) + "\n",
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(append, range(100)))

    records = [
        json.loads(line)
        for line in path.read_text().splitlines()
    ]

    assert len(records) == 100

    assert {
        record["index"] for record in records
    } == set(range(100))

    assert all(
        record["payload"] == "x" * 4096
        for record in records
    )


def test_independent_installations(root, monkeypatch):
    first = target()

    paths.secure_append_text(first, "first\n")

    second = root.parent / "AnotherDex"
    second.mkdir()

    monkeypatch.setattr(
        paths, "installation_root", lambda: second
    )

    paths.secure_append_text(target(), "second\n")

    assert target().read_text() == "second\n"
    assert first.read_text() == "first\n"


def test_environment_cannot_redirect(root, monkeypatch):
    external = root.parent / "foreign"

    monkeypatch.setenv(
        "HERMES_HOME", str(external)
    )

    path = target()

    paths.secure_append_text(path, "local\n")

    assert path.is_relative_to(root)
    assert not external.exists()
