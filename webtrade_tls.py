"""Certificate maintenance for native WebTrade HTTPS.

This module has no exchange or trading dependencies.
"""

import ipaddress
import subprocess
from pathlib import Path


def renew_certificate(certbot, public_ip):
    """Renew the configured IP certificate when renewal is due."""

    ip = ipaddress.IPv4Address(public_ip)

    if not ip.is_global or ip.is_multicast:
        raise ValueError("Invalid public certificate IP")

    executable = Path(certbot)

    if not executable.is_absolute():
        raise ValueError("Certbot path must be absolute")

    result = subprocess.run(
        [
            str(executable),
            "renew",
            "--cert-name", str(ip),
            "--non-interactive",
            "--quiet",
        ],
        stdin=subprocess.DEVNULL,
        timeout=300,
        check=False,
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"Certbot returned {result.returncode}"
        )
