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

The initial foundation provides authentication, navigation
and placeholder pages for all three modules.

No exchange execution endpoints are enabled.

The shared trading backend, execution coordination,
service lifecycle and backtesting integration will be
implemented in subsequent development phases.

No production service installation or restart is required
to run the foundation tests.
