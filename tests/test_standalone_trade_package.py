import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_package_initializer_has_no_runtime_side_effects():
    source = (
        ROOT / "plugins/trade/__init__.py"
    ).read_text()

    tree = ast.parse(source)

    assert len(tree.body) == 1
    assert isinstance(tree.body[0], ast.Expr)
    assert isinstance(tree.body[0].value, ast.Constant)
    assert isinstance(tree.body[0].value.value, str)


@pytest.mark.parametrize(
    "legacy_name",
    [
        "register",
        "registered_commands",
        "_resolve_hermes_home",
        "_load_installed_capabilities",
        "_installed_capabilities",
        "_handle_trade_slash",
        "_handle_tradespot_slash",
        "_handle_backtest_slash",
        "_handle_fibolearn_slash",
    ],
)
def test_legacy_registration_removed(legacy_name):
    import plugins.trade

    assert not hasattr(plugins.trade, legacy_name)


def test_package_import_ignores_external_manifest(tmp_path):
    foreign = tmp_path / "foreign-hermes"
    manifest = foreign / "kam" / "install_state.json"

    manifest.parent.mkdir(parents=True)

    original = '{"capabilities":{"trade":false}}'
    manifest.write_text(original)

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import plugins.trade; "
                "assert not hasattr(plugins.trade, 'register'); "
                "print('standalone import OK')"
            ),
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "HERMES_HOME": str(foreign),
            "KAM_HOME": str(foreign),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert "standalone import OK" in result.stdout
    assert manifest.read_text() == original


def test_package_import_without_legacy_environment(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import plugins.trade; print('OK')",
        ],
        cwd=ROOT,
        env={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "PYTHONNOUSERSITE": "1",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "OK"
    assert list(tmp_path.iterdir()) == []
