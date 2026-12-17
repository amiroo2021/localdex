"""Offline WebTrade subprocess lifecycle qualification."""

import os
import shutil
import socket
import subprocess
import sys
import time
import venv
import sysconfig
import dotenv

from http.client import HTTPConnection
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent


def available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def make_installation(tmp_path, name, port):
    root = tmp_path / name
    root.mkdir()

    for filename in ("webtrade.py", "paths.py", "webtrade_tls.py"):
        shutil.copy2(ROOT / filename, root / filename)

    shutil.copytree(
        ROOT / 'plugins',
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

    scripts = root / "scripts"
    scripts.mkdir()

    shutil.copy2(
        ROOT / "scripts/generate_service.py",
        scripts / "generate_service.py",
    )

    (root / "localdex_bot.py").write_text(
        'raise RuntimeError("Telegram must not start")\n'
    )

    # A Python executable symlink alone is not a virtual
    # environment. Create a real isolated environment without pip.
    local_venv = root / ".venv"

    venv.EnvBuilder(
        with_pip=False,
        symlinks=True,
        system_site_packages=False,
    ).create(local_venv)

    local_python = local_venv / "bin" / "python"

    probe = subprocess.run(
        [
            str(local_python),
            "-c",
            "import sysconfig; print(sysconfig.get_path('purelib'))",
        ],
        cwd="/",
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )

    site_packages = Path(probe.stdout.strip())

    assert site_packages.resolve().is_relative_to(
        local_venv.resolve()
    )

    # Copy the actual installed dependency, not a mock.
    dotenv_source = Path(dotenv.__file__).resolve().parent

    shutil.copytree(
        dotenv_source,
        site_packages / "dotenv",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )

    dependency_check = subprocess.run(
        [
            str(local_python),
            "-c",
            "import sys, dotenv; print(sys.prefix); print(dotenv.__file__)",
        ],
        cwd="/",
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )

    prefix, module = dependency_check.stdout.splitlines()

    assert Path(prefix).resolve() == local_venv.resolve()

    assert Path(module).resolve().is_relative_to(
        local_venv.resolve()
    )

    home = root / "test-home"
    home.mkdir()

    env = root / ".env"

    env.write_text(
        "WEB_HOST=127.0.0.1\n"
        f"WEB_PORT={port}\n"
        "WEB_PASSWORD=synthetic-lifecycle-password\n"
        "WEB_HINT=Lifecycle test\n"
    )

    env.chmod(0o600)

    return root


def process_environment(root):
    return {
        "HOME": str(root / "test-home"),
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PYTHONNOUSERSITE": "1",
        "PYTHONUNBUFFERED": "1",
        "WEB_PASSWORD": "foreign-password",
        "WEB_PORT": "1",
        "HERMES_HOME": "/foreign/hermes",
        "KAM_HOME": "/foreign/kam",
    }


def command(root, *args):
    return [
        str(root / ".venv/bin/python"),
        "-u",
        str(root / "webtrade.py"),
        *args,
    ]


def check_config(root):
    return subprocess.run(
        command(root, "--check-config"),
        cwd="/",
        env=process_environment(root),
        capture_output=True,
        text=True,
        timeout=10,
    )


def request(port, path="/login"):
    connection = HTTPConnection(
        "127.0.0.1", port, timeout=2
    )

    try:
        connection.request("GET", path)
        response = connection.getresponse()

        return (
            response.status,
            response.read().decode("utf-8"),
        )
    finally:
        connection.close()


def start(root, port):
    process = subprocess.Popen(
        command(root),
        cwd="/",
        env=process_environment(root),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    deadline = time.monotonic() + 10

    try:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise AssertionError(
                    "WebTrade exited during startup: "
                    + process.communicate()[0]
                )

            try:
                status, body = request(port)

                if status == 200 and "WebTrade" in body:
                    return process

            except OSError:
                pass

            time.sleep(0.05)

        raise AssertionError(
            "WebTrade did not become ready"
        )

    except BaseException:
        stop(process)
        raise


def stop(process):
    if process.poll() is None:
        process.terminate()

    try:
        output, _ = process.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        output, _ = process.communicate(timeout=5)
        raise AssertionError(
            "WebTrade required forced termination"
        )

    return output


@pytest.mark.parametrize(
    "name",
    [
        "mydex",
        "portabledex",
        "Trading Instance 01",
        "dex%test",
        "dex$test",
        "交易系统",
    ],
)
def test_relocated_webtrade_lifecycle(tmp_path, name):
    port = available_port()

    root = make_installation(tmp_path, name, port)

    result = check_config(root)

    assert result.returncode == 0, result.stderr
    assert f"127.0.0.1:{port}" in result.stdout
    assert "synthetic-lifecycle-password" not in result.stdout
    assert "foreign-password" not in result.stdout

    process = start(root, port)

    try:
        status, body = request(port)

        assert status == 200
        assert "WebTrade" in body

        status, _ = request(port, "/futures")

        assert status in (302, 303)

    finally:
        output = stop(process)

    assert process.poll() is not None
    assert "synthetic-lifecycle-password" not in output
    assert "foreign-password" not in output

    with pytest.raises(OSError):
        request(port)

    restarted = start(root, port)

    try:
        assert request(port)[0] == 200
    finally:
        stop(restarted)


def test_independent_webtrade_processes(tmp_path):
    first_port = available_port()
    first = make_installation(
        tmp_path, "mydex", first_port
    )

    first_process = start(first, first_port)

    try:
        second_port = available_port()
        assert second_port != first_port

        second = make_installation(
            tmp_path, "portabledex", second_port
        )

        second_process = start(second, second_port)

        try:
            assert request(first_port)[0] == 200
            assert request(second_port)[0] == 200

            stop(first_process)

            assert request(second_port)[0] == 200

            with pytest.raises(OSError):
                request(first_port)

            first_process = start(first, first_port)

            assert request(first_port)[0] == 200
            assert request(second_port)[0] == 200

        finally:
            stop(second_process)

    finally:
        stop(first_process)


@pytest.mark.parametrize(
    "configuration",
    [
        "WEB_PASSWORD=\n",
        "WEB_PASSWORD=test\nWEB_PORT=0\n",
        "WEB_PASSWORD=test\nWEB_PORT=65536\n",
        "WEB_PASSWORD=test\nWEB_PORT=invalid\n",
        "WEB_PASSWORD=test\nWEB_HOST=invalid\n",
    ],
)
def test_invalid_configuration_rejected(
    tmp_path, configuration
):
    port = available_port()

    root = make_installation(
        tmp_path, "mydex", port
    )

    (root / ".env").write_text(configuration)

    result = check_config(root)

    assert result.returncode == 2, (
        result.stdout + result.stderr
    )

    assert "WebTrade configuration error:" in result.stderr
    assert "ModuleNotFoundError" not in result.stderr
    assert "Traceback" not in result.stderr

    result = subprocess.run(
        command(root),
        cwd="/",
        env=process_environment(root),
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 2, (
        result.stdout + result.stderr
    )

    assert "WebTrade configuration error:" in result.stderr
    assert "ModuleNotFoundError" not in result.stderr
    assert "Traceback" not in result.stderr


def test_port_collision_fails_without_stopping_first(
    tmp_path
):
    port = available_port()

    first = make_installation(
        tmp_path, "mydex", port
    )

    second = make_installation(
        tmp_path, "portabledex", port
    )

    process = start(first, port)

    try:
        result = subprocess.run(
            command(second),
            cwd="/",
            env=process_environment(second),
            capture_output=True,
            text=True,
            timeout=10,
        )

        assert result.returncode == 1, (
            result.stdout + result.stderr
        )

        assert "WebTrade server error:" in result.stderr
        assert "Address already in use" in result.stderr
        assert "ModuleNotFoundError" not in result.stderr

        assert request(port)[0] == 200

    finally:
        stop(process)


def test_config_check_does_not_bind_port(tmp_path):
    port = available_port()

    root = make_installation(
        tmp_path, "mydex", port
    )

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))
        sock.listen()

        result = check_config(root)

        assert result.returncode == 0


def test_configuration_preserved_across_restart(tmp_path):
    port = available_port()

    root = make_installation(
        tmp_path, "mydex", port
    )

    original = (root / ".env").read_bytes()

    for _ in range(2):
        process = start(root, port)

        try:
            assert request(port)[0] == 200
        finally:
            stop(process)

    assert (root / ".env").read_bytes() == original
