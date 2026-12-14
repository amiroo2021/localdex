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


# WebTrade service portability and isolation.


@pytest.mark.parametrize(
    "name",
    [
        "localdex",
        "portabledex",
        "mydex",
        "dextrade",
        "trading",
        "dex-2",
        "dex_3",
        "MyDex",
        "mydex.service",
    ],
)
def test_webtrade_unit_names(name):
    base = name.removesuffix(".service")

    assert generator.service_unit_name(name) == (
        f"{base}.service"
    )

    assert generator.service_unit_name(
        name, webtrade=True
    ) == f"{base}-webtrade.service"


@pytest.mark.parametrize(
    "name",
    [
        "",
        "../mydex",
        "bad name",
        "bad@name",
        "bad\nname",
        "bad;name",
        "a" * 129,
    ],
)
def test_webtrade_invalid_unit_names(name):
    with pytest.raises(ValueError):
        generator.service_unit_name(
            name, webtrade=True
        )


def make_webtrade_installation(tmp_path, name):
    root = make_installation(tmp_path, name)

    (root / "webtrade.py").write_text(
        "# Synthetic WebTrade entrypoint; never executed\n"
    )

    return root


@pytest.mark.parametrize(
    "name",
    [
        "localdex",
        "portabledex",
        "mydex",
        "dextrade",
        "Trading Instance 01",
        "交易系统",
        "dex%test",
        "dex$test",
    ],
)
def test_relocated_webtrade_service(tmp_path, name):
    root = make_webtrade_installation(tmp_path, name)

    result = subprocess.run(
        [
            sys.executable,
            str(root / "scripts/generate_service.py"),
            "--name",
            "custom-dex",
            "--user",
            USER,
            "--webtrade",
        ],
        cwd="/",
        capture_output=True,
        text=True,
        check=True,
    )

    content = result.stdout

    python = generator.quote_systemd(
        str(root / ".venv/bin/python"),
        executable=True,
    )

    script = generator.quote_systemd(
        str(root / "webtrade.py")
    )

    assert (
        f"ExecStartPre={python} -u {script} --check-config"
        in content
    )

    assert f"ExecStart={python} -u {script}\n" in content

    assert (
        "WorkingDirectory="
        + generator.working_directory_value(str(root))
    ) in content

    assert f"User={USER}" in content
    assert "UMask=0077" in content
    assert "Restart=on-failure" in content
    assert "RestartSec=10" in content
    assert "TimeoutStopSec=180" in content
    assert "NoNewPrivileges=true" in content
    assert "StartLimitBurst=5" in content

    assert "HERMES_HOME" not in content
    assert "KAM_HOME" not in content
    assert "localdex_bot.py" not in content
    assert "EnvironmentFile=" not in content
    assert "WEB_PASSWORD" not in content
    assert "Requires=" not in content
    assert "PartOf=" not in content
    assert "BindsTo=" not in content

    unit = tmp_path / "custom-dex-webtrade.service"
    unit.write_text(content)

    verification = subprocess.run(
        ["systemd-analyze", "verify", str(unit)],
        capture_output=True,
        text=True,
    )

    assert verification.returncode == 0, (
        verification.stdout + verification.stderr
    )


def test_webtrade_missing_entrypoint(tmp_path):
    root = make_installation(tmp_path, "mydex")

    with pytest.raises(ValueError, match="webtrade.py"):
        generator.render_webtrade_service(root, USER)


def test_webtrade_missing_venv(tmp_path):
    (tmp_path / "webtrade.py").touch()

    with pytest.raises(
        ValueError, match="virtual environment"
    ):
        generator.render_webtrade_service(tmp_path, USER)


def test_webtrade_independent_installations(tmp_path):
    first = make_webtrade_installation(
        tmp_path, "mydex"
    )

    second = make_webtrade_installation(
        tmp_path, "portabledex"
    )

    first_unit = generator.render_webtrade_service(
        first, USER
    )

    second_unit = generator.render_webtrade_service(
        second, USER
    )

    assert str(first) in first_unit
    assert str(second) not in first_unit

    assert str(second) in second_unit
    assert str(first) not in second_unit


def test_telegram_and_webtrade_independent(tmp_path):
    root = make_webtrade_installation(tmp_path, "mydex")

    telegram = generator.render_service(root, USER)
    webtrade = generator.render_webtrade_service(
        root, USER
    )

    assert "localdex_bot.py" in telegram
    assert "webtrade.py" not in telegram

    assert "webtrade.py" in webtrade
    assert "localdex_bot.py" not in webtrade

    assert "RestartForceExitStatus=75" in telegram
    assert "RestartForceExitStatus=75" not in webtrade

    assert "PartOf=" not in webtrade
    assert "BindsTo=" not in webtrade
    assert "Requires=" not in webtrade


@pytest.mark.parametrize("webtrade", [False, True])
def test_service_unit_name_cli(tmp_path, webtrade):
    root = make_webtrade_installation(tmp_path, "mydex")

    command = [
        sys.executable,
        str(root / "scripts/generate_service.py"),
        "--name",
        "custom-instance.service",
        "--unit-name",
    ]

    if webtrade:
        command.append("--webtrade")

    result = subprocess.run(
        command,
        cwd="/",
        capture_output=True,
        text=True,
        check=True,
    )

    expected = (
        "custom-instance-webtrade.service"
        if webtrade
        else "custom-instance.service"
    )

    assert result.stdout.strip() == expected


def test_webtrade_default_unit_name(tmp_path):
    root = make_webtrade_installation(
        tmp_path, "portabledex"
    )

    result = subprocess.run(
        [
            sys.executable,
            str(root / "scripts/generate_service.py"),
            "--webtrade",
            "--unit-name",
        ],
        cwd="/",
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == (
        "portabledex-webtrade.service"
    )


def test_webtrade_credentials_not_embedded(tmp_path):
    root = make_webtrade_installation(tmp_path, "mydex")

    (root / ".env").write_text(
        "WEB_PASSWORD=synthetic-secret\n"
        "WEB_PORT=9017\n"
        "API_SECRET=synthetic-api-secret\n"
    )

    content = generator.render_webtrade_service(
        root, USER
    )

    assert "synthetic-secret" not in content
    assert "synthetic-api-secret" not in content
    assert "9017" not in content
    assert "9001" not in content
    assert "WEB_PASSWORD" not in content
    assert "API_SECRET" not in content


def test_webtrade_foreign_environment_ignored(tmp_path):
    root = make_webtrade_installation(tmp_path, "mydex")

    result = subprocess.run(
        [
            sys.executable,
            str(root / "scripts/generate_service.py"),
            "--webtrade",
        ],
        cwd="/",
        env={
            **os.environ,
            "HERMES_HOME": "/foreign/hermes",
            "KAM_HOME": "/foreign/kam",
            "WEB_PASSWORD": "foreign-secret",
            "WEB_PORT": "9876",
        },
        capture_output=True,
        text=True,
        check=True,
    )

    assert "/foreign/" not in result.stdout
    assert "foreign-secret" not in result.stdout
    assert "9876" not in result.stdout
