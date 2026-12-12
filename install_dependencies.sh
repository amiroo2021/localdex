#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
    python3 -m venv .venv
fi

# Install exact tested versions without SDK dependency resolution.
.venv/bin/python -m pip install --no-deps -r requirements.txt

# Verify critical SDK imports.
.venv/bin/python - <<'PY'
from apexomni.http_private_sign import HttpPrivateRwaSign
from lighter import SignerClient
from hyperliquid.exchange import Exchange
from nacl.signing import SigningKey

print("ApeX SDK: OK")
print("Lighter SDK: OK")
print("Hyperliquid SDK: OK")
print("PyNaCl: OK")
PY
