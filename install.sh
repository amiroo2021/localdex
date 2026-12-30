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

for COMMAND in curl python3 mktemp flock; do
    command -v "$COMMAND" >/dev/null || {
        echo "Required command unavailable: $COMMAND"
        exit 1
    }
done

WORK="$(mktemp -d /tmp/localdex-bootstrap.XXXXXXXX)"
chmod 700 "$WORK"
trap 'rm -rf -- "$WORK"' EXIT

# Optional explicit commit makes recovery possible without local backups.
REF="${LOCALDEX_INSTALL_REVISION:-main}"
if [ "$REF" != main ] && [[ ! "$REF" =~ ^[0-9a-f]{40}$ ]]; then
    echo "LOCALDEX_INSTALL_REVISION must be a full GitHub commit SHA."
    exit 1
fi

CURL=(curl -fsSL --retry 3 --connect-timeout 15 --max-time 120 --proto '=https')
resolve_ref() {
    local ref="$1" destination="$2"
    "${CURL[@]}" -H "Cache-Control: no-cache" \
        -H "Accept: application/vnd.github+json" \
        "${API}/commits/${ref}?request=$(date +%s%N)" -o "$destination" || return 1
    python3 - "$destination" "$ref" <<'PY_REF'
import json
import re
import sys
with open(sys.argv[1]) as f:
    data = json.load(f)
sha = data.get("sha", "")
tree = data.get("commit", {}).get("tree", {}).get("sha", "")
if not all(re.fullmatch(r"[0-9a-f]{40}", x) for x in (sha, tree)):
    raise SystemExit("Invalid GitHub commit or tree.")
if sys.argv[2] != "main" and sha != sys.argv[2]:
    raise SystemExit("Unexpected GitHub commit.")
print(sha, tree)
PY_REF
}

# The current installer can recover an older runtime revision even when
# that historic revision predates this deployment mechanism.
echo "Resolving current GitHub installer..."
read -r ENGINE_REVISION ENGINE_TREE < <(resolve_ref main "$WORK/engine-revision.json")
"${CURL[@]}" -H "Accept: application/vnd.github+json" \
    "${API}/git/trees/${ENGINE_TREE}?recursive=1" -o "$WORK/engine-tree.json"

if [ "$REF" = main ] || [ "$REF" = "$ENGINE_REVISION" ]; then
    REVISION="$ENGINE_REVISION"
    TREE="$ENGINE_TREE"
    cp "$WORK/engine-tree.json" "$WORK/tree.json"
else
    read -r REVISION TREE < <(resolve_ref "$REF" "$WORK/revision.json")
    "${CURL[@]}" -H "Accept: application/vnd.github+json" \
        "${API}/git/trees/${TREE}?recursive=1" -o "$WORK/tree.json"
fi

echo "Target revision: $REVISION"
echo "Runtime tree metadata fetched (no development file contents)."

for FILE in install_portable.sh runtime_deploy.py; do
    "${CURL[@]}" "${RAW}/${ENGINE_REVISION}/scripts/${FILE}" -o "$WORK/$FILE"
done

python3 - "$WORK" "$ENGINE_TREE" "$TREE" <<'PY'
import hashlib
import json
import sys
from pathlib import Path

work = Path(sys.argv[1])
tree = json.loads((work / "engine-tree.json").read_text())
target = json.loads((work / "tree.json").read_text())
if (tree.get("sha") != sys.argv[2] or target.get("sha") != sys.argv[3]
        or tree.get("truncated") is not False or target.get("truncated") is not False):
    raise SystemExit("Unexpected or incomplete GitHub runtime tree.")
for name in ("install_portable.sh", "runtime_deploy.py"):
    matches = [item for item in tree["tree"] if item.get("path") == "scripts/" + name]
    if len(matches) != 1:
        raise SystemExit("Missing or duplicate installer file.")
    item = matches[0]
    payload = (work / name).read_bytes()
    actual = hashlib.sha1(f"blob {len(payload)}\0".encode() + payload).hexdigest()
    if (item.get("sha") != actual or item.get("type") != "blob"
            or item.get("mode") not in ("100644", "100755")
            or item.get("size") != len(payload)):
        raise SystemExit("Installation engine integrity check failed: " + name)
print("Installation engine integrity verified.")
PY

bash -n "$WORK/install_portable.sh"
export LOCALDEX_BOOTSTRAP_REVISION="$REVISION"
export LOCALDEX_BOOTSTRAP_WORK="$WORK"
export LOCALDEX_BOOTSTRAP_ENGINE_REVISION="$ENGINE_REVISION"
bash "$WORK/install_portable.sh" "$@"
