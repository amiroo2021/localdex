#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$ROOT"

SERVICE_NAME="$(basename "$ROOT")"

usage() {
    echo "Usage: sudo bash scripts/install_runtime.sh [--service-name NAME]"
    echo "Supported OS: Ubuntu 24.04"
    echo "Installs dependencies, configuration and portable services."
    echo "Existing credentials are preserved."
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --service-name)
            if [ "$#" -lt 2 ] || [ -z "$2" ]; then
                echo "Missing service name." >&2
                exit 2
            fi
            SERVICE_NAME="$2"
            shift 2
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            echo "Unknown argument: $1" >&2
            usage
            exit 2
            ;;
    esac
done

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this installer as root or with sudo." >&2
    exit 1
fi

if [[ ! "$SERVICE_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,100}$ ]] ||
   [[ "$SERVICE_NAME" == *.service ]]; then
    echo "Invalid base service name." >&2
    exit 1
fi

echo "===== SYSTEM PREFLIGHT ====="

test -r /etc/os-release
source /etc/os-release

if [ "${ID:-}" != ubuntu ] ||
   [ "${VERSION_ID:-}" != 24.04 ]; then
    echo "Unsupported Linux distribution."
    echo "Currently supported: Ubuntu 24.04."
    exit 1
fi

ARCH="$(uname -m)"

if [ "$ARCH" != x86_64 ]; then
    echo "Unsupported architecture: $ARCH"
    echo "Currently qualified target: x86_64."
    exit 1
fi

if [ "$(ps -p 1 -o comm=)" != systemd ]; then
    echo "A systemd-based Linux server is required."
    exit 1
fi

for FILE in \
    install_dependencies.sh \
    requirements.txt \
    localdex_bot.py \
    webtrade.py \
    paths.py \
    scripts/generate_service.py
do
    test -f "$FILE" || {
        echo "Missing required file: $FILE"
        exit 1
    }
done

AVAILABLE_KB="$(df -Pk "$ROOT" | awk 'NR==2 {print $4}')"

if [ "$AVAILABLE_KB" -lt 2097152 ]; then
    echo "At least 2 GiB free disk space is required."
    exit 1
fi

echo "Installation directory: $ROOT"
echo "Service name: $SERVICE_NAME"
echo "Operating system: $PRETTY_NAME"
echo "Architecture: $ARCH"

free -h
df -h "$ROOT"

echo "===== EXISTING SERVICE CHECK ====="

for UNIT in \
    "$SERVICE_NAME.service" \
    "$SERVICE_NAME-webtrade.service"
do
    if systemctl is-active --quiet "$UNIT"; then
        echo "STOP: $UNIT is already running."
        echo "Do not modify dependencies of a running installation."
        exit 1
    fi

    if systemctl cat "$UNIT" >/dev/null 2>&1; then
        echo "STOP: $UNIT already exists."
        echo "Existing service requires manual review."
        exit 1
    fi
done


echo "===== AUTOMATIC MEMORY PREPARATION ====="

RAM_KB=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)
SWAP_KB=$(awk '/^SwapTotal:/ {print $2}' /proc/meminfo)

if [ "$SWAP_KB" -gt 0 ]; then

    echo "Existing swap preserved."

elif [ "$RAM_KB" -le 4194304 ]; then

    SWAP_PATH="/swapfile"

    if [ "$RAM_KB" -le 1048576 ]; then
        SWAP_GB=2
    else
        SWAP_GB=4
    fi

    AVAILABLE=$(df -B1 --output=avail / | tail -1)

    # Preserve at least 2 GiB for application installation.
    if [ "$AVAILABLE" -lt "$(( (SWAP_GB + 2) * 1073741824 ))" ]; then
        SWAP_GB=2
    fi

    if [ "$AVAILABLE" -lt 4294967296 ]; then
        echo "Insufficient disk space for safe swap creation."
        exit 1
    fi

    if [ -e "$SWAP_PATH" ] || [ -L "$SWAP_PATH" ]; then

        echo "Existing inactive swap file detected."
        echo "Refusing to overwrite it."
        exit 1

    fi

    echo "Creating ${SWAP_GB} GiB persistent swap."

    (
        umask 077
        fallocate -l "${SWAP_GB}G" "$SWAP_PATH"
    )

    chmod 600 "$SWAP_PATH"

    mkswap "$SWAP_PATH"
    swapon "$SWAP_PATH"

    cp -a /etc/fstab \
        "/etc/fstab.backup.$(date +%Y%m%d-%H%M%S)"

    if ! grep -Eq '^[[:space:]]*/swapfile[[:space:]]' /etc/fstab; then
        printf '\n/swapfile none swap sw 0 0\n' >> /etc/fstab
    fi

    echo "Persistent swap enabled."

else

    echo "Physical RAM exceeds 4 GiB."
    echo "Automatic swap creation not required."

fi

free -h
swapon --show
df -h /


echo "===== INSTALL SYSTEM PACKAGES ====="

export DEBIAN_FRONTEND=noninteractive

apt-get update

apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    python3.12 \
    python3.12-venv \
    python3.12-dev \
    build-essential \
    pkg-config \
    libssl-dev \
    libffi-dev \
    libsodium-dev \
    iproute2

echo "===== PYTHON VALIDATION ====="

python3.12 --version

echo "===== INSTALL APPLICATION DEPENDENCIES ====="

PYTHON_BIN=python3.12 \
    bash install_dependencies.sh \
    --service-name "$SERVICE_NAME" \
    --service-user root

echo "===== VERIFY ALL EXCHANGE ADAPTERS ====="

.venv/bin/python - <<'PY'
import importlib
from pathlib import Path

root = Path.cwd().resolve()

adapters = sorted(
    Path("plugins/trade/agents").glob("x_*_agent.py")
)

if len(adapters) != 26:
    raise SystemExit(
        f"Expected 26 adapters, found {len(adapters)}"
    )

for path in adapters:
    name = ".".join(path.with_suffix("").parts)
    module = importlib.import_module(name)

    if not Path(module.__file__).resolve().is_relative_to(root):
        raise SystemExit(f"Non-local adapter import: {name}")

    print("PASS", path.stem)

print("All 26 exchange adapter imports passed.")
PY

echo "===== VERIFY SHARED LADDER AND FRONTENDS ====="

.venv/bin/python - <<'PY'
import importlib
from pathlib import Path

root = Path.cwd().resolve()

for name in (
    "plugins.trade.ladder_math",
    "localdex_bot",
    "webtrade",
):
    module = importlib.import_module(name)

    if not Path(module.__file__).resolve().is_relative_to(root):
        raise SystemExit(f"Non-local module import: {name}")

    print("PASS", name)

adapters = sorted(
    Path("plugins/trade/agents").glob("x_*_agent.py")
)

shared = [
    p for p in adapters
    if "ladder_math" in p.read_text()
]

if len(shared) != 22:
    raise SystemExit(
        f"Expected 22 shared ladder adapters, found {len(shared)}"
    )

print("Shared ladder adapter inventory: 22")
PY

echo "===== VALIDATE GENERATED SERVICES ====="

systemd-analyze verify \
    "systemd/$SERVICE_NAME.service" \
    "systemd/$SERVICE_NAME-webtrade.service"


echo
echo "===== CONFIGURE APPLICATION ====="

echo "You can import an existing .env file"
echo "containing your exchange credentials."
echo "Use a dedicated Telegram bot token for this installation."
echo

CONFIG_ARGS=()

if [ -f .env ] && [ ! -L .env ]; then
    echo "Installation-local .env found."
    echo "Existing configuration will be reused."
else
    read -r -p "Existing .env path (Enter to configure manually): " ENV_SOURCE

    if [ -n "$ENV_SOURCE" ]; then
        CONFIG_ARGS+=(--env-file "$ENV_SOURCE")
    fi
fi

.venv/bin/python scripts/configure_installation.py \
    "${CONFIG_ARGS[@]}"

echo "===== SELECT WEBTRADE ACCESS MODE ====="

echo "1. Private HTTP through SSH tunnel (default)"
echo "2. Public HTTPS using a trusted IP certificate"

ACCESS_MODE="$(.venv/bin/python - <<'PY_MODE'
from dotenv import dotenv_values
from paths import env_file

values = dotenv_values(env_file(), interpolate=False)
mode = (values.get("WEB_HTTPS") or "").strip().lower()

if mode in ("1", "true", "yes"):
    print("2")
elif mode in ("0", "false", "no"):
    print("1")
elif not mode:
    print("")
else:
    raise SystemExit("Invalid WEB_HTTPS configuration.")
PY_MODE
)"

if [ -n "$ACCESS_MODE" ]; then
    echo "Existing WebTrade access preference reused."
else
    read -r -p "WebTrade access mode [1]: " ACCESS_MODE
fi

case "${ACCESS_MODE:-1}" in
    1)
        .venv/bin/python - <<'PY_PRIVATE'
from paths import env_file, read_private_text, atomic_write_text

target = env_file()
original = read_private_text(target)

atomic_write_text(
    target,
    original.rstrip("\n")
    + "\nWEB_HTTPS=0\nWEB_HOST=127.0.0.1\n",
)

print("Private HTTP restricted to loopback.")
PY_PRIVATE
        ;;
    2)
        bash scripts/setup_https.sh "$SERVICE_NAME"
        ;;
    *)
        echo "Invalid WebTrade access mode."
        exit 1
        ;;
esac

echo "===== VALIDATE WEBTRADE CONFIGURATION ====="

.venv/bin/python webtrade.py --check-config

echo "===== VALIDATE TELEGRAM CONFIGURATION ====="

.venv/bin/python - <<'PY_CONFIG'
import localdex_bot

if not localdex_bot.TOKEN:
    raise SystemExit("Missing Telegram bot token")

if not localdex_bot.ALLOWED_USERS:
    raise SystemExit("Missing authorized Telegram users")

print("Telegram configuration: OK")
PY_CONFIG

echo
echo "===== INSTALL SYSTEMD SERVICES ====="

UNITS=(
    "$SERVICE_NAME.service"
    "$SERVICE_NAME-webtrade.service"
)

# Validate both destinations before installing either unit.
for UNIT in "${UNITS[@]}"; do
    SOURCE="$ROOT/systemd/$UNIT"
    TARGET="/etc/systemd/system/$UNIT"

    test -f "$SOURCE"

    if [ -e "$TARGET" ] || [ -L "$TARGET" ] ||
       systemctl cat "$UNIT" >/dev/null 2>&1; then
        echo "Existing systemd unit detected: $UNIT"
        echo "Refusing to overwrite existing services."
        exit 1
    fi
done

systemd-analyze verify \
    "$ROOT/systemd/$SERVICE_NAME.service" \
    "$ROOT/systemd/$SERVICE_NAME-webtrade.service"

for UNIT in "${UNITS[@]}"; do
    install -m 644 \
        "$ROOT/systemd/$UNIT" \
        "/etc/systemd/system/$UNIT"
done

systemctl daemon-reload

echo
echo "Both service definitions have been installed."
echo "Starting Telegram requires a unique bot token."
echo "Do not reuse a token already polling on another server."
echo

read -r -p "Enable and start both services? [Y/n]: " START

case "${START:-y}" in
    y|Y|yes|YES)
        systemctl enable --now "${UNITS[@]}"
        ;;
    *)
        echo "Services installed but not enabled or started."
        echo "Start them manually when ready:"
        echo "systemctl enable --now ${UNITS[*]}"
        exit 0
        ;;
esac

echo "===== SERVICE HEALTH CHECK ====="

sleep 5

for UNIT in "${UNITS[@]}"; do
    if ! systemctl is-active --quiet "$UNIT"; then
        echo "Service failed to become active: $UNIT"
        echo "Inspect locally using:"
        echo "journalctl -u $UNIT -n 50 --no-pager"
        exit 1
    fi

    systemctl show "$UNIT" \
        --property=Id,ActiveState,SubState,MainPID,NRestarts
done

echo "===== WEBTRADE TRANSPORT CHECK ====="

WEB_PORT="$(.venv/bin/python - <<'PY_PORT'
from dotenv import dotenv_values
from paths import env_file

values = dotenv_values(env_file(), interpolate=False)
print(int(values.get("WEB_PORT") or "9001"))
PY_PORT
)"

WEB_URL="$(.venv/bin/python - <<'PY_URL'
from webtrade import WebConfig

config = WebConfig.load()

if config.https:
    if not config.public_ip:
        raise SystemExit("Missing WEB_PUBLIC_IP")
    print(f"https://{config.public_ip}:{config.port}")
else:
    print(f"http://127.0.0.1:{config.port}")
PY_URL
)"

CURL_ARGS=(--noproxy '*')

if [[ "$WEB_URL" == https://* ]]; then
    PUBLIC_IP="${WEB_URL#https://}"
    PUBLIC_IP="${PUBLIC_IP%:*}"

    CURL_ARGS+=(
        --connect-to
        "$PUBLIC_IP:$WEB_PORT:127.0.0.1:$WEB_PORT"
    )
fi

HTTP_CODE=""

for ATTEMPT in $(seq 1 15); do
    HTTP_CODE="$(curl "${CURL_ARGS[@]}" \
        --silent \
        --output /dev/null \
        --write-out '%{http_code}' \
        --max-time 3 \
        "$WEB_URL/" || true)"

    case "$HTTP_CODE" in
        200|302|303|401|403)
            break
            ;;
    esac

    sleep 2
done

case "$HTTP_CODE" in
    200|302|303|401|403)
        echo "WebTrade response: $HTTP_CODE"
        ;;
    *)
        echo "WebTrade HTTP verification failed: $HTTP_CODE"
        exit 1
        ;;
esac

echo
echo "========================================"
echo "     PortableDex Installation Complete"
echo "========================================"
echo
echo "Installation directory: $ROOT"
echo "Telegram service: $SERVICE_NAME.service"
echo "WebTrade service: $SERVICE_NAME-webtrade.service"
echo "WebTrade port: $WEB_PORT"
echo "Python: $(.venv/bin/python --version)"
echo "Git revision: $(git rev-parse --short HEAD)"
echo
echo "Telegram commands:"
echo "  /trade"
echo "  /tradespot"
echo
if [[ "$WEB_URL" == https://* ]]; then
    echo "Public WebTrade HTTPS access:"
    echo "  $WEB_URL"
else
    echo "WebTrade access through SSH tunnel:"
    echo "  ssh -N -L $WEB_PORT:127.0.0.1:$WEB_PORT root@SERVER_IP"
    echo "Then open:"
    echo "  http://localhost:$WEB_PORT"
fi

echo
echo "Service management:"
echo "  systemctl status $SERVICE_NAME"
echo "  systemctl status $SERVICE_NAME-webtrade"
echo
echo "No test trades were submitted."
echo "No firewall changes were made."
