"""Offline AZverse journal security tests."""

import json
import stat

import pytest
import paths

from plugins.trade.agents import x_azverse_agent as az


@pytest.fixture(autouse=True)
def isolated_installation(tmp_path, monkeypatch):
    root = tmp_path / "PortableDex"
    root.mkdir()

    monkeypatch.setattr(
        paths, "installation_root", lambda: root
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("REAL NETWORK FORBIDDEN")

    monkeypatch.setattr(
        az.urllib.request, "urlopen", forbidden
    )

    return root


def test_journal_roundtrip(isolated_installation):
    record = {
        "exec_id": "offline-test",
        "status": "prepared",
        "children": [],
    }

    az._write_journal(record)

    target = (
        isolated_installation
        / "journals/azverse/offline-test.json"
    )

    assert target.is_file()
    assert json.loads(target.read_text()) == record
    assert az._read_journal("offline-test") == record


def test_private_permissions(isolated_installation):
    az._write_journal({"exec_id": "test"})

    directory = (
        isolated_installation / "journals/azverse"
    )

    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(
        directory.parent.stat().st_mode
    ) == 0o700

    assert stat.S_IMODE(
        (directory / "test.json").stat().st_mode
    ) == 0o600


def test_journal_update(isolated_installation):
    az._write_journal({
        "exec_id": "test",
        "status": "prepared",
    })

    az._write_journal({
        "exec_id": "test",
        "status": "completed",
    })

    assert az._read_journal("test")["status"] == "completed"

    assert not list(
        isolated_installation.rglob(".dex-write-*")
    )


@pytest.mark.parametrize("execution_id", [
    ".",
    "..",
    "../foreign",
    "../../foreign",
    "/tmp/foreign",
    "account/foreign",
    "account\\foreign",
    "invalid\x00name",
])
def test_invalid_execution_id_write(
    isolated_installation, execution_id
):
    with pytest.raises(ValueError):
        az._write_journal({"exec_id": execution_id})

    assert not list(
        isolated_installation.rglob("*.json")
    )


@pytest.mark.parametrize("execution_id", [
    ".",
    "..",
    "../foreign",
    "/tmp/foreign",
    "account/foreign",
])
def test_invalid_execution_id_read(execution_id):
    with pytest.raises(ValueError):
        az._read_journal(execution_id)


def test_symlink_file_rejected(isolated_installation):
    external = isolated_installation.parent / "foreign.json"
    external.write_text('{"protected":true}')

    directory = paths.private_directory(
        paths.journal_dir("azverse")
    )

    target = directory / "test.json"
    target.symlink_to(external)

    with pytest.raises(ValueError):
        az._write_journal({"exec_id": "test"})

    with pytest.raises(ValueError):
        az._read_journal("test")

    assert external.read_text() == '{"protected":true}'


def test_symlink_directory_rejected(
    isolated_installation
):
    external = isolated_installation.parent / "foreign"
    external.mkdir()

    journals = isolated_installation / "journals"
    journals.mkdir()

    (journals / "azverse").symlink_to(
        external, target_is_directory=True
    )

    with pytest.raises(ValueError):
        az._write_journal({"exec_id": "test"})

    assert not list(external.iterdir())


def test_missing_journal():
    assert az._read_journal("missing") is None


def test_corrupt_journal(isolated_installation):
    target = paths.journal_path(
        "azverse", "corrupt.json"
    )

    paths.atomic_write_text(target, "invalid JSON")

    assert az._read_journal("corrupt") is None


def test_failed_update_preserves_record(monkeypatch):
    original = {
        "exec_id": "test",
        "status": "prepared",
    }

    az._write_journal(original)

    def fail_replace(*args):
        raise OSError("Synthetic replacement failure")

    monkeypatch.setattr(
        paths.os, "replace", fail_replace
    )

    with pytest.raises(OSError):
        az._write_journal({
            "exec_id": "test",
            "status": "completed",
        })

    assert az._read_journal("test") == original


def test_independent_installations(
    isolated_installation, monkeypatch
):
    first = isolated_installation

    az._write_journal({
        "exec_id": "test",
        "instance": "first",
    })

    second = first.parent / "AnotherDex"
    second.mkdir()

    monkeypatch.setattr(
        paths, "installation_root", lambda: second
    )

    assert az._read_journal("test") is None

    az._write_journal({
        "exec_id": "test",
        "instance": "second",
    })

    assert az._read_journal("test")["instance"] == "second"

    monkeypatch.setattr(
        paths, "installation_root", lambda: first
    )

    assert az._read_journal("test")["instance"] == "first"
