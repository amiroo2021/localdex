#!/usr/bin/env bash
set -euo pipefail
umask 077

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$ROOT"

echo "Installation directory: $ROOT"

PYTHON_BIN="${PYTHON_BIN:-python3}"

SERVICE_NAME=""
SERVICE_USER=""
GENERATE_SERVICES=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        --service-name)
            if [ "$#" -lt 2 ] || [ -z "$2" ] || [ "$GENERATE_SERVICES" -eq 1 ]; then
                echo "Invalid or repeated --service-name" >&2
                exit 2
            fi
            SERVICE_NAME="$2"
            GENERATE_SERVICES=1
            shift 2
            ;;
        --service-user)
            if [ "$#" -lt 2 ] || [ -z "$2" ] || [ -n "$SERVICE_USER" ]; then
                echo "Invalid or repeated --service-user" >&2
                exit 2
            fi
            SERVICE_USER="$2"
            shift 2
            ;;
        --help|-h)
            echo "Usage: bash install_dependencies.sh [--service-name NAME] [--service-user USER]"
            echo "Without arguments, install dependencies only."
            echo "With --service-name, also generate Telegram and WebTrade service files."
            echo "No systemd service is automatically installed or started."
            exit 0
            ;;
        *)
            echo "Unknown installer argument" >&2
            exit 2
            ;;
    esac
done

if [ -n "$SERVICE_USER" ] && [ "$GENERATE_SERVICES" -ne 1 ]; then
    echo "--service-user requires --service-name" >&2
    exit 2
fi

if [ "$GENERATE_SERVICES" -eq 1 ]; then
    if [ -z "$SERVICE_USER" ]; then
        SERVICE_USER="$(id -un)"
    fi

    "$PYTHON_BIN" - "$SERVICE_NAME" "$SERVICE_USER" <<'PY_SERVICE_VALIDATE'
import sys
from pathlib import Path
from paths import checked_path

sys.path.insert(0, str(Path.cwd() / "scripts"))

from generate_service import (
    validate_service_name,
    validate_user,
)

validate_service_name(sys.argv[1])
validate_user(sys.argv[2])

for filename in ("webtrade.py",):
    if not checked_path(filename).is_file():
        raise SystemExit(f"Required file missing: {filename}")

output = checked_path("systemd")

if output.exists() and not output.is_dir():
    raise SystemExit("Invalid service output directory")

print("Service generation arguments: OK")
PY_SERVICE_VALIDATE
fi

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
    goldenfib_data_dir,
    goldenfib_outputs_dir,
    goldenfib_jobs_dir,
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

# Prepare private backtest storage without creating databases.
for resolver in (
    goldenfib_data_dir,
    goldenfib_outputs_dir,
    goldenfib_jobs_dir,
):
    path = private_directory(resolver())
    info = path.stat()

    if info.st_uid != os.geteuid():
        raise SystemExit(
            "Backtest storage owner mismatch: "
            + str(path.relative_to(root))
        )

    if stat.S_IMODE(info.st_mode) != 0o700:
        raise SystemExit(
            "Backtest storage must have mode 0700: "
            + str(path.relative_to(root))
        )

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
from solders.keypair import Keypair
from telegram.ext import Application
from dotenv import dotenv_values

print("ApeX SDK: OK")
print("Lighter SDK: OK")
print("Hyperliquid SDK: OK")
print("PyNaCl: OK")

# Verify Pacifica's lazy signing dependency offline.
key = Keypair.from_seed(bytes(range(32)))
restored = Keypair.from_bytes(bytes(key))
message = b"LocalDex installer signing verification"
signature = key.sign_message(message)

if restored.pubkey() != key.pubkey():
    raise SystemExit("Pacifica keypair restoration failed")

if not signature.verify(key.pubkey(), message):
    raise SystemExit("Pacifica signature verification failed")

print("Pacifica solders signing: OK")
print("Telegram SDK: OK")
print("Python dotenv: OK")
PY

echo "=== Verify historical backtest dependencies ==="

.venv/bin/python - <<'PY_BACKTEST_VERIFY'
from importlib.metadata import version
from io import BytesIO

from PIL import Image

from plugins.backtest.GoldenFib.goldenfibo.backtest import (
    run_finite_backtest,
)
from plugins.backtest.service import cache_path
from paths import installation_root

if version("Pillow") != "13.0.0":
    raise SystemExit("Unexpected Pillow version")

if not callable(run_finite_backtest):
    raise SystemExit("GoldenFib engine unavailable")

buffer = BytesIO()

Image.new("RGB", (32, 32), "white").save(
    buffer, format="JPEG"
)

buffer.seek(0)

with Image.open(buffer) as image:
    if image.format != "JPEG" or image.size != (32, 32):
        raise SystemExit("JPEG verification failed")

    image.load()

for kind in ("binance", "dukascopy", "aggtrade"):
    path = cache_path(kind)

    if not path.is_relative_to(installation_root()):
        raise SystemExit("Backtest cache outside installation")

print("GoldenFib historical engine: OK")
print("Pillow JPEG rendering: OK")
print("Portable backtest cache paths: OK")
PY_BACKTEST_VERIFY

echo "=== Dependency consistency report ==="

if ! .venv/bin/python -m pip check; then
    echo "WARNING: Dependency metadata conflicts require review."
fi

echo
echo "Dependency installation finished."
echo "Review .env before starting LocalDex."
if [ "$GENERATE_SERVICES" -eq 1 ]; then
    echo "=== Generate portable service definitions ==="

    "$PYTHON_BIN" - "$SERVICE_NAME" "$SERVICE_USER" <<'PY_SERVICE_GENERATE'
import sys
from pathlib import Path

from paths import (
    installation_root,
    checked_path,
    private_directory,
    atomic_write_text,
)

sys.path.insert(0, str(Path.cwd() / "scripts"))

from generate_service import (
    service_unit_name,
    render_service,
    render_webtrade_service,
)

root = installation_root()
name, user = sys.argv[1:3]

units = {
    service_unit_name(name): render_service(root, user),
    service_unit_name(name, webtrade=True):
        render_webtrade_service(root, user),
}

output = checked_path("systemd")

# Validate both targets before writing either file.
targets = {}

for filename, content in units.items():
    target = checked_path("systemd", filename)

    if target.exists():
        if not target.is_file():
            raise SystemExit("Invalid existing service file")

        if target.read_text(encoding="utf-8") != content:
            raise SystemExit(
                f"Existing service differs: {filename}; "
                "review and remove it before regeneration"
            )

    targets[target] = content

private_directory(output)

for target, content in targets.items():
    if not target.exists():
        atomic_write_text(target, content)

    print(f"Generated: {target}")

print("Service definitions are ready for manual installation.")
PY_SERVICE_GENERATE
fi

echo "No systemd service has been installed or started."
