# WebTrade

WebTrade is the standalone browser frontend for the trading
and backtesting modules.

## Modules

| WebTrade | Telegram equivalent |
| --- | --- |
| Trade Futures | /trade |
| Trade Spot | /tradespot |
| Backtest | /backtest |

The browser interface is always named WebTrade, regardless
of the installation directory, repository or service name.

## Configuration

Add the following settings to the installation-local .env:

    WEB_HOST=0.0.0.0
    WEB_PORT=9001
    WEB_PASSWORD=
    WEB_HINT=

WEB_PASSWORD must contain a non-empty password before
WebTrade can start.

WEB_HINT is optional and publicly visible on the login page.
Never put the password or any sensitive information in it.

WEB_HOST defaults to 0.0.0.0.
WEB_PORT defaults to 9001.

Port 9000 remains available for other applications,
including Hermes Chat WebUI where installed.

WebTrade does not depend on Hermes.

## Portability

The installation directory can have any name or location.

Configuration is resolved through paths.py, relative to
the installation root, not the current working directory.

Operating-system environment variables do not override
the installation-local WebTrade configuration.

No separate WebTrade credentials database is required.

## Configuration validation

From the installation directory:

    .venv/bin/python webtrade.py --check-config

This validates configuration without opening a listening
socket or accessing any exchange.

## Access

The default browser address is:

    http://SERVER_IP:9001

HTTP does not encrypt passwords, cookies or requests.
Do not expose this service directly to an untrusted network.

Use a private VPN, trusted encrypted tunnel, or HTTPS
reverse proxy with appropriately restricted backend access.

For local-only access, configure:

    WEB_HOST=127.0.0.1

Do not open firewall ports automatically.

## Authentication

- Password authentication.
- Optional password hint.
- Random session identifiers.
- Session rotation after successful authentication.
- HttpOnly and SameSite=Strict cookies.
- CSRF protection for login and logout.
- Eight-hour authenticated session expiration.
- Five-minute anonymous session expiration.
- Five login attempts per IP per five minutes.
- Sixty global login attempts per five minutes.
- Bounded in-memory session storage.
- Login required again after process restart.

The current HTTP implementation does not use Secure
cookies because direct HTTP access is supported.

HTTPS deployment requires appropriate cookie and
reverse-proxy security configuration before live trading.

## Development status

WebTrade implements authentication and navigation,
futures trading, and spot trading workflows.

Futures operations include balances, positions,
open orders, single orders, ladders, cancellation,
and position management.

Spot operations include balances, holdings, open
orders, limit orders, ladders, and exact-ID
cancellation where supported by the exchange adapter.

Trading writes require explicit live confirmation.
Backtest remains unavailable pending integration
of the shared backtesting engine.

Offline regression testing does not establish
live exchange execution reliability.

Production deployment requires separate release
qualification and security review.

## Portable service generation

The dependency installer accepts an optional service name:

    bash install_dependencies.sh --service-name mydex

An existing Linux runtime user can also be selected:

    bash install_dependencies.sh --service-name mydex --service-user root

The service name is independent of the installation directory.
Without a service name, the installer retains its original
dependency-only behavior.

The example generates:

    systemd/mydex.service
    systemd/mydex-webtrade.service

The first service runs the Telegram frontend.
The second runs WebTrade independently.

The generated units use the installation-local virtual
environment and absolute installation paths. They do not
embed exchange credentials, WebTrade passwords or ports.

Configure WEB_PASSWORD, WEB_HOST and WEB_PORT in the local
.env before starting WebTrade.

Validate the configuration:

    .venv/bin/python webtrade.py --check-config

Validate the generated unit definitions:

    systemd-analyze verify systemd/mydex.service
    systemd-analyze verify systemd/mydex-webtrade.service

Service generation does not install, enable, start or restart
any systemd service. It does not modify firewall settings.

Existing identical service definitions are preserved.
Conflicting definitions require manual review.

Multiple installations require unique service names,
WebTrade ports and Telegram bot tokens.

The frontends share backend code and installation-local
storage, but run in separate processes. Do not execute
concurrent trading operations through both frontends.


## Independent service lifecycle

After the installation has been qualified and its
generated service definitions have been reviewed,
the selected service names can be managed separately.

For example, with a base service name of mydex:

    systemctl status mydex.service
    systemctl status mydex-webtrade.service
    systemctl restart mydex-webtrade.service
    systemctl stop mydex-webtrade.service
    systemctl start mydex-webtrade.service
    journalctl -u mydex-webtrade.service -f

Restarting WebTrade invalidates its in-memory login
sessions and pending order confirmations.

These commands assume the corresponding units have
already been explicitly installed by an administrator.

Do not install over another installation's units.
Do not reuse another running WebTrade instance's port.
