# Portable installation

Supported platform: Ubuntu 24.04 x86_64 with systemd.

## Install on a new VPS

Run as root:

```bash
curl -fL https://raw.githubusercontent.com/amiroo2021/localdex/main/install.sh -o /tmp/install.sh && bash /tmp/install.sh
```

## Automatic configuration discovery

To migrate an existing configuration, first copy your
.env into a dedicated installation directory, for example:

    /root/a-dex/.env

The installer searches /root, /home, /opt and /srv
for compatible configuration files, up to five levels.

Hidden directories, backups, rollback copies, development
directories, symbolic links and unsafe
directory ownership or permissions are excluded.

If one compatible configuration is discovered, its
directory is automatically selected as the installation
home. The service name defaults to the directory name.

If multiple configurations are discovered, the installer
asks which installation to use.

If no compatible configuration is discovered, the normal
interactive installation wizard is available.

A configuration-only directory can receive the repository
without overwriting its existing .env.

## Configuration reuse

Valid existing values are reused:

- TELEGRAM_BOT_TOKEN
- TELEGRAM_ALLOWED_USERS
- WEB_PASSWORD
- WEB_HINT
- WEB_PORT

Missing required settings are requested interactively.
Existing exchange credentials are preserved.

WebTrade defaults to port 9001.
The installation directory and service name are portable.

## Native HTTPS

Public HTTPS is the default for new installations.

The installer automatically selects HTTPS, detects the
public IPv4 address and provisions a trusted certificate
without additional interactive prompts.

An explicit WEB_HTTPS=0 in an existing configuration
retains private HTTP restricted to loopback.

If public IP detection or certificate provisioning fails,
installation stops rather than falling back to HTTP.

The initial installation confirmation covers automatic
HTTPS provisioning.

The new server's public IPv4 address is detected and
its own trusted certificate is provisioned.

Previous server certificate paths are not blindly reused.

WebTrade manages certificate renewal directly.
No Nginx, domain name or Hermes installation is required.

Public HTTPS requires TCP port 80 for certificate
validation and the configured WebTrade port for access.

Public HTTPS disables the public password hint.

See WEBTRADE_HTTPS.md for certificate details.

## Safety

Use a dedicated Telegram bot token for each running
installation. Stop the previous bot before migrating
the same token to another server.

Existing completed installations use a separate upgrade path.
The installer verifies the repository, service ownership,
working directory and entrypoints before stopping services.

Routine source upgrades preserve configuration, HTTPS
certificates, dependencies and persistent storage.

New installations use shallow Git clones. Production
working trees exclude development tests and archives.

The previous source revision is retained locally under
refs/localdex/previous instead of duplicating the installation.

The public installer resolves the latest GitHub main revision
and downloads its verified installation engine automatically.

Source-only upgrades reuse the existing Python environment.
Dependency-changing upgrades preserve the previous environment
and build a validated replacement at the installation-local
.venv path. Failed upgrades attempt to restore the previous
source and environment.

Non-fast-forward updates require manual review.
Source rollback does not reverse data migrations.

Finish active trading submissions and backtests before upgrading.

Configuration files and private backups are excluded
from Git. Keep .env private with permissions 600.

The installer does not submit test trades or modify
firewall rules.
