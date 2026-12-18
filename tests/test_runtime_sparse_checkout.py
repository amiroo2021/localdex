"""Offline production sparse checkout regression tests."""

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

EXCLUDED = (
    "tests",
    "archive",
    "docs",
    "plugins/backtest/GoldenFib/tests",
    "plugins/backtest/GoldenFib/reference",
)

REQUIRED = (
    "localdex_bot.py",
    "localdex_adapter.py",
    "webtrade.py",
    "webtrade_tls.py",
    "paths.py",
    "requirements.txt",
    "install_dependencies.sh",
    "scripts/install_portable.sh",
    "scripts/install_runtime.sh",
    "scripts/configure_installation.py",
    "scripts/generate_service.py",
    "scripts/setup_https.sh",
    "scripts/migrate_journals.py",
    "plugins/exchange/exchange_aggregates.py",
    "plugins/exchange/web_routes.py",
    "plugins/backtest/GoldenFib/goldenfibo/simulation/sizing.py",
)


def run(*args, cwd):
    result = subprocess.run(
        args,
        cwd=cwd,
        text=True,
        capture_output=True,
        check=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    return result.stdout


def policy_file(tmp_path):
    source = (
        ROOT / "scripts/install_portable.sh"
    ).read_text()

    start = source.index("RUNTIME_EXCLUDED_DIRS=(")

    end = source.index(
        "\n}\n",
        source.index("runtime_checkout_is_clean()"),
    ) + 3

    policy = tmp_path / "policy.sh"
    policy.write_text(source[start:end])

    return policy


def clone_runtime(tmp_path):
    runtime = tmp_path / "runtime"

    run(
        "git",
        "clone",
        "--quiet",
        "--no-local",
        "--depth",
        "1",
        str(ROOT),
        str(runtime),
        cwd=tmp_path,
    )

    return runtime


def test_exact_sparse_patterns(tmp_path):
    policy = policy_file(tmp_path)

    output = run(
        "bash",
        "-c",
        'source "$1"; runtime_sparse_patterns',
        "bash",
        str(policy),
        cwd=tmp_path,
    )

    expected = ["/*"] + [
        f"!/{directory}/"
        for directory in EXCLUDED
    ]

    assert output.splitlines() == expected
    assert output.endswith("\n")


def test_actual_runtime_checkout(tmp_path):
    policy = policy_file(tmp_path)
    runtime = clone_runtime(tmp_path)

    command = (
        'set -euo pipefail; '
        'source "$1"; '
        'configure_runtime_checkout; '
        'runtime_checkout_is_clean'
    )

    for _ in range(2):
        run(
            "bash",
            "-c",
            command,
            "bash",
            str(policy),
            cwd=runtime,
        )

        for directory in EXCLUDED:
            assert not (runtime / directory).exists(), directory

        for filename in REQUIRED:
            assert (runtime / filename).is_file(), filename

        for pattern in (
            "test_*.py",
            "*_test.py",
            "conftest.py",
        ):
            assert not list(runtime.rglob(pattern))

        assert run(
            "git", "status", "--porcelain",
            cwd=runtime,
        ) == ""

    for directory in EXCLUDED:
        assert (ROOT / directory).is_dir()


def test_old_policy_requires_update(tmp_path):
    policy = policy_file(tmp_path)
    runtime = clone_runtime(tmp_path)

    run(
        "bash",
        "-c",
        """
        set -euo pipefail

        git sparse-checkout set --no-cone --stdin <<'EOF'
/*
!/tests/
!/archive/
!/plugins/backtest/GoldenFib/tests/
EOF

        source "$1"

        if runtime_checkout_is_clean; then
            echo "Old policy incorrectly accepted"
            exit 1
        fi

        configure_runtime_checkout
        runtime_checkout_is_clean
        """,
        "bash",
        str(policy),
        cwd=runtime,
    )

    for directory in EXCLUDED:
        assert not (runtime / directory).exists()

    for filename in REQUIRED:
        assert (runtime / filename).is_file()

    assert run(
        "git", "status", "--porcelain",
        cwd=runtime,
    ) == ""
