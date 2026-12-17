"""Process-level portability and configuration validation."""

import os
import shutil
import subprocess
import sys

from pathlib import Path

import pytest

import webtrade as W


SOURCE_ROOT = Path(W.__file__).resolve().parent


@pytest.fixture
def installation(tmp_path):
    def create(name, config):
        root = tmp_path / name
        root.mkdir()

        for filename in ("webtrade.py", "paths.py", "webtrade_tls.py"):
            shutil.copy2(
                SOURCE_ROOT / filename,
                root / filename,
            )

        shutil.copytree(
            SOURCE_ROOT / 'plugins',
            root / 'plugins',
            ignore=lambda directory, names: [
                name for name in names
                if not (
                    (Path(directory) / name).is_dir()
                    and name not in {
                        '__pycache__', '.git', '.venv',
                        'cache', 'caches', 'data',
                        'outputs', 'jobs', 'logs',
                    }
                    or name.endswith('.py')
                )
            ],
        )

        env = root / ".env"
        env.write_text(config, encoding="utf-8")
        env.chmod(0o600)

        return root

    return create


def run_config(root, cwd, extra_env=None):
    env = {
        "PATH": os.environ.get(
            "PATH", "/usr/bin:/bin"
        ),
        "HOME": str(cwd),
        "LANG": "C.UTF-8",
        "PYTHONNOUSERSITE": "1",
    }

    env.update(extra_env or {})

    return subprocess.run(
        [
            sys.executable,
            str(root / "webtrade.py"),
            "--check-config",
        ],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


@pytest.mark.parametrize(
    "name",
    [
        "localdex",
        "portabledex",
        "mydex",
        "another-installation",
        "installation with spaces",
    ],
)
def test_portable_installation(
    installation, tmp_path, name
):
    root = installation(
        name,
        "WEB_PASSWORD=synthetic-secret\n"
        "WEB_HINT=synthetic-hint\n",
    )

    elsewhere = tmp_path / "unrelated-working-directory"
    elsewhere.mkdir()

    result = run_config(root, elsewhere)

    assert result.returncode == 0, result.stderr
    assert "WebTrade configuration valid" in result.stdout
    assert "0.0.0.0:9001" in result.stdout
    assert "synthetic-secret" not in result.stdout
    assert "synthetic-secret" not in result.stderr
    assert "synthetic-hint" not in result.stdout
    assert "synthetic-hint" not in result.stderr


def test_configuration_isolation(
    installation, tmp_path
):
    first = installation(
        "mydex",
        "WEB_PASSWORD=first-secret\n"
        "WEB_HOST=127.0.0.1\n"
        "WEB_PORT=9011\n",
    )

    second = installation(
        "portabledex",
        "WEB_PASSWORD=second-secret\n"
        "WEB_HOST=0.0.0.0\n"
        "WEB_PORT=9012\n",
    )

    first_result = run_config(first, second)
    second_result = run_config(second, first)

    assert first_result.returncode == 0
    assert second_result.returncode == 0

    assert "127.0.0.1:9011" in first_result.stdout
    assert "0.0.0.0:9012" in second_result.stdout

    for result in (first_result, second_result):
        assert "first-secret" not in result.stdout
        assert "second-secret" not in result.stdout
        assert "first-secret" not in result.stderr
        assert "second-secret" not in result.stderr


def test_os_environment_cannot_override(
    installation, tmp_path
):
    root = installation(
        "mydex",
        "WEB_PASSWORD=local-secret\n"
        "WEB_PORT=9015\n"
        "WEB_HOST=127.0.0.1\n",
    )

    result = run_config(
        root,
        tmp_path,
        {
            "WEB_PASSWORD": "external-secret",
            "WEB_PORT": "9999",
            "WEB_HOST": "0.0.0.0",
            "HERMES_HOME": str(tmp_path / "external"),
        },
    )

    assert result.returncode == 0
    assert "127.0.0.1:9015" in result.stdout
    assert "9999" not in result.stdout
    assert "local-secret" not in result.stdout
    assert "external-secret" not in result.stdout


def test_external_password_cannot_enable_server(
    installation, tmp_path
):
    root = installation(
        "mydex",
        "WEB_HINT=example\n",
    )

    result = run_config(
        root,
        tmp_path,
        {"WEB_PASSWORD": "external-secret"},
    )

    assert result.returncode == 2
    assert "WEB_PASSWORD" in result.stderr
    assert "external-secret" not in result.stderr


def test_missing_env_fails_closed(
    installation, tmp_path
):
    root = installation("mydex", "")
    (root / ".env").unlink()

    result = run_config(
        root,
        tmp_path,
        {"WEB_PASSWORD": "external-secret"},
    )

    assert result.returncode != 0
    assert "external-secret" not in result.stderr


def test_unrelated_env_not_loaded(
    installation, tmp_path
):
    root = installation("mydex", "")

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    (elsewhere / ".env").write_text(
        "WEB_PASSWORD=unrelated-secret\n",
        encoding="utf-8",
    )

    result = run_config(root, elsewhere)

    assert result.returncode != 0
    assert "unrelated-secret" not in result.stderr


def test_invalid_configuration_no_secret_leak(
    installation, tmp_path
):
    root = installation(
        "mydex",
        "WEB_PASSWORD=synthetic-secret\n"
        "WEB_PORT=99999\n",
    )

    result = run_config(root, tmp_path)

    assert result.returncode == 2
    assert "WEB_PORT" in result.stderr
    assert "synthetic-secret" not in result.stderr
    assert "synthetic-secret" not in result.stdout
