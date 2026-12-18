#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

REPOSITORY="https://github.com/amiroo2021/localdex.git"
DEFAULT_ROOT="/root/portabledex"

# Shared production checkout policy.
RUNTIME_EXCLUDED_DIRS=(
    "tests"
    "archive"
    "docs"
    "plugins/backtest/GoldenFib/tests"
    "plugins/backtest/GoldenFib/reference"
)

runtime_sparse_patterns() {
    printf '%s\n' '/*'

    local directory
    for directory in "${RUNTIME_EXCLUDED_DIRS[@]}"; do
        printf '!/%s/\n' "$directory"
    done
}

configure_runtime_checkout() {
    runtime_sparse_patterns |
        git sparse-checkout set --no-cone --stdin
}

runtime_checkout_is_clean() {
    [ "$(git config --bool core.sparseCheckout || true)" = true ] ||
        return 1

    [ "$(git config --bool core.sparseCheckoutCone || true)" = false ] ||
        return 1

    local actual expected directory

    actual="$(git sparse-checkout list)" || return 1
    expected="$(runtime_sparse_patterns)" || return 1

    [ "$actual" = "$expected" ] || return 1

    for directory in "${RUNTIME_EXCLUDED_DIRS[@]}"; do
        [ ! -e "$directory" ] || return 1
        [ ! -L "$directory" ] || return 1
    done

    return 0
}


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

# Require a verified revision from the public bootstrap.
TARGET_REVISION="${LOCALDEX_BOOTSTRAP_REVISION:-}"

if [[ ! "$TARGET_REVISION" =~ ^[0-9a-f]{40}$ ]]; then
    echo "STOP: Run the public install.sh bootstrap."
    exit 1
fi

# Completed installations use the unified upgrade path.
if [ "$RESUME" -eq 1 ]; then

    read -r -p "Existing service base name [$SERVICE_NAME]: " \
        EXISTING_SERVICE <&3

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

        echo "===== EXISTING INSTALLATION UPGRADE ====="

        cd "$INSTALL_ROOT"

        UNITS=("$TELEGRAM_UNIT" "$WEBTRADE_UNIT")

        for UNIT in "${UNITS[@]}"; do

            test "$(systemctl show "$UNIT" \
                -p LoadState --value)" = loaded

            test "$(systemctl show "$UNIT" \
                -p WorkingDirectory --value)" = "$INSTALL_ROOT"

            test "$(systemctl show "$UNIT" \
                -p User --value)" = root

            if [ "$UNIT" = "$TELEGRAM_UNIT" ]; then
                ENTRYPOINT=localdex_bot.py
            else
                ENTRYPOINT=webtrade.py
            fi

            EXEC_START="$(systemctl show "$UNIT" \
                -p ExecStart --value)"

            [[ "$EXEC_START" == *"$INSTALL_ROOT/.venv/bin/python"* ]]
            [[ "$EXEC_START" == *"$INSTALL_ROOT/$ENTRYPOINT"* ]]

            systemctl is-active --quiet "$UNIT" || {
                echo "STOP: Both services must be active."
                echo "Review the existing installation first."
                exit 1
            }

        done

        test "$(git branch --show-current)" = main
        test -z "$(git status --porcelain --untracked-files=no)"
        test -x .venv/bin/python
        test -f .env
        test ! -L .env
        test "$(stat -c '%h' .env)" = 1

        # Prevent concurrent installer upgrades.
        exec 9>"$(git rev-parse --absolute-git-dir)/portable-upgrade.lock"
        flock -n 9 || {
            echo "Another upgrade is already running."
            exit 1
        }

        OLD="$(git rev-parse HEAD)"

        git fetch --no-tags origin \
            refs/heads/main:refs/remotes/origin/main

        NEW="$(git rev-parse origin/main)"

        if [ "$NEW" != "$TARGET_REVISION" ]; then
            echo "GitHub main changed during installation."
            echo "Please rerun the standard installer command."
            exit 1
        fi

        echo "Current revision: $OLD"
        echo "Latest revision:  $NEW"

        if [ "$OLD" = "$NEW" ] &&
           runtime_checkout_is_clean; then

            echo "Installation is already up to date."
            echo "Production checkout is already clean."
            echo "No service restart required."
            exit 0
        fi

        git merge-base --is-ancestor "$OLD" "$NEW" || {
            echo "STOP: Update is not a verified fast-forward."
            exit 1
        }

        DEPENDENCIES_CHANGED=0

        if ! git diff --quiet "$OLD" "$NEW" -- \
            requirements.txt install_dependencies.sh; then
            DEPENDENCIES_CHANGED=1
        fi

        if [ "$DEPENDENCIES_CHANGED" -eq 1 ]; then
            command -v python3.12 >/dev/null
            test ! -L .venv

            if [ -e .venv.previous ] || [ -L .venv.previous ]; then
                test -d .venv.previous
                test ! -L .venv.previous
                test -f .venv.previous/pyvenv.cfg
            fi
        fi

        if git cat-file -e "$NEW:.env" 2>/dev/null; then
            echo "STOP: Target revision unexpectedly tracks .env."
            exit 1
        fi

        # Refuse newly tracked files that collide with local data.
        python3 - "$OLD" "$NEW" <<'PY_COLLISIONS'
import os
import subprocess
import sys

raw = subprocess.check_output([
    "git", "diff", "--no-renames", "--name-only",
    "--diff-filter=A", "-z", sys.argv[1], sys.argv[2]
])

for value in raw.split(b"\0"):
    if value and os.path.lexists(os.fsdecode(value)):
        raise SystemExit(
            "STOP: New tracked file conflicts with local storage."
        )
PY_COLLISIONS

        echo
        echo "Existing configuration and services will be preserved."
        if [ "$DEPENDENCIES_CHANGED" -eq 1 ]; then
            echo "Dependencies changed; a new environment will be prepared."
            echo "The existing environment will be retained for recovery."
        else
            echo "Dependencies unchanged; no reinstall required."
        fi
        echo "No certificate regeneration."
        echo "Development files will be excluded."
        echo
        echo "Ensure no ladder submission or backtest is running."

        read -r -p "Proceed with upgrade? [y/N]: " \
            ANSWER <&3

        case "$ANSWER" in
            y|Y|yes|YES) ;;
            *) echo "Upgrade cancelled."; exit 0 ;;
        esac

        ENV_HASH="$(sha256sum .env | awk '{print $1}')"

        # Existing SDK metadata conflicts must not block
        # source-only upgrades with unchanged dependencies.
        PIP_BASELINE="$({ .venv/bin/python -m pip check 2>&1 || true; } | LC_ALL=C sort)"

        RECOVERY_DIR=""

        rollback_upgrade() {
            local rc="${1:-1}"

            trap - ERR INT TERM
            set +e

            echo "Upgrade failed. Restoring previous source."

            if ! systemctl stop "${UNITS[@]}"; then
                echo "STOP: Unable to stop services safely."
                exit "$rc"
            fi

            for UNIT in "${UNITS[@]}"; do
                if [ "$(systemctl show "$UNIT" \
                    -p ActiveState --value)" != inactive ]; then
                    echo "STOP: Service did not stop safely: $UNIT"
                    exit "$rc"
                fi
            done

            if [ -n "$RECOVERY_DIR" ] &&
               [ -d "$RECOVERY_DIR/original" ]; then

                if [ -e .venv ] || [ -L .venv ]; then
                    mv -- .venv "$RECOVERY_DIR/failed" || exit "$rc"
                fi

                mv -- "$RECOVERY_DIR/original" .venv || exit "$rc"

                echo "Previous Python environment restored."
            fi

            if git reset --keep "$OLD" &&
               test "$(git rev-parse HEAD)" = "$OLD" &&
               test "$(sha256sum .env | awk '{print $1}')" = "$ENV_HASH"; then

                systemctl start "${UNITS[@]}"

                for UNIT in "${UNITS[@]}"; do
                    systemctl is-active --quiet "$UNIT" ||
                        echo "Manual service recovery required: $UNIT"
                done

                echo "Previous source restored."

            else
                echo "Automatic rollback could not complete."
                echo "Manual recovery required."
            fi

            exit "$rc"
        }

        trap 'rollback_upgrade $?' ERR
        trap 'rollback_upgrade 130' INT
        trap 'rollback_upgrade 143' TERM

        echo "Stopping existing services..."
        systemctl stop "${UNITS[@]}"

        for UNIT in "${UNITS[@]}"; do
            test "$(systemctl show "$UNIT" \
                -p ActiveState --value)" = inactive
        done

        if [ "$OLD" != "$NEW" ]; then
            git merge --ff-only --no-overwrite-ignore "$NEW"
        fi

        configure_runtime_checkout
        runtime_checkout_is_clean

        test "$(git rev-parse HEAD)" = "$NEW"
        test "$(sha256sum .env | awk '{print $1}')" = "$ENV_HASH"
        test -z "$(git status --porcelain --untracked-files=no)"

        if [ "$DEPENDENCIES_CHANGED" -eq 1 ]; then

            echo "===== PREPARE REPLACEMENT DEPENDENCIES ====="

            RECOVERY_DIR="$(mktemp -d "$INSTALL_ROOT/.upgrade-env.XXXXXXXX")"
            chmod 700 "$RECOVERY_DIR"

            mv -- .venv "$RECOVERY_DIR/original"

            PYTHON_BIN=python3.12 bash install_dependencies.sh

            test -x .venv/bin/python

            echo "Replacement dependency environment validated."

        else

            PIP_AFTER="$({ .venv/bin/python -m pip check 2>&1 || true; } | LC_ALL=C sort)"

            if [ "$PIP_AFTER" != "$PIP_BASELINE" ]; then
                echo "STOP: Dependency validation changed during upgrade."
                printf '%s\n' "$PIP_AFTER"
                false
            fi

            if [ "$PIP_AFTER" != "No broken requirements found." ]; then
                echo "WARNING: Pre-existing dependency diagnostics unchanged."
                printf '%s\n' "$PIP_AFTER"
            else
                echo "Dependency validation passed."
            fi

        fi

        test "$(sha256sum .env | awk '{print $1}')" = "$ENV_HASH"

        .venv/bin/python webtrade.py --check-config

        .venv/bin/python - <<'PY_UPGRADE'
import importlib
from pathlib import Path

root = Path.cwd().resolve()

adapters = sorted(
    Path("plugins/trade/agents").glob("x_*_agent.py")
)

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

        if [ "$OLD" != "$NEW" ]; then
            git update-ref refs/localdex/previous "$OLD"
        fi

        trap - ERR INT TERM

        if [ -n "$RECOVERY_DIR" ] &&
           [ -d "$RECOVERY_DIR/original" ]; then

            if [ -d .venv.previous ]; then
                mv -- .venv.previous "$RECOVERY_DIR/older"
            fi

            mv -- "$RECOVERY_DIR/original" .venv.previous

            rm -rf -- "$RECOVERY_DIR"

            echo "One previous Python environment retained."
        fi

        echo
        echo "===== PORTABLE UPGRADE COMPLETE ====="
        echo "Installation: $INSTALL_ROOT"
        echo "Revision: $(git rev-parse HEAD)"
        echo "Existing configuration preserved."
        echo "Existing systemd definitions preserved."
        echo "No full installation backup created."
        echo "No test trades submitted."

        exit 0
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

    test "$(git -C "$INSTALL_ROOT" rev-parse origin/main)" = "$TARGET_REVISION"

    git -C "$INSTALL_ROOT" merge --ff-only --no-overwrite-ignore "$TARGET_REVISION"

elif [ "$PRECONFIGURED" -eq 1 ]; then

    echo "Installing source alongside existing configuration."

    chmod 600 "$INSTALL_ROOT/.env"

    ENV_HASH="$(sha256sum "$INSTALL_ROOT/.env" | awk '{print $1}')"

    git -C "$INSTALL_ROOT" init -b main
    git -C "$INSTALL_ROOT" remote add origin "$REPOSITORY"
    git -C "$INSTALL_ROOT" fetch --depth 1 origin main

    test "$(git -C "$INSTALL_ROOT" rev-parse origin/main)" = "$TARGET_REVISION"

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

    git clone --depth 1 --branch main --single-branch \
        "$REPOSITORY" "$INSTALL_ROOT"

fi

cd "$INSTALL_ROOT"

if [ "$(git rev-parse HEAD)" != "$TARGET_REVISION" ]; then
    echo "STOP: GitHub main changed during installation."
    echo "Rerun the standard installer command."
    exit 1
fi

echo "===== CONFIGURE PRODUCTION CHECKOUT ====="

configure_runtime_checkout
runtime_checkout_is_clean || {
    echo "STOP: Production checkout policy verification failed."
    exit 1
}

test -f localdex_bot.py
test -f webtrade.py
test -f paths.py
test -f requirements.txt
test -f install_dependencies.sh
test -f scripts/install_runtime.sh
test -d plugins/trade
test -d plugins/tradespot
test -d plugins/backtest/GoldenFib/goldenfibo

echo "Production checkout configured."
echo "Development tests, archives, documentation and legacy research excluded."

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
