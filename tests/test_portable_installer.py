import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def make_installation(tmp_path, name="portabledex"):
    root = tmp_path / name
    root.mkdir()

    for filename in (
        "install_dependencies.sh",
        "paths.py",
        "requirements.txt",
        "localdex_bot.py",
    ):
        shutil.copy2(ROOT / filename, root / filename)

    wrapper = tmp_path / "test-python"

    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'if [[ "${1:-}" == "-m" && '
        '"${2:-}" == "venv" ]]; then\n'
        '    mkdir -p "$3/bin"\n'
        '    cat > "$3/bin/python" <<\'MOCK\'\n'
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'if [[ "${1:-}" == "-m" && '
        '"${2:-}" == "pip" ]]; then\n'
        '    printf "%s\\n" "$*" >> '
        '"$PWD/pip-test.log"\n'
        "    exit 0\n"
        "fi\n"
        "cat >/dev/null\n"
        "exit 0\n"
        "MOCK\n"
        '    chmod 700 "$3/bin/python"\n'
        "    exit 0\n"
        "fi\n"
        f'exec "{sys.executable}" "$@"\n'
    )

    wrapper.chmod(0o700)

    return root, wrapper


def run_installer(root, wrapper, extra_env=None):
    return subprocess.run(
        ["bash", str(root / "install_dependencies.sh")],
        cwd="/",
        env={
            **os.environ,
            "PYTHON_BIN": str(wrapper),
            **(extra_env or {}),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def assert_success(result):
    assert result.returncode == 0, (
        result.stdout + result.stderr
    )


@pytest.mark.parametrize(
    "name",
    [
        "localdex",
        "portabledex",
        "dextrade",
        "dex2",
        "Trading Instance 01",
        "交易系统",
    ],
)
def test_relocated_installer(tmp_path, name):
    root, wrapper = make_installation(tmp_path, name)

    result = run_installer(root, wrapper)
    assert_success(result)

    assert (root / ".env").is_file()
    assert mode(root / ".env") == 0o600
    assert (root / ".env").read_text() == ""

    for directory in (
        "journals", "logs", "cache", "data"
    ):
        assert (root / directory).is_dir()
        assert mode(root / directory) == 0o700

    assert (root / ".venv/bin/python").is_file()

    commands = (root / "pip-test.log").read_text()

    assert "-m pip install --no-deps -r requirements.txt" in commands
    assert "-m pip check" in commands


def test_existing_credentials_preserved(tmp_path):
    root, wrapper = make_installation(tmp_path)

    env = root / ".env"
    original = "TEST_KEY=synthetic-value\n"

    env.write_text(original)
    env.chmod(0o644)

    assert_success(run_installer(root, wrapper))

    assert env.read_text() == original
    assert mode(env) == 0o600


def test_repeated_installation(tmp_path):
    root, wrapper = make_installation(tmp_path)

    assert_success(run_installer(root, wrapper))

    env = root / ".env"
    env.write_text("TEST_KEY=preserved\n")

    journal = root / "journals" / "existing.json"
    journal.write_text('{"preserved": true}')

    python = root / ".venv/bin/python"
    inode = python.stat().st_ino

    assert_success(run_installer(root, wrapper))

    assert python.stat().st_ino == inode
    assert env.read_text() == "TEST_KEY=preserved\n"
    assert journal.read_text() == '{"preserved": true}'


def test_requirements_unchanged(tmp_path):
    root, wrapper = make_installation(tmp_path)

    original = (root / "requirements.txt").read_bytes()

    assert_success(run_installer(root, wrapper))

    assert (
        root / "requirements.txt"
    ).read_bytes() == original


def test_env_symlink_rejected(tmp_path):
    root, wrapper = make_installation(tmp_path)

    foreign = tmp_path / "foreign.env"
    foreign.write_text("TEST_KEY=foreign\n")

    (root / ".env").symlink_to(foreign)

    result = run_installer(root, wrapper)

    assert result.returncode != 0
    assert foreign.read_text() == "TEST_KEY=foreign\n"
    assert not (root / ".venv").exists()


def test_env_hardlink_rejected(tmp_path):
    root, wrapper = make_installation(tmp_path)

    foreign = tmp_path / "foreign.env"
    foreign.write_text("TEST_KEY=foreign\n")
    foreign.chmod(0o644)

    os.link(foreign, root / ".env")

    result = run_installer(root, wrapper)

    assert result.returncode != 0
    assert foreign.read_text() == "TEST_KEY=foreign\n"
    assert mode(foreign) == 0o644
    assert not (root / ".venv").exists()


def test_env_fifo_rejected(tmp_path):
    root, wrapper = make_installation(tmp_path)

    os.mkfifo(root / ".env")

    result = run_installer(root, wrapper)

    assert result.returncode != 0
    assert not (root / ".venv").exists()


@pytest.mark.parametrize(
    "directory",
    ["journals", "logs", "cache", "data", ".venv"],
)
def test_storage_symlink_rejected(tmp_path, directory):
    root, wrapper = make_installation(tmp_path)

    foreign = tmp_path / "foreign"
    foreign.mkdir()

    (root / directory).symlink_to(foreign)

    result = run_installer(root, wrapper)

    assert result.returncode != 0
    assert list(foreign.iterdir()) == []


@pytest.mark.parametrize(
    "directory",
    ["journals", "logs", "cache", "data", ".venv"],
)
def test_storage_regular_file_rejected(tmp_path, directory):
    root, wrapper = make_installation(tmp_path)

    target = root / directory
    target.write_text("preserve")

    result = run_installer(root, wrapper)

    assert result.returncode != 0
    assert target.read_text() == "preserve"


@pytest.mark.parametrize(
    "filename",
    ["requirements.txt", "localdex_bot.py"],
)
def test_missing_required_file(tmp_path, filename):
    root, wrapper = make_installation(tmp_path)

    (root / filename).unlink()

    result = run_installer(root, wrapper)

    assert result.returncode != 0
    assert not (root / ".venv").exists()


def test_foreign_hermes_home_ignored(tmp_path):
    root, wrapper = make_installation(tmp_path)

    foreign = tmp_path / "foreign-hermes"
    foreign.mkdir()

    (foreign / ".env").write_text(
        "TEST_KEY=foreign\n"
    )

    result = run_installer(
        root,
        wrapper,
        {
            "HERMES_HOME": str(foreign),
            "KAM_HOME": str(foreign),
        },
    )

    assert_success(result)

    assert (root / ".env").read_text() == ""
    assert (foreign / ".env").read_text() == (
        "TEST_KEY=foreign\n"
    )

    assert sorted(
        p.name for p in foreign.iterdir()
    ) == [".env"]


def test_independent_installations(tmp_path):
    first, wrapper = make_installation(
        tmp_path, "dex-one"
    )

    second, wrapper = make_installation(
        tmp_path, "dex-two"
    )

    assert_success(run_installer(first, wrapper))
    assert_success(run_installer(second, wrapper))

    (first / ".env").write_text("TEST_KEY=first\n")
    (second / ".env").write_text("TEST_KEY=second\n")

    assert_success(run_installer(first, wrapper))

    assert (first / ".env").read_text() == (
        "TEST_KEY=first\n"
    )
    assert (second / ".env").read_text() == (
        "TEST_KEY=second\n"
    )
