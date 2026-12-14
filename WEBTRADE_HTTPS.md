# Native WebTrade HTTPS

## Overview

WebTrade supports native HTTPS without Nginx,
a domain name, Hermes, or a separate renewal service.

The default WebTrade port is 9001.

## Fresh installation

Select public HTTPS in the installation wizard.

The installer automatically detects the public IPv4
address and allows manual correction.

Requirements:

- Publicly reachable IPv4 address.
- TCP port 80 available for ACME validation.
- Configured WebTrade port publicly reachable.
- Strong, unique password of at least 12 characters.

The installer provisions a trusted IP certificate
and saves the configuration in the installation-local
.env file.

## Existing installation

From the installation directory, run:

    bash scripts/setup_https.sh <service-name>

Restart only the corresponding WebTrade service
when no trading requests are in progress.

## Configuration

WEB_HOST=0.0.0.0
WEB_PORT=9001
WEB_HTTPS=1
WEB_PUBLIC_IP=<server-public-ip>
WEB_SSL_CERT=<certificate-path>
WEB_SSL_KEY=<private-key-path>
WEB_CERTBOT=/opt/certbot/bin/certbot

Actual IP addresses and certificate paths are
generated during installation.

Do not copy another server's certificate configuration.

## Automatic certificate maintenance

WebTrade itself manages certificate renewal.

- Initial renewal check at startup.
- Subsequent checks every six hours.
- Failed renewal attempts retried after 30 minutes.
- Successful renewal reloads the TLS context.
- No WebTrade restart required.
- Existing browser sessions remain intact.
- No separate renewal daemon or timer required.

## Certificate expiration

WebTrade retains its existing HTTPS context if
certificate renewal fails.

An expired certificate does not stop the HTTPS server
or cause an automatic downgrade to plaintext HTTP.

Browsers may reject expired certificates. Do not
ignore certificate warnings when entering credentials.

Missing or corrupt certificate files prevent HTTPS
startup.

## Portability

Installation directory and service name are configurable.

No server-specific public IP is embedded in runtime code.

A new server obtains its own certificate.

If the public IP of an existing server changes,
rerun HTTPS setup to obtain a certificate for the new IP.

## Security

Public HTTPS exposes the login endpoint to the internet.

Use a strong password and restrict network access
where practical.

The setup script preserves exchange credentials,
disables public password hints, and does not
automatically modify firewall rules.

Telegram and trading execution remain independent
of certificate maintenance.
