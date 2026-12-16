"""Automatic installation discovery and configuration reuse."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

SYNTHETIC_ENV = (
    "TELEGRAM_BOT_TOKEN=123456:synthetic-test-token\n"
    "TELEGRAM_ALLOWED_USERS=123456789\n"
    "WEB_PASSWORD=synthetic-password-123\n"
    "WEB_HINT=''\n"
    "WEB_PORT=9001\n"
    "WEB_HOST=127.0.0.1\n"
    "EXCHANGE_TEST_SECRET=synthetic-secret\n"
)


def discovery_source():
    source = (ROOT / "scripts" / "install_portable.sh").read_text()

    return source.split(
        "<<'PY_DISCOVERY'\n", 1
    )[1].split(
        "\nPY_DISCOVERY\n", 1
    )[0]


def discover(base):
    source = discovery_source()

    source = source.replace(
        'roots = ("/root", "/home", "/opt", "/srv")',
        f"roots = ({str(base)!r},)",
        1,
    )

    # pytest uses /tmp, which is intentionally excluded
    # by production ownership checks. Substitute only
    # the ancestor list for these isolated test fixtures.
    source = source.replace(
        "for parent in (root, *root.parents):",
        "for parent in (root,):",
        1,
    )

    result = subprocess.run(
        [sys.executable, "-c", source],
        capture_output=True,
        check=True,
    )

    return [
        Path(os.fsdecode(value))
        for value in result.stdout.split(b"\0")
        if value
    ]


def create_config(root, name, content=SYNTHETIC_ENV):
    folder = root / name
    folder.mkdir(parents=True)
    (folder / ".env").write_text(content)
    return folder


def test_single_installation(tmp_path):
    folder = create_config(tmp_path, "a-dex")
    assert discover(tmp_path) == [folder]


def test_multiple_installations(tmp_path):
    first = create_config(tmp_path, "a-dex")
    second = create_config(tmp_path, "mydex")
    assert discover(tmp_path) == [first, second]


def test_no_compatible_configuration(tmp_path):
    create_config(
        tmp_path, "unrelated",
        "DATABASE_URL=synthetic\n",
    )
    assert discover(tmp_path) == []


def test_backup_directories_ignored(tmp_path):
    folder = create_config(tmp_path, "a-dex")

    create_config(tmp_path, "backups/old")
    create_config(
        folder, ".webtrade-https-backup-test"
    )

    assert discover(tmp_path) == [folder]


def test_symlink_configuration_ignored(tmp_path):
    folder = create_config(tmp_path, "a-dex")

    linked = tmp_path / "linked"
    linked.mkdir()

    (linked / ".env").symlink_to(
        folder / ".env"
    )

    assert discover(tmp_path) == [folder]


def test_unsafe_directory_ignored(tmp_path):
    folder = create_config(tmp_path, "unsafe")
    folder.chmod(0o777)

    assert discover(tmp_path) == []


def test_configuration_only_git_installation(tmp_path):
    source = tmp_path / "source"
    source.mkdir()

    target = create_config(tmp_path, "a-dex")
    original = (target / ".env").read_bytes()

    def git(directory, *args):
        return subprocess.run(
            ["git", "-C", str(directory), *args],
            capture_output=True,
            text=True,
            check=True,
        )

    git(source, "init", "-b", "main")
    git(source, "config", "user.name", "Test")
    git(source, "config", "user.email", "test@example.invalid")

    (source / ".gitignore").write_text(".env\n")
    (source / "application.py").write_text("# Test\n")

    git(source, "add", ".")
    git(source, "commit", "-m", "Synthetic source")

    git(target, "init", "-b", "main")
    git(target, "remote", "add", "origin", str(source))
    git(target, "fetch", "origin", "main")

    git(
        target, "checkout", "-b", "main",
        "--track", "origin/main",
    )

    assert (target / ".env").read_bytes() == original
    assert (target / "application.py").exists()

    git(target, "check-ignore", "-q", ".env")

    assert git(target, "status", "--porcelain").stdout == ""


def test_existing_values_require_no_prompts(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()

    shutil.copy2(ROOT / "paths.py", tmp_path)

    shutil.copy2(
        ROOT / "scripts/configure_installation.py",
        scripts,
    )

    # Allocate an available local port.
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    original = SYNTHETIC_ENV.replace(
        "WEB_PORT=9001",
        f"WEB_PORT={port}",
    )

    env = tmp_path / ".env"
    env.write_text(original)

    result = subprocess.run(
        [
            sys.executable,
            str(scripts / "configure_installation.py"),
        ],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert result.returncode == 0, result.stderr
    assert env.read_text() == original

    assert env.stat().st_mode & 0o777 == 0o600

    assert "synthetic-test-token" not in result.stdout
    assert "synthetic-password-123" not in result.stdout
    assert "synthetic-secret" not in result.stdout


@pytest.mark.parametrize(
    "value,expected",
    [
        ("1", "2"),
        ("true", "2"),
        ("yes", "2"),
        ("0", "1"),
        ("false", "1"),
        ("", ""),
    ],
)
def test_existing_https_preference(tmp_path, value, expected):
    source = (
        ROOT / "scripts/install_runtime.sh"
    ).read_text()

    code = source.split(
        "<<'PY_MODE'\n", 1
    )[1].split(
        "\nPY_MODE\n", 1
    )[0]

    shutil.copy2(ROOT / "paths.py", tmp_path)

    (tmp_path / ".env").write_text(
        f"WEB_HTTPS={value}\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == expected


def test_rollback_and_development_copies_ignored(tmp_path):
    first = create_config(tmp_path, "amdex")
    second = create_config(tmp_path, "mydex")

    for name in (
        "amdex-336c-rollback.ArCS1k",
        "amdex-339-rollback.48c9yw",
        "amdex-341i-rollback.AclVhT",
        "amdex-342i-rollback.1SSWhh",
        "amdex-rollback.C9lFSN",
        "amdex-backup",
        "localdex-dev",
        "localdex-audit",
        "archive",
    ):
        create_config(tmp_path, name)

    assert discover(tmp_path) == [first, second]
