#!/usr/bin/env bash

set -euo pipefail

REPOSITORY="amiroo2021/localdex"
API="https://api.github.com/repos/${REPOSITORY}"
RAW="https://raw.githubusercontent.com/${REPOSITORY}"

echo "========================================"
echo "     PortableDex Universal Installer"
echo "========================================"

if [ "$(id -u)" -ne 0 ]; then
    echo "Please run this installer as root."
    exit 1
fi

for COMMAND in curl python3 mktemp; do
    command -v "$COMMAND" >/dev/null || {
        echo "Required command unavailable: $COMMAND"
        exit 1
    }
done

WORK="$(mktemp -d /tmp/localdex-bootstrap.XXXXXXXX)"
chmod 700 "$WORK"

trap 'rm -rf -- "$WORK"' EXIT

echo
echo "Resolving latest GitHub main revision..."

curl -fsSL \
    --retry 3 \
    --connect-timeout 15 \
    --max-time 60 \
    -H "Cache-Control: no-cache" \
    -H "Accept: application/vnd.github+json" \
    "${API}/commits/main?request=$(date +%s%N)" \
    -o "$WORK/revision.json"

REVISION="$(python3 - "$WORK/revision.json" <<'PY'
import json
import re
import sys

with open(sys.argv[1]) as f:
    data = json.load(f)

sha = data.get("sha", "")

if not re.fullmatch(r"[0-9a-f]{40}", sha):
    raise SystemExit("Invalid GitHub revision.")

print(sha)
PY
)"

echo "Latest revision: $REVISION"

echo
echo "Downloading current installation engine..."

curl -fsSL \
    --retry 3 \
    --connect-timeout 15 \
    --max-time 60 \
    "${RAW}/${REVISION}/scripts/install_portable.sh" \
    -o "$WORK/install_portable.sh"

curl -fsSL \
    --retry 3 \
    --connect-timeout 15 \
    --max-time 60 \
    -H "Accept: application/vnd.github+json" \
    "${API}/contents/scripts/install_portable.sh?ref=${REVISION}" \
    -o "$WORK/metadata.json"

python3 - "$WORK/install_portable.sh" "$WORK/metadata.json" <<'PY'
import hashlib
import json
import sys
from pathlib import Path

payload = Path(sys.argv[1]).read_bytes()
metadata = json.loads(Path(sys.argv[2]).read_text())

actual = hashlib.sha1(
    f"blob {len(payload)}\0".encode() + payload
).hexdigest()

if metadata.get("sha") != actual:
    raise SystemExit("Installation engine integrity check failed.")

if metadata.get("type") != "file":
    raise SystemExit("Unexpected installation engine type.")

print("Installation engine integrity verified.")
PY

bash -n "$WORK/install_portable.sh"

echo
echo "Starting latest installation engine..."

export LOCALDEX_BOOTSTRAP_REVISION="$REVISION"

bash "$WORK/install_portable.sh" "$@"
