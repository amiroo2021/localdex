#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

REPOSITORY="https://github.com/amiroo2021/localdex"
DEFAULT_ROOT="/root/portabledex"

if [ "${EUID}" -ne 0 ]; then
    echo "Run this installer as root or with sudo."
    exit 1
fi

if [ ! -r /dev/tty ]; then
    echo "An interactive terminal is required."
    exit 1
fi

exec 3</dev/tty

echo
echo "========================================"
echo "     PortableDex Installation Wizard"
echo "========================================"
echo
echo "===== AUTOMATIC INSTALLATION DISCOVERY ====="

DISCOVERED=()

mapfile -d '' -t DISCOVERED < <(python3 - <<'PY_DISCOVERY'
import os
import re
import stat
import sys
from pathlib import Path

roots = ("/root", "/home", "/opt", "/srv")

keys = {
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_ALLOWED_USERS",
    "WEB_PASSWORD",
    "WEB_HINT",
    "WEB_PORT",
}

excluded = {
    "backup", "backups", "cache", "logs", "journals",
    "data", "node_modules", "venv", "__pycache__",
    "lost+found", "rollback", "rollbacks",
    "audit", "audits", "archive", "archives",
}

found = set()

for base in roots:
    if not os.path.isdir(base):
        continue

    for directory, dirs, files in os.walk(
        base, followlinks=False
    ):
        root = Path(directory)

        depth = len(root.relative_to(base).parts)

        dirs[:] = [
            name for name in dirs
            if not name.startswith(".")
            and name.lower() not in excluded
            and "backup" not in name.lower()
            and "rollback" not in name.lower()
            and not re.search(
                r"(?:^|[-_.])(?:dev|audit|archive)(?:$|[-_.])",
                name.lower(),
            )
            and not (root / name).is_symlink()
        ]

        if depth >= 5:
            dirs[:] = []

        if depth == 0 or ".env" not in files:
            continue

        candidate = root / ".env"

        try:
            info = candidate.lstat()

            if not stat.S_ISREG(info.st_mode):
                continue

            if info.st_nlink != 1:
                continue

            if info.st_size > 4 * 1024 * 1024:
                continue

            # Do not automatically install root services
            # into directories controlled by another user.
            for parent in (root, *root.parents):
                st = parent.lstat()

                if (
                    st.st_uid != 0
                    or st.st_mode & 0o022
                    or stat.S_ISLNK(st.st_mode)
                ):
                    break
            else:
                if info.st_uid != 0:
                    continue

                text = candidate.read_text(encoding="utf-8")

                present = set(re.findall(
                    r"(?m)^[ \t]*(?:export[ \t]+)?"
                    r"([A-Za-z_][A-Za-z0-9_]*)[ \t]*=",
                    text,
                ))

                matched = keys & present

                compatible = (
                    "TELEGRAM_BOT_TOKEN" in matched
                    and len(matched) >= 2
                ) or (
                    "WEB_PASSWORD" in matched
                    and "WEB_PORT" in matched
                )

                if compatible:
                    found.add(str(root))

        except (OSError, UnicodeError):
            continue

for path in sorted(found):
    sys.stdout.buffer.write(
        os.fsencode(path) + b"\0"
    )
PY_DISCOVERY
)

AUTO_DISCOVERED=0

case "${#DISCOVERED[@]}" in
    0)
        echo "No compatible configuration discovered."
        echo "Default: $DEFAULT_ROOT"

        read -r -p "Installation directory (Enter for default): " \
            INSTALL_ROOT <&3

        INSTALL_ROOT="${INSTALL_ROOT:-$DEFAULT_ROOT}"
        ;;

    1)
        INSTALL_ROOT="${DISCOVERED[0]}"
        AUTO_DISCOVERED=1
        echo "Existing configuration discovered:"
        echo "  $INSTALL_ROOT/.env"
        echo "Installation directory selected automatically."
        ;;

    *)
        echo "Multiple compatible configurations discovered:"

        for i in "${!DISCOVERED[@]}"; do
            printf '%s. %s\n' "$((i + 1))" "${DISCOVERED[$i]}"
        done

        echo "0. Specify a different installation directory"

        while true; do
            read -r -p "Select installation: " CHOICE <&3

            if [[ "$CHOICE" == "0" ]]; then
                read -r -p "Installation directory: " \
                    INSTALL_ROOT <&3

                INSTALL_ROOT="${INSTALL_ROOT:-$DEFAULT_ROOT}"
                break
            fi

            if [[ "$CHOICE" =~ ^[1-9][0-9]{0,5}$ ]] &&
               [ "$CHOICE" -le "${#DISCOVERED[@]}" ]; then

                INSTALL_ROOT="${DISCOVERED[$((CHOICE - 1))]}"
                AUTO_DISCOVERED=1
                break
            fi

            echo "Invalid selection."
        done
        ;;
esac

if [[ "$INSTALL_ROOT" != /* ]]; then
    echo "Please specify an absolute installation path."
    exit 1
fi

INSTALL_ROOT="$(realpath -m -- "$INSTALL_ROOT")"

case "$INSTALL_ROOT" in
    /|/root|/home|/opt|/usr|/etc|/var|/tmp|/bin|/sbin)
        echo "Choose a dedicated installation directory."
        exit 1
        ;;
esac

DEFAULT_SERVICE="$(basename "$INSTALL_ROOT")"

echo
echo "Default service name: $DEFAULT_SERVICE"

if [ "$AUTO_DISCOVERED" -eq 1 ]; then
    SERVICE_NAME="$DEFAULT_SERVICE"
    echo "Service name selected automatically: $SERVICE_NAME"
else
    read -r -p "Service name (Enter for default): " \
        SERVICE_NAME <&3

    SERVICE_NAME="${SERVICE_NAME:-$DEFAULT_SERVICE}"
fi

if [[ ! "$SERVICE_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,100}$ ]] ||
   [[ "$SERVICE_NAME" == *.service ]]; then
    echo "Invalid service name."
    exit 1
fi

echo
echo "===== SYSTEM PREFLIGHT ====="

source /etc/os-release

if [ "${ID:-}" != ubuntu ] ||
   [ "${VERSION_ID:-}" != 24.04 ]; then
    echo "Currently supported: Ubuntu 24.04."
    exit 1
fi

if [ "$(uname -m)" != x86_64 ]; then
    echo "Currently supported: x86_64."
    exit 1
fi

if [ "$(ps -p 1 -o comm=)" != systemd ]; then
    echo "A systemd-based server is required."
    exit 1
fi

# All source is fetched by immutable commit; no Git network operations.
TARGET_REVISION="${LOCALDEX_BOOTSTRAP_REVISION:-}"
WORK="${LOCALDEX_BOOTSTRAP_WORK:-}"
if [[ ! "$TARGET_REVISION" =~ ^[0-9a-f]{40}$ ]] ||
   [ ! -f "$WORK/runtime_deploy.py" ] || [ ! -f "$WORK/tree.json" ]; then
    echo "STOP: Run the public install.sh bootstrap."
    exit 1
fi

RESUME=0
PRECONFIGURED=0

if [ -e "$INSTALL_ROOT" ]; then
    test -d "$INSTALL_ROOT"
    if [ -n "$(ls -A -- "$INSTALL_ROOT")" ]; then
        if [ -f "$INSTALL_ROOT/.portable-runtime.json" ] ||
           [ -f "$INSTALL_ROOT/.portable-runtime-pending.json" ] ||
           { [ -d "$INSTALL_ROOT/.git" ] &&
             [ -f "$INSTALL_ROOT/install_dependencies.sh" ] &&
             [ -f "$INSTALL_ROOT/scripts/install_runtime.sh" ]; }; then
            RESUME=1
            echo "Existing PortableDex installation detected."
        elif [ -f "$INSTALL_ROOT/.env" ] &&
             [ ! -L "$INSTALL_ROOT/.env" ] &&
             [ "$(find "$INSTALL_ROOT" -mindepth 1 -maxdepth 1 ! -name .env -printf x)" = "" ]; then
            PRECONFIGURED=1
            echo "Existing configuration-only directory detected."
        else
            echo "Unrelated nonempty directory detected. Existing files preserved."
            exit 1
        fi
    fi
fi

# The lock lives outside the application tree and works before fresh install.
LOCK_ID="$(printf '%s' "$INSTALL_ROOT" | sha256sum | awk '{print $1}')"
exec 9>"/run/lock/portable-runtime-$LOCK_ID.lock"
flock -n 9 || { echo "Another installer is already running."; exit 1; }

deploy() {
    python3 "$WORK/runtime_deploy.py" "$1" "$INSTALL_ROOT" "$WORK" "$TARGET_REVISION"
}

# Existing service ownership and layout checks are unchanged.
UPGRADE=0
if [ "$RESUME" -eq 1 ]; then
    read -r -p "Existing service base name [$SERVICE_NAME]: " EXISTING_SERVICE <&3
    SERVICE_NAME="${EXISTING_SERVICE:-$SERVICE_NAME}"
    if [[ ! "$SERVICE_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,100}$ ]] ||
       [[ "$SERVICE_NAME" == *.service ]]; then
        echo "Invalid service name."
        exit 1
    fi
    TELEGRAM_UNIT="$SERVICE_NAME.service"
    WEBTRADE_UNIT="$SERVICE_NAME-webtrade.service"
    if systemctl cat "$TELEGRAM_UNIT" >/dev/null 2>&1 ||
       systemctl cat "$WEBTRADE_UNIT" >/dev/null 2>&1; then
        UPGRADE=1
        UNITS=("$TELEGRAM_UNIT" "$WEBTRADE_UNIT")
        for UNIT in "${UNITS[@]}"; do
            test "$(systemctl show "$UNIT" -p LoadState --value)" = loaded
            test "$(systemctl show "$UNIT" -p WorkingDirectory --value)" = "$INSTALL_ROOT"
            test "$(systemctl show "$UNIT" -p User --value)" = root
            if [ "$UNIT" = "$TELEGRAM_UNIT" ]; then
                ENTRYPOINT=localdex_bot.py
            else
                ENTRYPOINT=webtrade.py
            fi
            EXEC_START="$(systemctl show "$UNIT" -p ExecStart --value)"
            [[ "$EXEC_START" == *"$INSTALL_ROOT/.venv/bin/python"* ]]
            [[ "$EXEC_START" == *"$INSTALL_ROOT/$ENTRYPOINT"* ]]
            # A pending deployment can be resumed with stopped services.
            if [ ! -f "$INSTALL_ROOT/.portable-runtime-pending.json" ]; then
                systemctl is-active --quiet "$UNIT" || {
                    echo "STOP: Both services must be active before a normal upgrade."
                    exit 1
                }
            fi
        done
        test -x "$INSTALL_ROOT/.venv/bin/python"
        test ! -L "$INSTALL_ROOT/.venv"
        test -f "$INSTALL_ROOT/.env"
        test ! -L "$INSTALL_ROOT/.env"
        test "$(stat -c '%h' "$INSTALL_ROOT/.env")" = 1
    fi
fi

if [ "$UPGRADE" -eq 0 ] &&
   [ "$TARGET_REVISION" != "${LOCALDEX_BOOTSTRAP_ENGINE_REVISION:-$TARGET_REVISION}" ]; then
    echo "Historical deployment is only supported for existing service recovery."
    exit 1
fi

if [ "$UPGRADE" -eq 0 ]; then
    for UNIT in "$SERVICE_NAME.service" "$SERVICE_NAME-webtrade.service"; do
        if systemctl cat "$UNIT" >/dev/null 2>&1 ||
           systemctl is-active --quiet "$UNIT"; then
            echo "Existing service detected: $UNIT"
            exit 1
        fi
    done
fi

# Stage and hash-check only missing or changed runtime files before stopping
# services. The temporary download directory is removed by install.sh.
echo "===== PREPARE INCREMENTAL RUNTIME DEPLOYMENT ====="
deploy prepare
read -r OLD CHANGE_COUNT REMOVE_COUNT DEPENDENCIES_CHANGED LEGACY WAS_PENDING < <(deploy summary)
echo "Current revision: $OLD"
echo "Target revision:  $TARGET_REVISION"
echo "Files to update:  $CHANGE_COUNT"
echo "Managed obsolete files to remove: $REMOVE_COUNT"

if [ "$UPGRADE" -eq 1 ] &&
   [ "$CHANGE_COUNT" -eq 0 ] && [ "$REMOVE_COUNT" -eq 0 ] &&
   [ "$DEPENDENCIES_CHANGED" -eq 0 ] && [ "$LEGACY" -eq 0 ] &&
   [ "$WAS_PENDING" -eq 0 ]; then
    if [ "$OLD" != "$TARGET_REVISION" ]; then
        # A development-only commit can advance the revision without
        # altering a single runtime byte or restarting the services.
        deploy begin
        deploy apply
        deploy finalize
        echo "Runtime revision metadata updated: $TARGET_REVISION"
    fi
    echo "Installation is already up to date. No service restart required."
    exit 0
fi

if [ "$LEGACY" -eq 1 ]; then
    echo "This will convert the existing production Git checkout into a runtime deployment."
    echo "After successful validation, its local .git directory will be removed."
    echo "Do NOT migrate a development Git repository."
    if [ "$WAS_PENDING" -eq 0 ]; then
        read -r -p "Type MIGRATE to authorize conversion: " MIGRATE <&3
        if [ "$MIGRATE" != MIGRATE ]; then
            echo "Migration cancelled."
            exit 0
        fi
    fi
fi

if [ "$DEPENDENCIES_CHANGED" -eq 1 ]; then
    if [ "$UPGRADE" -eq 1 ]; then command -v python3.12 >/dev/null; fi
    echo "Dependencies will be installed/updated in the existing virtual environment."
else
    echo "Dependencies unchanged; no reinstall required."
fi
echo "No source backup or replacement virtual environment will be created."
echo "Persistent configuration, journals and databases are not managed source."
echo "A failure after deployment begins requires retry/recovery from GitHub."

if [ "$UPGRADE" -eq 1 ]; then
    echo "Existing systemd definitions and HTTPS configuration will be preserved."
    echo "Ensure no ladder submission or backtest is running."
    read -r -p "Proceed with upgrade? [y/N]: " ANSWER <&3
    case "$ANSWER" in
        y|Y|yes|YES) ;;
        *) echo "Upgrade cancelled."; exit 0 ;;
    esac

    cd "$INSTALL_ROOT"
    ENV_HASH="$(sha256sum .env | awk '{print $1}')"

    failed_upgrade() {
        local rc="${1:-1}"
        trap - ERR INT TERM
        set +e
        systemctl stop "${UNITS[@]}" || echo "WARNING: Unable to stop both services; inspect service state."
        echo "Upgrade incomplete. No local backup was created."
        echo "The pending deployment metadata has been preserved."
        echo "Rerun the universal installer to finish the update."
        echo "The previous revision was: $OLD"
        echo "For recovery, redeploy a supported known-good GitHub revision."
        echo "Services remain stopped until deployment validation succeeds."
        exit "$rc"
    }

    deploy begin
    trap 'failed_upgrade $?' ERR
    trap 'failed_upgrade 130' INT
    trap 'failed_upgrade 143' TERM
    systemctl stop "${UNITS[@]}"
    for UNIT in "${UNITS[@]}"; do
        test "$(systemctl show "$UNIT" -p ActiveState --value)" = inactive
    done

    deploy apply
    test "$(sha256sum .env | awk '{print $1}')" = "$ENV_HASH"

    if [ "$DEPENDENCIES_CHANGED" -eq 1 ]; then
        command -v python3.12 >/dev/null
        PIP_NO_CACHE_DIR=1 PYTHON_BIN=python3.12 bash install_dependencies.sh
    fi

    test "$(sha256sum .env | awk '{print $1}')" = "$ENV_HASH"
    .venv/bin/python webtrade.py --check-config

    .venv/bin/python - <<'PY_UPGRADE'
import importlib
from pathlib import Path

root = Path.cwd().resolve()
adapters = sorted(Path("plugins/trade/agents").glob("x_*_agent.py"))
assert adapters, "No exchange adapters found"
for path in adapters:
    name = ".".join(path.with_suffix("").parts)
    module = importlib.import_module(name)
    assert Path(module.__file__).resolve().is_relative_to(root)

import localdex_bot
assert localdex_bot.TOKEN
assert localdex_bot.ALLOWED_USERS
print("Exchange adapter imports:", len(adapters))
print("Telegram configuration valid")
PY_UPGRADE

    systemctl start "${UNITS[@]}"
    sleep 5
    for UNIT in "${UNITS[@]}"; do
        systemctl is-active --quiet "$UNIT"
    done
    deploy finalize
    trap - ERR INT TERM

    echo "===== PORTABLE UPGRADE COMPLETE ====="
    echo "Installation: $INSTALL_ROOT"
    echo "Revision: $TARGET_REVISION"
    echo "Existing configuration and systemd definitions preserved."
    echo "No source or virtual environment backup created."
    echo "No test trades submitted."
    exit 0
fi

echo "===== INSTALLATION SUMMARY ====="
echo "Directory: $INSTALL_ROOT"
echo "Telegram: $SERVICE_NAME.service"
echo "WebTrade: $SERVICE_NAME-webtrade.service"
echo "Repository: $REPOSITORY"
echo "Operating system: $PRETTY_NAME"
echo "WebTrade: public HTTPS by default"
echo "An explicit WEB_HTTPS=0 retains private HTTP."
echo "Public HTTPS requires reachable TCP port 80"
echo "and the configured WebTrade port."
read -r -p "Proceed with installation? [Y/n]: " ANSWER <&3
case "${ANSWER:-y}" in
    y|Y|yes|YES) ;;
    *) echo "Installation cancelled."; exit 0 ;;
esac

ENV_HASH=""
if [ -f "$INSTALL_ROOT/.env" ]; then
    test ! -L "$INSTALL_ROOT/.env"
    test "$(stat -c '%h' "$INSTALL_ROOT/.env")" = 1
    ENV_HASH="$(sha256sum "$INSTALL_ROOT/.env" | awk '{print $1}')"
fi
deploy begin
deploy apply
cd "$INSTALL_ROOT"
if [ -n "$ENV_HASH" ]; then
    test "$(sha256sum .env | awk '{print $1}')" = "$ENV_HASH"
fi

PIP_NO_CACHE_DIR=1 bash scripts/install_runtime.sh --service-name "$SERVICE_NAME" <&3
deploy finalize
echo "===== BOOTSTRAP COMPLETE ====="
echo "Installation: $INSTALL_ROOT"
echo "Revision: $TARGET_REVISION"
echo "Telegram service: $SERVICE_NAME.service"
echo "WebTrade service: $SERVICE_NAME-webtrade.service"
