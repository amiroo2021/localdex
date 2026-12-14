#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$ROOT"

SERVICE_NAME="${1:-$(basename "$ROOT")}"
AUTOMATIC="${2:-}"

if [[ -n "$AUTOMATIC" && "$AUTOMATIC" != "--automatic" ]]; then
    echo "Invalid HTTPS setup option."
    exit 1
fi
UNIT="${SERVICE_NAME}-webtrade.service"
CERTBOT="/opt/certbot/bin/certbot"

test "$(id -u)" -eq 0

if [[ ! "$SERVICE_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,100}$ ]] ||
   [[ "$SERVICE_NAME" == *.service ]]; then
    echo "Invalid service name."
    exit 1
fi

test -f .env
test -x .venv/bin/python

echo "===== DETECT PUBLIC IPv4 ADDRESS ====="

DETECTED_IP="$(curl -4fsS --max-time 15 \
    https://api.ipify.org || true)"

if [ "$AUTOMATIC" = "--automatic" ]; then
    if [ -z "$DETECTED_IP" ]; then
        echo "Automatic public IPv4 detection failed."
        exit 1
    fi

    PUBLIC_IP="$DETECTED_IP"
    echo "Public IPv4 detected automatically: $PUBLIC_IP"
else
    read -r -p "Public IPv4 address [$DETECTED_IP]: " PUBLIC_IP
    PUBLIC_IP="${PUBLIC_IP:-$DETECTED_IP}"
fi

.venv/bin/python - "$PUBLIC_IP" <<'PY'
import ipaddress
import sys

ip = ipaddress.IPv4Address(sys.argv[1])

if not ip.is_global or ip.is_multicast:
    raise SystemExit("A globally routable IPv4 address is required.")

print("Validated public IPv4:", ip)
PY

echo "===== VALIDATE WEBTRADE PASSWORD ====="

.venv/bin/python - <<'PY'
from dotenv import dotenv_values
from paths import env_file

values = dotenv_values(env_file(), interpolate=False)

if len(values.get("WEB_PASSWORD") or "") < 12:
    raise SystemExit(
        "Configure a strong WebTrade password of at least 12 characters."
    )
PY

echo "Public HTTPS will expose the WebTrade login to the internet."
echo "TCP port 80 is required for certificate validation."
echo "Your configured WebTrade port must also be reachable."

if [ "$AUTOMATIC" = "--automatic" ]; then
    echo "Automatic public HTTPS provisioning enabled."
else
    read -r -p "Enable public HTTPS? [y/N]: " CONFIRM

    case "$CONFIRM" in
        y|Y|yes|YES) ;;
        *) echo "HTTPS setup cancelled."; exit 1 ;;
    esac
fi

echo "===== PREPARE CERTBOT ====="

if [ ! -x "$CERTBOT" ]; then
    apt-get install -y --no-install-recommends \
        python3-venv ca-certificates

    python3 -m venv /opt/certbot

    /opt/certbot/bin/python -m pip install \
        --no-cache-dir 'certbot>=5.4'
fi

"$CERTBOT" --version

CERT_DIR="/etc/letsencrypt/live/$PUBLIC_IP"
CERT="$CERT_DIR/fullchain.pem"
KEY="$CERT_DIR/privkey.pem"

echo "===== CHECK EXISTING CERTIFICATE ====="

if [ -r "$CERT" ] &&
   [ -r "$KEY" ] &&
   openssl x509 -in "$CERT" -noout \
       -checkend 86400 >/dev/null &&
   openssl x509 -in "$CERT" -noout \
       -checkip "$PUBLIC_IP" >/dev/null; then

    echo "Existing IP certificate preserved."

else

    if [ -n "$(ss -H -ltn 'sport = :80')" ]; then
        echo "TCP port 80 is occupied."
        echo "Free port 80 before requesting a standalone certificate."
        exit 1
    fi

    "$CERTBOT" certonly \
        --standalone \
        --non-interactive \
        --agree-tos \
        --register-unsafely-without-email \
        --preferred-profile shortlived \
        --cert-name "$PUBLIC_IP" \
        --ip-address "$PUBLIC_IP"
fi

test -r "$CERT"
test -r "$KEY"

openssl x509 -in "$CERT" -noout -checkip "$PUBLIC_IP"
openssl x509 -in "$CERT" -noout -checkend 86400

echo "===== CONFIGURE CERTIFICATE RENEWAL ====="

# Convert any previous webroot certificate to standalone
# renewal, without issuing an unnecessary new certificate.

if [ -n "$(ss -H -ltn 'sport = :80')" ]; then
    echo "TCP port 80 must be available for standalone renewal."
    echo "Stop the existing HTTP server before continuing."
    exit 1
fi

"$CERTBOT" reconfigure \
    --cert-name "$PUBLIC_IP" \
    --standalone \
    --non-interactive

echo "===== UPDATE INSTALLATION-LOCAL CONFIGURATION ====="

.venv/bin/python - "$CERT" "$KEY" "$PUBLIC_IP" <<'PY'
import sys
import ssl
import re
import tempfile
from pathlib import Path
from io import StringIO

from dotenv import dotenv_values
from paths import env_file, atomic_write_text, read_private_text

cert, key, public_ip = sys.argv[1:]

context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(cert, key)

target = env_file()
original = read_private_text(target)
before = dotenv_values(stream=StringIO(original), interpolate=False)

updates = {
    "WEB_HOST": "0.0.0.0",
    "WEB_HTTPS": "1",
    "WEB_SSL_CERT": cert,
    "WEB_SSL_KEY": key,
    "WEB_PUBLIC_IP": public_ip,
    "WEB_CERTBOT": "/opt/certbot/bin/certbot",
    "WEB_HINT": "",
}

pattern = re.compile(
    r"^\s*(?:export\s+)?("
    + "|".join(re.escape(k) for k in updates)
    + r")\s*="
)

content = "\n".join(
    line for line in original.splitlines()
    if not pattern.match(line)
).rstrip("\n") + "\n"

for name, value in updates.items():
    quoted = value.replace("\\", "\\\\").replace("'", "\\'")
    content += f"{name}='{quoted}'\n"

expected = dict(before)
expected.update(updates)

after = dotenv_values(
    stream=StringIO(content),
    interpolate=False,
)

if after != expected:
    raise SystemExit("Configuration preservation check failed.")

backup_dir = Path(tempfile.mkdtemp(
    prefix=".webtrade-https-backup-",
    dir=target.parent,
))
atomic_write_text(backup_dir / ".env", original)
atomic_write_text(target, content)

print("HTTPS configuration saved.")
print("Existing credentials preserved.")
print("Public password hint disabled.")
print("Private configuration backup:", backup_dir)
PY

.venv/bin/python webtrade.py --check-config

PORT="$(.venv/bin/python - <<'PY'
from dotenv import dotenv_values
from paths import env_file

values = dotenv_values(env_file(), interpolate=False)
print(int(values.get("WEB_PORT") or "9001"))
PY
)"

echo "===== HTTPS SETUP COMPLETE ====="
echo "WebTrade URL: https://$PUBLIC_IP:$PORT"
echo "Certificate renewal: managed internally by WebTrade"
echo "No trading operations were performed."
echo "WebTrade must be started or restarted to activate HTTPS."
