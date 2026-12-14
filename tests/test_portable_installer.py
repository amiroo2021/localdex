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


# Optional service generation.


def make_service_installation(tmp_path, name="portabledex"):
    root, wrapper = make_installation(tmp_path, name)

    scripts = root / "scripts"
    scripts.mkdir()

    shutil.copy2(
        ROOT / "scripts/generate_service.py",
        scripts / "generate_service.py",
    )

    shutil.copy2(
        ROOT / "webtrade.py",
        root / "webtrade.py",
    )

    return root, wrapper


def run_service_installer(root, wrapper, *args):
    return subprocess.run(
        [
            "bash",
            str(root / "install_dependencies.sh"),
            *args,
        ],
        cwd="/",
        env={
            **os.environ,
            "PYTHON_BIN": str(wrapper),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize(
    "directory,service",
    [
        ("localdex", "localdex"),
        ("portabledex", "portabledex"),
        ("mydex", "mydex"),
        ("Trading Instance 01", "custom-dex"),
        ("交易系统", "trading"),
        ("dex%test", "dex-1"),
        ("dex$test", "dex-2"),
        ("other-directory", "mydex.service"),
    ],
)
def test_optional_service_generation(
    tmp_path, directory, service
):
    root, wrapper = make_service_installation(
        tmp_path, directory
    )

    result = run_service_installer(
        root, wrapper,
        "--service-name", service,
    )

    assert_success(result)

    base = service.removesuffix(".service")

    output = root / "systemd"

    assert mode(output) == 0o700

    telegram = output / f"{base}.service"
    webtrade = output / f"{base}-webtrade.service"

    assert sorted(p.name for p in output.iterdir()) == sorted([
        telegram.name,
        webtrade.name,
    ])

    assert mode(telegram) == 0o600
    assert mode(webtrade) == 0o600

    assert "localdex_bot.py" in telegram.read_text()
    assert "webtrade.py" in webtrade.read_text()
    assert "--check-config" in webtrade.read_text()

    assert "No systemd service has been installed or started." in result.stdout

    verification = subprocess.run(
        [
            "systemd-analyze", "verify",
            str(telegram), str(webtrade),
        ],
        capture_output=True,
        text=True,
    )

    assert verification.returncode == 0, (
        verification.stdout + verification.stderr
    )


def test_default_installer_does_not_generate_units(tmp_path):
    root, wrapper = make_service_installation(tmp_path)

    assert_success(run_installer(root, wrapper))

    assert not (root / "systemd").exists()


def test_service_generation_preserves_credentials(tmp_path):
    root, wrapper = make_service_installation(tmp_path)

    original = (
        "WEB_PASSWORD=synthetic-secret\n"
        "WEB_PORT=9017\n"
        "API_SECRET=synthetic-api-secret\n"
    )

    (root / ".env").write_text(original)

    assert_success(run_service_installer(
        root, wrapper, "--service-name", "mydex"
    ))

    assert (root / ".env").read_text() == original

    for unit in (root / "systemd").iterdir():
        content = unit.read_text()

        assert "synthetic-secret" not in content
        assert "synthetic-api-secret" not in content
        assert "9017" not in content


def test_service_generation_idempotent(tmp_path):
    root, wrapper = make_service_installation(tmp_path)

    args = ("--service-name", "mydex")

    assert_success(run_service_installer(
        root, wrapper, *args
    ))

    units = {
        p.name: (p.read_bytes(), p.stat().st_ino)
        for p in (root / "systemd").iterdir()
    }

    assert_success(run_service_installer(
        root, wrapper, *args
    ))

    assert units == {
        p.name: (p.read_bytes(), p.stat().st_ino)
        for p in (root / "systemd").iterdir()
    }


def test_conflicting_unit_preserved(tmp_path):
    root, wrapper = make_service_installation(tmp_path)

    output = root / "systemd"
    output.mkdir()

    existing = output / "mydex-webtrade.service"
    existing.write_text("preserve existing definition")

    result = run_service_installer(
        root, wrapper, "--service-name", "mydex"
    )

    assert result.returncode != 0
    assert existing.read_text() == "preserve existing definition"
    assert not (output / "mydex.service").exists()


@pytest.mark.parametrize(
    "args",
    [
        ("--unknown",),
        ("--service-name",),
        ("--service-name", ""),
        ("--service-name", "../mydex"),
        ("--service-name", "bad name"),
        ("--service-name", "bad@name"),
        ("--service-name", "a", "--service-name", "b"),
        ("--service-user", "root"),
        ("--service-name", "mydex", "--service-user"),
        (
            "--service-name", "mydex",
            "--service-user", "dex_nonexistent_user_123456",
        ),
    ],
)
def test_invalid_service_arguments(tmp_path, args):
    root, wrapper = make_service_installation(tmp_path)

    result = run_service_installer(
        root, wrapper, *args
    )

    assert result.returncode != 0
    assert not (root / ".venv").exists()
    assert not (root / "systemd").exists()


def test_service_output_symlink_rejected(tmp_path):
    root, wrapper = make_service_installation(tmp_path)

    foreign = tmp_path / "foreign"
    foreign.mkdir()

    (root / "systemd").symlink_to(foreign)

    result = run_service_installer(
        root, wrapper, "--service-name", "mydex"
    )

    assert result.returncode != 0
    assert list(foreign.iterdir()) == []
    assert not (root / ".venv").exists()


def test_service_target_symlink_rejected(tmp_path):
    root, wrapper = make_service_installation(tmp_path)

    foreign = tmp_path / "foreign.service"
    foreign.write_text("preserve")

    output = root / "systemd"
    output.mkdir()

    (output / "mydex-webtrade.service").symlink_to(foreign)

    result = run_service_installer(
        root, wrapper, "--service-name", "mydex"
    )

    assert result.returncode != 0
    assert foreign.read_text() == "preserve"
    assert not (output / "mydex.service").exists()


def test_service_generation_missing_webtrade(tmp_path):
    root, wrapper = make_service_installation(tmp_path)

    (root / "webtrade.py").unlink()

    result = run_service_installer(
        root, wrapper, "--service-name", "mydex"
    )

    assert result.returncode != 0
    assert not (root / ".venv").exists()


def test_explicit_service_user(tmp_path):
    import pwd

    root, wrapper = make_service_installation(tmp_path)

    user = pwd.getpwuid(os.getuid()).pw_name

    result = run_service_installer(
        root, wrapper,
        "--service-name", "mydex",
        "--service-user", user,
    )

    assert_success(result)

    for unit in (root / "systemd").iterdir():
        assert f"User={user}\n" in unit.read_text()
