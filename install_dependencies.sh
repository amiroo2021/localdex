#!/usr/bin/env bash
set -euo pipefail
umask 077

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$ROOT"

echo "Installation directory: $ROOT"

PYTHON_BIN="${PYTHON_BIN:-python3}"

"$PYTHON_BIN" - <<'PY'
import sys

if sys.version_info[:2] != (3, 12):
    raise SystemExit(
        "LocalDex requires Python 3.12 "
        "for the currently tested dependency set"
    )

print("Python version:", sys.version.split()[0])
PY

echo "=== Validate installation paths ==="

"$PYTHON_BIN" - <<'PY'
from pathlib import Path
import os
import stat

from paths import (
    installation_root,
    env_file,
    private_directory,
    checked_path,
)

root = installation_root()

for name in ("requirements.txt", "localdex_bot.py"):
    path = checked_path(name)
    if not path.is_file():
        raise SystemExit(f"Required file missing: {name}")

venv = checked_path(".venv")

if venv.exists() and not venv.is_dir():
    raise SystemExit("Invalid virtual environment directory")

env = env_file()

flags = (
    os.O_RDWR
    | os.O_CREAT
    | os.O_NOFOLLOW
    | os.O_NONBLOCK
    | os.O_CLOEXEC
)

fd = os.open(env, flags, 0o600)

try:
    info = os.fstat(fd)

    if not stat.S_ISREG(info.st_mode):
        raise SystemExit(".env must be a regular file")

    if info.st_nlink != 1:
        raise SystemExit(".env hardlinks are not permitted")

    os.fchmod(fd, 0o600)
finally:
    os.close(fd)

for name in ("journals", "logs", "cache", "data"):
    path = private_directory(checked_path(name))
    print(f"Storage ready: {path.relative_to(root)}")

print(".env ready; existing contents preserved")
PY

echo "=== Prepare local virtual environment ==="

if [ ! -x .venv/bin/python ]; then
    "$PYTHON_BIN" -m venv .venv
fi

.venv/bin/python - <<'PY'
import sys
from pathlib import Path

expected = Path.cwd() / ".venv"

if Path(sys.prefix).resolve() != expected.resolve():
    raise SystemExit("Unexpected virtual environment")

if sys.prefix == sys.base_prefix:
    raise SystemExit("Python is not running in a venv")

if sys.version_info[:2] != (3, 12):
    raise SystemExit("Existing venv requires Python 3.12")

print("Installation-local virtual environment: OK")
PY

echo "=== Install pinned dependencies ==="

.venv/bin/python -m pip install \
    --no-deps \
    -r requirements.txt

echo "=== Verify critical SDK imports ==="

.venv/bin/python - <<'PY'
from apexomni.http_private_sign import HttpPrivateRwaSign
from lighter import SignerClient
from hyperliquid.exchange import Exchange
from nacl.signing import SigningKey
from telegram.ext import Application
from dotenv import dotenv_values

print("ApeX SDK: OK")
print("Lighter SDK: OK")
print("Hyperliquid SDK: OK")
print("PyNaCl: OK")
print("Telegram SDK: OK")
print("Python dotenv: OK")
PY

echo "=== Dependency consistency report ==="

if ! .venv/bin/python -m pip check; then
    echo "WARNING: Dependency metadata conflicts require review."
fi

echo
echo "Dependency installation finished."
echo "Review .env before starting LocalDex."
echo "No systemd service has been installed or started."
