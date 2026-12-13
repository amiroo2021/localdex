"""Secure installation-local lock and read tests."""

import fcntl
import os
import stat
import subprocess
import sys

import pytest
import paths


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


def test_lock_creation(root):
    target = root / "data" / "lighter" / "test.lock"
    fd = paths.open_private_lock(target)
    try:
        assert target.is_file()
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(target.parent.parent.stat().st_mode) == 0o700
    finally:
        os.close(fd)


def test_lock_preserves_inode(root):
    target = root / "test.lock"
    first = paths.open_private_lock(target)
    try:
        second = paths.open_private_lock(target)
        try:
            assert os.fstat(first).st_ino == os.fstat(second).st_ino
        finally:
            os.close(second)
    finally:
        os.close(first)


def test_lock_existing_permissions(root):
    target = root / "test.lock"
    target.touch()
    target.chmod(0o644)

    fd = paths.open_private_lock(target)
    try:
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
    finally:
        os.close(fd)


def test_lock_preserves_content(root):
    target = root / "test.lock"
    target.write_text("existing")

    fd = paths.open_private_lock(target)
    os.close(fd)

    assert target.read_text() == "existing"


def test_cross_process_lock(root):
    target = root / "test.lock"

    script = """
import fcntl
import os
import sys

fd = os.open(sys.argv[1], os.O_RDWR)
try:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("BLOCKED")
    else:
        print("ACQUIRED")
finally:
    os.close(fd)
"""

    fd = paths.open_private_lock(target)

    try:
        fcntl.flock(fd, fcntl.LOCK_EX)

        result = subprocess.run(
            [sys.executable, "-c", script, str(target)],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )

        assert result.stdout.strip() == "BLOCKED"

        fcntl.flock(fd, fcntl.LOCK_UN)

        result = subprocess.run(
            [sys.executable, "-c", script, str(target)],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )

        assert result.stdout.strip() == "ACQUIRED"

    finally:
        os.close(fd)


def test_read_unicode(root):
    target = root / "data" / "record.json"
    paths.atomic_write_text(target, "PortableDex 交易")
    assert paths.read_private_text(target) == "PortableDex 交易"


def test_read_empty(root):
    target = root / "empty"
    target.touch()
    assert paths.read_private_text(target) == ""


def test_read_missing(root):
    target = root / "missing" / "record"
    with pytest.raises(FileNotFoundError):
        paths.read_private_text(target)
    assert not target.parent.exists()


def test_read_does_not_modify_permissions(root):
    target = root / "record"
    target.write_text("example")
    target.chmod(0o640)

    assert paths.read_private_text(target) == "example"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640


@pytest.fixture(params=["lock", "read"])
def operation(request):
    if request.param == "read":
        return paths.read_private_text

    def open_and_close(path):
        fd = paths.open_private_lock(path)
        os.close(fd)

    return open_and_close


def test_reject_relative_path(operation):
    with pytest.raises(ValueError):
        operation(paths.Path("relative.lock"))


def test_reject_installation_root(root, operation):
    with pytest.raises(ValueError):
        operation(root)


def test_reject_external_path(root, operation):
    target = root.parent / "external"
    target.write_text("unchanged")

    with pytest.raises(ValueError):
        operation(target)

    assert target.read_text() == "unchanged"


def test_reject_traversal(root, operation):
    with pytest.raises(ValueError):
        operation(root / ".." / "external")


def test_reject_symlink(root, operation):
    original = root / "original"
    original.write_text("unchanged")
    target = root / "linked"
    target.symlink_to(original)

    with pytest.raises((ValueError, OSError)):
        operation(target)

    assert original.read_text() == "unchanged"


def test_reject_dangling_symlink(root, operation):
    original = root / "missing"
    target = root / "linked"
    target.symlink_to(original)

    with pytest.raises((ValueError, OSError)):
        operation(target)

    assert not original.exists()


def test_reject_parent_symlink(root, operation):
    external = root.parent / "external"
    external.mkdir()

    target = root / "linked"
    target.symlink_to(external, target_is_directory=True)

    with pytest.raises((ValueError, OSError)):
        operation(target / "record")

    assert list(external.iterdir()) == []


def test_reject_hardlink(root, operation):
    original = root / "original"
    original.write_text("unchanged")
    original.chmod(0o644)

    target = root / "linked"
    os.link(original, target)

    with pytest.raises(ValueError, match="HARDLINK"):
        operation(target)

    assert original.read_text() == "unchanged"
    assert stat.S_IMODE(original.stat().st_mode) == 0o644


def test_reject_directory(root, operation):
    target = root / "directory"
    target.mkdir()

    with pytest.raises((ValueError, OSError)):
        operation(target)


def test_reject_fifo(root, operation):
    target = root / "fifo"
    os.mkfifo(target)

    with pytest.raises((ValueError, OSError)):
        operation(target)


def test_reject_regular_file_parent(root, operation):
    parent = root / "parent"
    parent.write_text("unchanged")

    with pytest.raises((ValueError, OSError)):
        operation(parent / "record")


def test_independent_installations(root, monkeypatch):
    first = root / "test.lock"

    fd = paths.open_private_lock(first)

    try:
        fcntl.flock(fd, fcntl.LOCK_EX)

        second_root = root.parent / "AnotherDex"
        second_root.mkdir()

        monkeypatch.setattr(
            paths,
            "installation_root",
            lambda: second_root,
        )

        second = paths.open_private_lock(
            second_root / "test.lock"
        )

        try:
            fcntl.flock(
                second,
                fcntl.LOCK_EX | fcntl.LOCK_NB,
            )
        finally:
            os.close(second)

    finally:
        os.close(fd)
