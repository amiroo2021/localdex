import importlib.util
import os
import pwd
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
GENERATOR = ROOT / "scripts" / "generate_service.py"

spec = importlib.util.spec_from_file_location(
    "generate_service", GENERATOR
)
generator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(generator)

USER = pwd.getpwuid(os.getuid()).pw_name


def make_installation(tmp_path, name):
    root = tmp_path / name
    root.mkdir()

    scripts = root / "scripts"
    scripts.mkdir()

    shutil.copy2(
        GENERATOR,
        scripts / "generate_service.py",
    )

    (root / "localdex_bot.py").write_text(
        "# Synthetic test bot; never executed\n"
    )

    bin_dir = root / ".venv" / "bin"
    bin_dir.mkdir(parents=True)

    (bin_dir / "python").symlink_to(
        Path(sys.executable).resolve()
    )

    return root


@pytest.mark.parametrize(
    "name",
    [
        "localdex",
        "portabledex",
        "dextrade",
        "dex2",
        "Trading Instance 01",
        "交易系统",
        "dex%test",
        "dex$test",
    ],
)
def test_relocated_service(tmp_path, name):
    root = make_installation(tmp_path, name)

    result = subprocess.run(
        [
            sys.executable,
            str(root / "scripts/generate_service.py"),
            "--name",
            "dex-test",
            "--user",
            USER,
        ],
        cwd="/",
        capture_output=True,
        text=True,
        check=True,
    )

    content = result.stdout

    assert "HERMES_HOME" not in content
    assert "KAM_HOME" not in content
    assert "/root/localdex/" not in content

    assert (
        "WorkingDirectory="
        + generator.working_directory_value(str(root))
    ) in content

    assert (
        generator.quote_systemd(
            str(root / ".venv/bin/python"), executable=True
        )
    ) in content

    assert (
        generator.quote_systemd(
            str(root / "localdex_bot.py")
        )
    ) in content

    assert f"User={USER}" in content
    assert "UMask=0077" in content
    assert "Restart=on-failure" in content
    assert "RestartSec=10" in content
    assert "TimeoutStopSec=180" in content

    unit = tmp_path / "dex-test.service"
    unit.write_text(content)

    verification = subprocess.run(
        ["systemd-analyze", "verify", str(unit)],
        capture_output=True,
        text=True,
    )

    assert verification.returncode == 0, (
        verification.stdout + verification.stderr
    )


@pytest.mark.parametrize(
    "name",
    [
        "localdex",
        "portabledex",
        "dex-2",
        "dex_3",
        "dex.service",
        "DexTrade",
    ],
)
def test_valid_service_names(name):
    expected = name.removesuffix(".service")
    assert generator.validate_service_name(name) == expected


@pytest.mark.parametrize(
    "name",
    [
        "",
        ".",
        "..",
        "../localdex",
        "/etc/systemd/system/localdex",
        "bad name",
        "bad\nname",
        "bad@name",
        "bad;name",
        "bad$name",
        "a" * 129,
    ],
)
def test_invalid_service_names(name):
    with pytest.raises(ValueError):
        generator.validate_service_name(name)


@pytest.mark.parametrize(
    "user",
    [
        "",
        "invalid user",
        "root\nUser=nobody",
        "../root",
        "dex_nonexistent_user_123456",
    ],
)
def test_invalid_users(user):
    with pytest.raises(ValueError):
        generator.validate_user(user)


def test_existing_user():
    assert generator.validate_user(USER) == USER


def test_missing_bot(tmp_path):
    with pytest.raises(ValueError, match="localdex_bot.py"):
        generator.render_service(tmp_path, USER)


def test_missing_venv(tmp_path):
    (tmp_path / "localdex_bot.py").touch()

    with pytest.raises(ValueError, match="virtual environment"):
        generator.render_service(tmp_path, USER)


@pytest.mark.parametrize(
    "value",
    ["bad\npath", "bad\rpath", "bad\tpath", "bad\x00path"],
)
def test_control_characters_rejected(value):
    with pytest.raises(ValueError):
        generator.quote_systemd(value)


def test_independent_installations(tmp_path):
    first = make_installation(tmp_path, "dex-one")
    second = make_installation(tmp_path, "dex-two")

    first_unit = generator.render_service(first, USER)
    second_unit = generator.render_service(second, USER)

    assert str(first) in first_unit
    assert str(second) not in first_unit
    assert str(second) in second_unit
    assert str(first) not in second_unit


def test_default_service_name(tmp_path):
    root = make_installation(tmp_path, "portabledex")

    result = subprocess.run(
        [
            sys.executable,
            str(root / "scripts/generate_service.py"),
        ],
        cwd="/",
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert str(root) in result.stdout


def test_inherited_hermes_home_ignored(tmp_path):
    root = make_installation(tmp_path, "portabledex")

    result = subprocess.run(
        [
            sys.executable,
            str(root / "scripts/generate_service.py"),
        ],
        env={
            **os.environ,
            "HERMES_HOME": "/foreign/hermes",
            "KAM_HOME": "/foreign/kam",
        },
        capture_output=True,
        text=True,
        check=True,
    )

    assert "/foreign/" not in result.stdout
    assert "HERMES_HOME" not in result.stdout
    assert "KAM_HOME" not in result.stdout


def test_working_directory_plain_absolute_path():
    assert generator.working_directory_value(
        "/opt/portabledex"
    ) == "/opt/portabledex"


def test_working_directory_spaces():
    assert generator.working_directory_value(
        "/opt/Trading Instance 01"
    ) == "/opt/Trading Instance 01"


def test_working_directory_percent():
    assert generator.working_directory_value(
        "/opt/dex%test"
    ) == "/opt/dex%%test"


def test_working_directory_dollar():
    assert generator.working_directory_value(
        "/opt/dex$test"
    ) == "/opt/dex$test"


@pytest.mark.parametrize(
    "value",
    [
        "relative/path",
        "/opt/bad\npath",
        "/opt/bad\rpath",
        "/opt/bad\tpath",
        "/opt/bad\x00path",
        "/opt/trailing-space ",
        "/opt/back\\\\slash",
    ],
)
def test_invalid_working_directory(value):
    with pytest.raises(ValueError):
        generator.working_directory_value(value)


def test_executable_dollar_preserved():
    assert generator.quote_systemd(
        "/opt/dex$test/.venv/bin/python",
        executable=True,
    ) == '"/opt/dex$test/.venv/bin/python"'


def test_argument_dollar_escaped():
    assert generator.quote_systemd(
        "/opt/dex$test/localdex_bot.py"
    ) == '"/opt/dex$$test/localdex_bot.py"'


def test_executable_percent_escaped():
    assert generator.quote_systemd(
        "/opt/dex%test/.venv/bin/python",
        executable=True,
    ) == '"/opt/dex%%test/.venv/bin/python"'
