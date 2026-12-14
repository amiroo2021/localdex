#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

REPOSITORY="https://github.com/amiroo2021/localdex.git"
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
    "lost+found",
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


RESUME=0
PRECONFIGURED=0

if [ -e "$INSTALL_ROOT" ]; then
    if [ ! -d "$INSTALL_ROOT" ]; then
        echo "Installation path is not a directory."
        exit 1
    fi

    if [ -n "$(ls -A -- "$INSTALL_ROOT")" ]; then

        if [ -d "$INSTALL_ROOT/.git" ] &&
           [ -f "$INSTALL_ROOT/install_dependencies.sh" ] &&
           [ -f "$INSTALL_ROOT/scripts/install_runtime.sh" ]; then

            EXISTING_REMOTE="$(git -C "$INSTALL_ROOT" \
                remote get-url origin 2>/dev/null || true)"

            case "$EXISTING_REMOTE" in
                https://github.com/amiroo2021/localdex.git|\
                https://github.com/amiroo2021/localdex|\
                git@github.com:amiroo2021/localdex.git)
                    ;;
                *)
                    echo "Unrecognized repository."
                    exit 1
                    ;;
            esac

            if [ -n "$(git -C "$INSTALL_ROOT" status \
                --porcelain --untracked-files=no)" ]; then
                echo "Existing source contains local modifications."
                echo "Refusing to overwrite them."
                exit 1
            fi

            RESUME=1

            echo "Existing PortableDex installation detected."
            echo "Installation will resume without deleting files."

        elif [ -f "$INSTALL_ROOT/.env" ] &&
             [ ! -L "$INSTALL_ROOT/.env" ] &&
             [ "$(find "$INSTALL_ROOT" -mindepth 1 -maxdepth 1 ! -name .env -printf x)" = "" ]; then

            PRECONFIGURED=1

            echo "Existing configuration-only directory detected."
            echo "The existing .env will be preserved."

        else
            echo "Unrelated nonempty directory detected."
            echo "Existing files have been preserved."
            exit 1
        fi
    fi
fi

for UNIT in \
    "$SERVICE_NAME.service" \
    "$SERVICE_NAME-webtrade.service"
do
    if systemctl cat "$UNIT" >/dev/null 2>&1 ||
       systemctl is-active --quiet "$UNIT"; then
        echo "Existing service detected: $UNIT"
        echo "Choose another service name."
        exit 1
    fi
done

echo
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
echo

read -r -p "Proceed with installation? [Y/n]: " \
    ANSWER <&3

case "${ANSWER:-y}" in
    y|Y|yes|YES) ;;
    *) echo "Installation cancelled."; exit 0 ;;
esac

echo "===== PREPARE GITHUB ACCESS ====="

export DEBIAN_FRONTEND=noninteractive

apt-get update

apt-get install -y --no-install-recommends \
    ca-certificates \
    git \
    curl

echo "===== CLONE APPLICATION ====="

mkdir -p -- "$(dirname "$INSTALL_ROOT")"


if [ "$RESUME" -eq 1 ]; then

    echo "Updating interrupted installation."

    git -C "$INSTALL_ROOT" fetch origin main
    git -C "$INSTALL_ROOT" merge --ff-only origin/main

elif [ "$PRECONFIGURED" -eq 1 ]; then

    echo "Installing source alongside existing configuration."

    chmod 600 "$INSTALL_ROOT/.env"

    ENV_HASH="$(sha256sum "$INSTALL_ROOT/.env" | awk '{print $1}')"

    git -C "$INSTALL_ROOT" init -b main
    git -C "$INSTALL_ROOT" remote add origin "$REPOSITORY"
    git -C "$INSTALL_ROOT" fetch origin main

    if git -C "$INSTALL_ROOT" cat-file -e origin/main:.env 2>/dev/null; then
        echo "STOP: Repository unexpectedly tracks .env."
        exit 1
    fi

    git -C "$INSTALL_ROOT" checkout -b main \
        --track origin/main

    test "$(sha256sum "$INSTALL_ROOT/.env" | awk '{print $1}')" = "$ENV_HASH"

    git -C "$INSTALL_ROOT" check-ignore -q .env

    echo "Existing .env preserved byte-for-byte."

else

    git clone --branch main --single-branch \
        "$REPOSITORY" "$INSTALL_ROOT"

fi

cd "$INSTALL_ROOT"

echo "Installed source revision:"
git log -1 --oneline

test -f scripts/install_runtime.sh

bash scripts/install_runtime.sh \
    --service-name "$SERVICE_NAME" <&3

echo
echo "===== BOOTSTRAP COMPLETE ====="
echo "Installation directory: $INSTALL_ROOT"
echo "Telegram service: $SERVICE_NAME.service"
echo "WebTrade service: $SERVICE_NAME-webtrade.service"
