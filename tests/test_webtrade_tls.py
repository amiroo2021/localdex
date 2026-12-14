"""Native HTTPS and certificate maintenance regression tests."""

import hashlib
import http.client
import ssl
import subprocess
import threading
import time

from dataclasses import replace
from unittest.mock import patch

import pytest

import webtrade as W
import webtrade_tls as TLS


def make_certificate(root, serial):
    cert = root / "cert.pem"
    key = root / "key.pem"

    subprocess.run(
        [
            "openssl", "req", "-x509",
            "-newkey", "rsa:2048",
            "-nodes",
            "-days", "1",
            "-set_serial", str(serial),
            "-keyout", str(key),
            "-out", str(cert),
            "-subj", "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )

    return cert, key


def fingerprint(cert):
    return hashlib.sha256(
        ssl.PEM_cert_to_DER_cert(cert.read_text())
    ).hexdigest()


def config_for(cert, key):
    return W.WebConfig(
        password="synthetic-test-password",
        host="127.0.0.1",
        port=0,
        https=True,
        ssl_cert=str(cert),
        ssl_key=str(key),
    )


def fetch(server, cert):
    context = ssl.create_default_context(
        cafile=str(cert)
    )

    conn = http.client.HTTPSConnection(
        "127.0.0.1",
        server.server_address[1],
        context=context,
        timeout=5,
    )

    try:
        conn.connect()

        peer = hashlib.sha256(
            conn.sock.getpeercert(binary_form=True)
        ).hexdigest()

        conn.request("GET", "/login")
        response = conn.getresponse()

        assert response.status == 200

        cookie = response.getheader("Set-Cookie") or ""
        assert "secure" in cookie.lower()
        assert "httponly" in cookie.lower()

        response.read()

        return peer

    finally:
        conn.close()


@pytest.mark.parametrize("renewal_success", [True, False])
def test_renewal_preserves_https(tmp_path, renewal_success):
    old_dir = tmp_path / "old"
    new_dir = tmp_path / "new"

    old_dir.mkdir()
    new_dir.mkdir()

    cert, key = make_certificate(old_dir, 101)
    new_cert, new_key = make_certificate(new_dir, 102)

    original_fingerprint = fingerprint(cert)
    renewed_fingerprint = fingerprint(new_cert)

    config = replace(
        config_for(cert, key),
        certbot="/synthetic/certbot",
        public_ip="8.8.8.8",
    )

    allow_renewal = threading.Event()
    renewal_attempted = threading.Event()

    def fake_renewal(*args):
        assert allow_renewal.wait(10)

        if renewal_success:
            cert.write_bytes(new_cert.read_bytes())
            key.write_bytes(new_key.read_bytes())

        renewal_attempted.set()

        if not renewal_success:
            raise RuntimeError("Synthetic renewal failure")

    with patch.object(
        W, "renew_certificate",
        side_effect=fake_renewal,
    ):

        with W.HTTPSWebTradeServer(
            ("127.0.0.1", 0), config
        ) as server:

            worker = threading.Thread(
                target=server.serve_forever,
                daemon=True,
            )

            worker.start()

            try:
                assert fetch(server, cert) == original_fingerprint

                old_context = server._tls_context

                allow_renewal.set()
                assert renewal_attempted.wait(10)

                if renewal_success:
                    deadline = time.monotonic() + 10

                    while server._tls_context is old_context:
                        assert time.monotonic() < deadline
                        time.sleep(0.05)

                    assert fetch(server, new_cert) == renewed_fingerprint

                else:
                    time.sleep(0.2)

                    assert server._tls_context is old_context
                    assert fetch(server, cert) == original_fingerprint

                assert worker.is_alive()

            finally:
                allow_renewal.set()
                server.shutdown()
                worker.join(timeout=10)


def test_certbot_invocation():
    with patch.object(TLS.subprocess, "run") as run:
        run.return_value.returncode = 0

        TLS.renew_certificate(
            "/synthetic/certbot",
            "8.8.8.8",
        )

        args = run.call_args.args[0]

        assert args == [
            "/synthetic/certbot",
            "renew",
            "--cert-name", "8.8.8.8",
            "--non-interactive",
            "--quiet",
        ]

        assert run.call_args.kwargs["timeout"] == 300
        assert not run.call_args.kwargs.get("shell", False)


def test_certbot_failure():
    with patch.object(TLS.subprocess, "run") as run:
        run.return_value.returncode = 1

        with pytest.raises(RuntimeError):
            TLS.renew_certificate(
                "/synthetic/certbot",
                "8.8.8.8",
            )


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "192.168.1.1", "invalid"],
)
def test_invalid_public_ip(address):
    with patch.object(TLS.subprocess, "run") as run:
        with pytest.raises(ValueError):
            TLS.renew_certificate(
                "/synthetic/certbot",
                address,
            )

        run.assert_not_called()


def test_expired_certificate_can_be_loaded(tmp_path):
    cert, key = make_certificate(tmp_path, 103)

    from cryptography import x509
    from cryptography.hazmat.primitives import (
        hashes, serialization,
    )
    from datetime import datetime, timedelta, timezone

    original = x509.load_pem_x509_certificate(
        cert.read_bytes()
    )

    private_key = serialization.load_pem_private_key(
        key.read_bytes(),
        password=None,
    )

    now = datetime.now(timezone.utc)

    expired = (
        x509.CertificateBuilder()
        .subject_name(original.subject)
        .issuer_name(original.issuer)
        .public_key(private_key.public_key())
        .serial_number(104)
        .not_valid_before(now - timedelta(days=2))
        .not_valid_after(now - timedelta(days=1))
        .sign(private_key, hashes.SHA256())
    )

    cert.write_bytes(
        expired.public_bytes(serialization.Encoding.PEM)
    )

    context = config_for(cert, key).tls_context()

    assert isinstance(context, ssl.SSLContext)
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
