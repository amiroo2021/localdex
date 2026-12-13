"""Offline tests for secure installation-local storage."""

import stat
from pathlib import Path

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


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_private_directory(root):
    target = root / "journals" / "azverse" / "account"

    assert paths.private_directory(target) == target
    assert target.is_dir()


def test_all_new_directories_private(root):
    target = root / "journals" / "aftermath" / "signed-tx"

    paths.private_directory(target)

    assert mode(root / "journals") == 0o700
    assert mode(root / "journals/aftermath") == 0o700
    assert mode(target) == 0o700


def test_existing_directory_preserved(root):
    directory = root / "journals"
    directory.mkdir()
    directory.chmod(0o750)

    paths.private_directory(directory)

    assert mode(directory) == 0o750


def test_repeated_directory_creation(root):
    target = root / "data" / "lighter"

    paths.private_directory(target)
    paths.private_directory(target)

    assert target.is_dir()


def test_atomic_write(root):
    target = paths.journal_path(
        "azverse", "execution.json"
    )

    paths.atomic_write_text(target, '{"test":true}')

    assert target.read_text() == '{"test":true}'


def test_private_file_permissions(root):
    target = root / "journals" / "test.json"

    paths.atomic_write_text(target, "synthetic")

    assert mode(target) == 0o600


def test_replacement_permissions(root):
    target = root / "record.json"

    target.write_text("old")
    target.chmod(0o644)

    paths.atomic_write_text(target, "new")

    assert target.read_text() == "new"
    assert mode(target) == 0o600


def test_unicode_content(root):
    target = root / "record.json"
    content = '{"text":"交易 آزمایش"}'

    paths.atomic_write_text(target, content)

    assert target.read_text(encoding="utf-8") == content


def test_empty_content(root):
    target = root / "record.json"

    paths.atomic_write_text(target, "")

    assert target.read_bytes() == b""


def test_atomic_replacement(root):
    target = root / "record.json"
    target.write_text("original")

    with target.open("r") as previous:
        paths.atomic_write_text(target, "replacement")

        assert previous.read() == "original"
        assert target.read_text() == "replacement"


def test_no_temporary_files_after_success(root):
    target = root / "record.json"

    paths.atomic_write_text(target, "synthetic")

    assert not list(root.rglob(".dex-write-*"))


def test_relative_path_rejected(root):
    with pytest.raises(
        ValueError,
        match="ABSOLUTE_PATH_REQUIRED",
    ):
        paths.atomic_write_text(
            Path("record.json"), "synthetic"
        )


def test_external_path_rejected(root):
    target = root.parent / "foreign.json"
    target.write_text("protected")

    with pytest.raises(
        ValueError,
        match="PATH_OUTSIDE_INSTALLATION",
    ):
        paths.atomic_write_text(target, "modified")

    assert target.read_text() == "protected"


def test_external_directory_rejected(root):
    target = root.parent / "foreign"

    with pytest.raises(
        ValueError,
        match="PATH_OUTSIDE_INSTALLATION",
    ):
        paths.private_directory(target)

    assert not target.exists()


def test_traversal_rejected(root):
    target = root / ".." / "foreign.json"

    with pytest.raises(ValueError):
        paths.atomic_write_text(target, "synthetic")

    assert not (root.parent / "foreign.json").exists()


def test_root_cannot_be_replaced(root):
    with pytest.raises(
        ValueError,
        match="INVALID_FILE_PATH",
    ):
        paths.atomic_write_text(root, "synthetic")

    assert root.is_dir()


def test_file_symlink_rejected(root):
    external = root.parent / "foreign.json"
    external.write_text("protected")

    target = root / "record.json"
    target.symlink_to(external)

    with pytest.raises(
        ValueError,
        match="SYMLINK_PATH_REJECTED",
    ):
        paths.atomic_write_text(target, "modified")

    assert external.read_text() == "protected"
    assert target.is_symlink()


def test_dangling_symlink_rejected(root):
    external = root.parent / "foreign.json"

    target = root / "record.json"
    target.symlink_to(external)

    with pytest.raises(ValueError):
        paths.atomic_write_text(target, "synthetic")

    assert not external.exists()


def test_parent_symlink_rejected(root):
    external = root.parent / "foreign"
    external.mkdir()

    (root / "journals").symlink_to(
        external, target_is_directory=True
    )

    with pytest.raises(ValueError):
        paths.atomic_write_text(
            root / "journals" / "record.json",
            "synthetic",
        )

    assert not list(external.iterdir())


def test_directory_creation_symlink_rejected(root):
    external = root.parent / "foreign"
    external.mkdir()

    (root / "data").symlink_to(
        external, target_is_directory=True
    )

    with pytest.raises(ValueError):
        paths.private_directory(root / "data" / "lighter")

    assert not list(external.iterdir())


def test_regular_file_as_parent_rejected(root):
    parent = root / "journals"
    parent.write_text("protected")

    with pytest.raises((OSError, ValueError)):
        paths.atomic_write_text(
            parent / "record.json",
            "synthetic",
        )

    assert parent.read_text() == "protected"


def test_replace_failure_preserves_original(
    root, monkeypatch
):
    target = root / "record.json"
    target.write_text("original")

    def fail_replace(*args):
        raise OSError("synthetic replacement failure")

    monkeypatch.setattr(paths.os, "replace", fail_replace)

    with pytest.raises(OSError):
        paths.atomic_write_text(target, "replacement")

    assert target.read_text() == "original"
    assert not list(root.rglob(".dex-write-*"))


def test_fsync_failure_preserves_original(
    root, monkeypatch
):
    target = root / "record.json"
    target.write_text("original")

    def fail_fsync(*args):
        raise OSError("synthetic fsync failure")

    monkeypatch.setattr(paths.os, "fsync", fail_fsync)

    with pytest.raises(OSError):
        paths.atomic_write_text(target, "replacement")

    assert target.read_text() == "original"
    assert not list(root.rglob(".dex-write-*"))


def test_failed_new_file_not_created(
    root, monkeypatch
):
    target = root / "record.json"

    def fail_replace(*args):
        raise OSError("synthetic replacement failure")

    monkeypatch.setattr(paths.os, "replace", fail_replace)

    with pytest.raises(OSError):
        paths.atomic_write_text(target, "synthetic")

    assert not target.exists()
    assert not list(root.rglob(".dex-write-*"))


def test_independent_installations(root, monkeypatch):
    second = root.parent / "AnotherDex"
    second.mkdir()

    paths.atomic_write_text(
        root / "record.json", "first"
    )

    monkeypatch.setattr(
        paths,
        "installation_root",
        lambda: second,
    )

    paths.atomic_write_text(
        second / "record.json", "second"
    )

    assert (root / "record.json").read_text() == "first"
    assert (second / "record.json").read_text() == "second"


def test_environment_cannot_redirect_writer(
    root, monkeypatch
):
    external = root.parent / "foreign"

    monkeypatch.setenv("HERMES_HOME", str(external))
    monkeypatch.setenv("DEX_HOME", str(external))

    target = paths.journal_path(
        "azverse", "execution.json"
    )

    paths.atomic_write_text(target, "synthetic")

    assert target.read_text() == "synthetic"
    assert not external.exists()
