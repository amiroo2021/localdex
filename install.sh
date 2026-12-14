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
echo "Where do you want to install PortableDex?"
echo "Default: $DEFAULT_ROOT"

read -r -p "Installation directory (Enter for default): " \
    INSTALL_ROOT <&3

INSTALL_ROOT="${INSTALL_ROOT:-$DEFAULT_ROOT}"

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

read -r -p "Service name (Enter for default): " \
    SERVICE_NAME <&3

SERVICE_NAME="${SERVICE_NAME:-$DEFAULT_SERVICE}"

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
