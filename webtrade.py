"""Portable WebTrade HTTP frontend.

This foundation deliberately exposes no trading execution endpoints.
"""

import argparse
import hmac
import html
import ipaddress
import secrets
import threading
import time

from dataclasses import dataclass
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from dotenv import dotenv_values
from paths import env_file


DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 9001
COOKIE_NAME = "webtrade_session"
SESSION_TTL = 8 * 60 * 60
LOGIN_WINDOW = 300
LOGIN_LIMIT = 5
GLOBAL_LOGIN_LIMIT = 60
MAX_SESSIONS = 1024
MAX_BODY = 8192


@dataclass(frozen=True, repr=False)
class WebConfig:
    password: str
    hint: str = ""
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT

    @classmethod
    def load(cls):
        values = dotenv_values(env_file(), interpolate=False)
        password = values.get("WEB_PASSWORD") or ""

        if not password.strip():
            raise ValueError("WEB_PASSWORD must be configured in .env")

        host = values.get("WEB_HOST") or DEFAULT_HOST
        port = int(values.get("WEB_PORT") or DEFAULT_PORT)

        if not 1 <= port <= 65535:
            raise ValueError("WEB_PORT must be between 1 and 65535")

        ipaddress.IPv4Address(host)

        return cls(
            password=password,
            hint=values.get("WEB_HINT") or "",
            host=host,
            port=port,
        )


@dataclass(frozen=True)
class Session:
    authenticated: bool
    csrf: str
    expires: float


class AuthStore:
    """Bounded, thread-safe, installation-process-local authentication."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.RLock()
        self.sessions = {}
        self.attempts = {}
        self.global_attempts = []

    def _prune(self):
        now = self.clock()

        for token, session in list(self.sessions.items()):
            if session.expires <= now:
                del self.sessions[token]

        for ip, attempts in list(self.attempts.items()):
            recent = [
                t for t in attempts
                if now - t < LOGIN_WINDOW
            ]
            if recent:
                self.attempts[ip] = recent
            else:
                del self.attempts[ip]

        self.global_attempts = [
            t for t in self.global_attempts
            if now - t < LOGIN_WINDOW
        ]

    def create(self, authenticated=False):
        with self.lock:
            self._prune()

            if len(self.sessions) >= MAX_SESSIONS:
                return None, None

            token = secrets.token_urlsafe(32)
            session = Session(
                authenticated=authenticated,
                csrf=secrets.token_urlsafe(32),
                expires=self.clock() + (
                    SESSION_TTL if authenticated else LOGIN_WINDOW
                ),
            )
            self.sessions[token] = session
            return token, session

    def get(self, token):
        with self.lock:
            self._prune()
            return self.sessions.get(token)

    def revoke(self, token):
        with self.lock:
            self.sessions.pop(token, None)

    def login(self, ip, token, csrf, password, expected):
        with self.lock:
            self._prune()

            session = self.sessions.get(token)

            if (
                session is None
                or session.authenticated
                or not hmac.compare_digest(
                    csrf.encode("utf-8"),
                    session.csrf.encode("utf-8"),
                )
            ):
                return "csrf", None

            attempts = self.attempts.get(ip, [])

            if (
                len(attempts) >= LOGIN_LIMIT
                or len(self.global_attempts) >= GLOBAL_LOGIN_LIMIT
            ):
                return "limited", None

            now = self.clock()
            attempts.append(now)
            self.attempts[ip] = attempts
            self.global_attempts.append(now)

            if not hmac.compare_digest(
                password.encode("utf-8"),
                expected.encode("utf-8"),
            ):
                return "invalid", None

            # Rotate the session identifier after authentication.
            self.revoke(token)
            new_token, _ = self.create(authenticated=True)

            if new_token is None:
                return "unavailable", None

            self.attempts.pop(ip, None)
            return "ok", new_token

    def logout(self, token, csrf):
        with self.lock:
            session = self.get(token)

            if (
                session is None
                or not session.authenticated
                or not hmac.compare_digest(
                    csrf.encode("utf-8"),
                    session.csrf.encode("utf-8"),
                )
            ):
                return False

            self.revoke(token)
            return True


CSS = """
:root {
    color-scheme: light dark;
    --bg: #f4f6fa;
    --panel: #ffffff;
    --text: #172033;
    --muted: #64748b;
    --border: #dbe2ea;
    --blue: #2563eb;
}
@media (prefers-color-scheme: dark) {
    :root {
        --bg: #10141c;
        --panel: #19212d;
        --text: #e5eaf2;
        --muted: #a0aec0;
        --border: #344155;
        --blue: #3b82f6;
    }
}
* { box-sizing: border-box; }
body {
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font: 16px system-ui, sans-serif;
}
main {
    max-width: 760px;
    margin: 48px auto;
    padding: 20px;
}
.panel {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 28px;
}
.login { max-width: 420px; margin: auto; }
header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    margin-bottom: 28px;
}
h1 { font-size: 30px; margin: 0; }
h2 { font-size: 22px; }
p { line-height: 1.5; }
.muted, small { color: var(--muted); }
label { display: block; margin-bottom: 8px; }
input {
    width: 100%;
    padding: 14px;
    border: 1px solid var(--border);
    border-radius: 9px;
    background: var(--bg);
    color: var(--text);
    font: inherit;
}
button, .button {
    display: inline-block;
    padding: 12px 18px;
    border: 0;
    border-radius: 9px;
    background: var(--blue);
    color: white;
    cursor: pointer;
    font: inherit;
    text-decoration: none;
}
.login button { width: 100%; margin-top: 16px; }
.secondary {
    background: var(--bg);
    color: var(--text);
    border: 1px solid var(--border);
}
.tile {
    display: block;
    color: var(--text);
    text-decoration: none;
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 22px;
    margin-top: 14px;
}
.tile:hover { border-color: var(--blue); }
.tile strong { display: block; font-size: 20px; }
.tile span { display: block; margin-top: 6px; }
details { margin-top: 20px; }
summary { cursor: pointer; color: var(--muted); }
.error { color: #dc2626; }
.notice {
    padding: 14px;
    border: 1px solid var(--border);
    border-radius: 9px;
}
footer {
    margin-top: 24px;
    text-align: center;
    color: var(--muted);
    font-size: 13px;
}
@media (max-width: 480px) {
    main { margin: 12px auto; padding: 12px; }
    .panel { padding: 20px; }
}
"""


def esc(value):
    return html.escape(str(value), quote=True)


def page(content):
    return (
        '<!doctype html><html lang="en"><head>'
        '<meta charset="utf-8">'
        '<meta name="viewport" '
        'content="width=device-width, initial-scale=1">'
        '<title>WebTrade</title>'
        '<link rel="stylesheet" href="/style.css">'
        '</head><body><main>'
        + content
        + '</main></body></html>'
    )


def csrf_field(session):
    return (
        '<input type="hidden" name="csrf" value="'
        + esc(session.csrf)
        + '">'
    )


def login_page(session, hint, error=""):
    message = (
        '<p class="error" role="alert">' + esc(error) + '</p>'
        if error else ""
    )

    hint_section = (
        '<details><summary>Password hint</summary>'
        '<p>' + esc(hint) + '</p></details>'
        if hint else ""
    )

    return page(
        '<section class="panel login">'
        '<h1>WebTrade</h1>'
        '<p class="muted">Sign in to your trading workspace.</p>'
        + message
        + '<form method="post" action="/login">'
        + csrf_field(session)
        + '<label for="password">Password</label>'
        '<input id="password" name="password" type="password" '
        'autocomplete="current-password" required autofocus>'
        '<button type="submit">Login</button></form>'
        + hint_section
        + '</section>'
    )


def header(session):
    return (
        '<header><h1>WebTrade</h1>'
        '<form method="post" action="/logout">'
        + csrf_field(session)
        + '<button class="secondary" type="submit">'
        'Logout</button></form></header>'
    )


MODULES = {
    "/futures": (
        "Trade Futures",
        "Perpetual futures, positions, orders and ladders",
    ),
    "/spot": (
        "Trade Spot",
        "Spot assets, holdings, orders and ladders",
    ),
    "/backtest": (
        "Backtest",
        "Historical strategy testing and performance analysis",
    ),
}


def home_page(session):
    tiles = "".join(
        '<a class="tile" href="' + path + '">'
        '<strong>' + esc(title) + '</strong>'
        '<span class="muted">' + esc(description) + '</span></a>'
        for path, (title, description) in MODULES.items()
    )

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>Select module</h2>'
        + tiles
        + '</section>'
    )


def module_page(session, path):
    title, description = MODULES[path]

    return page(
        '<section class="panel">'
        + header(session)
        + '<a class="button secondary" href="/">Home</a>'
        '<h2>' + esc(title) + '</h2>'
        '<p class="muted">' + esc(description) + '</p>'
        '<p class="notice">This module is not yet available. '
        'No trading or backtesting operations are enabled.</p>'
        '</section>'
    )


def create_desk(path):
    """Reuse existing backend classes, loaded only when needed."""
    if path == "/futures":
        from plugins.trade.tradedesk import TradeDesk
        return TradeDesk()

    if path == "/spot":
        from plugins.trade.spotdesk import SpotDesk
        return SpotDesk()

    raise ValueError("Unknown trading module")


def account_options(entries):
    """Expose only normalized account aliases and display labels."""
    options = {}

    for entry in entries:
        if isinstance(entry, str):
            alias = entry.strip()
            label = alias
            chain = ""
        elif isinstance(entry, dict):
            alias = str(entry.get("account") or "").strip()
            label = str(entry.get("label") or alias)
            chain = str(entry.get("chain") or "")
        else:
            continue

        if not alias:
            continue

        key = (alias, chain)
        if chain:
            label += " (" + chain + ")"

        options[key] = label

    return options


def operation_options(path, caps):
    caps = set(caps or [])

    if path == "/futures":
        definitions = (
            ("Balance", {"balance"}),
            ("Open Positions & Orders", {"positions_orders"}),
            ("New Order", {"new_order", "market_order"}),
            ("Ladder", {"ladder"}),
            ("Cancel Orders", {
                "cancel_orders", "cancel_order",
                "cancel_order_group", "cancel_all_orders",
            }),
            ("Manage Positions", {
                "positions_management", "close_position",
                "set_tp", "set_sl",
            }),
        )
    else:
        definitions = (
            ("Balance", {"balance"}),
            ("Holdings & Open Orders", {
                "balance", "orders", "open_orders",
            }),
            ("New Order", {"new_order", "market_order"}),
            ("Ladder", {"ladder"}),
            ("Cancel Orders", {
                "cancel_orders", "cancel_order",
                "cancel_order_group", "cancel_all_orders",
            }),
        )

    return [
        label for label, required in definitions
        if caps.intersection(required)
    ]


def discovery_link(path, label, **params):
    href = path

    if params:
        href += "?" + urlencode(params)

    return (
        '<a class="tile" href="' + esc(href) + '">'
        '<strong>' + esc(label) + '</strong></a>'
    )



FUTURES_READ_OPERATIONS = {
    "Balance": "balance",
    "Open Positions & Orders": "positions_orders",
}


def read_value(value):
    if value is None or value == "":
        return "—"
    return esc(str(value))


def read_direction(value):
    side = str(value or "").upper()
    if side in {"BUY", "LONG"}:
        return "🔵 " + esc(side)
    if side in {"SELL", "SHORT"}:
        return "🔴 " + esc(side)
    return read_value(value)


def read_pnl(value):
    from decimal import Decimal, InvalidOperation

    try:
        amount = Decimal(str(value))
        if not amount.is_finite():
            return "—"
        if amount > 0:
            return "🟢 +" + esc(format(amount, "f"))
        if amount < 0:
            return "🔴 " + esc(format(amount, "f"))
        return esc(format(amount, "f"))
    except (InvalidOperation, ValueError, TypeError):
        return "—"


def read_fields(fields):
    return "".join(
        '<p><strong>' + esc(label) + ':</strong> '
        + read_value(value) + '</p>'
        for label, value in fields
    )


def read_protection(value, count):
    result = read_value(value)
    if count is not None:
        result += " (" + read_value(count) + " orders)"
    return result


def futures_positions(positions):
    content = '<h3>Current Positions</h3>'

    if positions is None:
        return content + '<p>Position data unavailable.</p>'

    if not positions:
        return content + '<p>No open positions.</p>'

    for position in positions:
        content += (
            '<div class="tile">'
            '<strong>'
            + read_direction(position.side)
            + ' ' + read_value(position.symbol)
            + '</strong>'
            + read_fields([
                ("Size", position.size),
                ("Entry", position.entry_price),
                ("Mark", getattr(position, "mark", None)),
            ])
            + '<p><strong>PnL:</strong> '
            + read_pnl(position.pnl) + '</p>'
            + '<p><strong>TP:</strong> '
            + read_protection(
                position.tp,
                getattr(position, "tp_count", None),
            ) + '</p>'
            + '<p><strong>SL:</strong> '
            + read_protection(
                position.sl,
                getattr(position, "sl_count", None),
            ) + '</p>'
        )

        count = getattr(position, "count", None)
        if count is not None:
            content += read_fields([("Tickets", count)])

        content += '</div>'

    return content


def futures_order_groups(response):
    count = response.open_order_count
    groups = response.order_groups

    content = (
        '<h3>Open Orders</h3>'
        + read_fields([("Open orders", count)])
    )

    if groups is None:
        return content + '<p>Order details unavailable.</p>'

    if not groups:
        if count == 0:
            return content + '<p>No open orders.</p>'
        return content + '<p>No order groups reported.</p>'

    for group in groups:
        content += (
            '<div class="tile">'
            '<strong>'
            + read_direction(group.side)
            + ' ' + read_value(group.symbol)
            + ' ' + read_value(group.display_type)
            + '</strong>'
            + read_fields([
                ("Orders", group.order_count),
                ("Total size", group.total_size),
                ("VWAP", group.vwap),
                ("Minimum price", group.min_price),
                ("Maximum price", group.max_price),
            ])
        )

        if getattr(group, "reduce_only", False):
            content += '<p>Reduce only</p>'

        for label, field in (
            ("Trigger price", "trigger_price"),
            ("Limit price", "limit_price"),
        ):
            value = getattr(group, field, None)
            if value is not None:
                content += read_fields([(label, value)])

        content += '</div>'

    return content


def futures_read_page(desk, exchange, account, chain, operation):
    if operation not in FUTURES_READ_OPERATIONS.values():
        return 400, '<p class="error">Invalid operation.</p>'

    request = {
        "operation": operation,
        "exchange": exchange,
        "account": account,
    }

    if chain:
        request["chain"] = chain

    try:
        response = desk.execute(request)

        if (
            response.operation != operation
            or response.exchange != exchange
            or response.account != account
        ):
            return 502, (
                '<p class="error">'
                'Unexpected backend response.</p>'
            )

        if not response.success:
            return 502, (
                '<p class="error">'
                'Exchange request failed. '
                'Refresh to try again.</p>'
            )

        if operation == "balance":
            balance = response.balance

            if balance is None:
                return 502, (
                    '<p class="error">'
                    'Balance unavailable.</p>'
                )

            content = (
                '<h3>Balance</h3>'
                '<div class="tile"><strong>'
                + read_value(balance.value)
                + ' ' + read_value(balance.unit)
                + '</strong></div>'
            )

            summary = response.portfolio_summary
            if summary is not None:
                content += '<h3>Portfolio Summary</h3>'
                content += read_fields([
                    ("Currency", summary.unit),
                    ("Account value", summary.account_value),
                    ("Withdrawable", summary.withdrawable),
                    ("Margin used", summary.margin_used),
                    ("Total position value",
                     summary.total_position_value),
                ])

            if response.positions is not None:
                content += futures_positions(response.positions)

            return 200, content

        return 200, (
            futures_positions(response.positions)
            + futures_order_groups(response)
        )

    except Exception:
        # Never expose raw SDK exceptions or credentials.
        return 502, (
            '<p class="error">'
            'Account data unavailable. '
            'Refresh to try again.</p>'
        )



def instrument_selection(session, selection):
    hidden = "".join(
        '<input type="hidden" name="' + esc(key)
        + '" value="' + esc(value) + '">'
        for key, value in {
            **selection, "csrf": session.csrf
        }.items()
    )

    return (
        '<h3>New Order</h3>'
        '<p>Select instrument</p>'
        '<form method="post" action="/futures/resolve">'
        + hidden
        + '<div class="tiles">'
        + "".join(
            '<button class="button" type="submit" '
            'name="symbol" value="' + symbol + '">'
            + symbol + '</button>'
            for symbol in ("BTC", "ETH", "SOL", "HYPE")
        )
        + '</div></form>'
        '<h3>Other instrument</h3>'
        '<form method="post" action="/futures/resolve">'
        + hidden
        + '<label for="symbol">Symbol</label>'
        '<input id="symbol" name="symbol" '
        'maxlength="80" required '
        'placeholder="e.g. ZEC">'
        '<button type="submit">Resolve instrument</button>'
        '</form>'
    )


def resolve_futures_instrument(desk, selection, symbol):
    symbol = symbol.strip()

    if (
        not symbol
        or len(symbol) > 80
        or not all(
            c.isascii() and (
                c.isalnum() or c in "_-./:#"
            )
            for c in symbol
        )
    ):
        return 400, None

    exchange = selection["exchange"]
    account = selection["account"]
    chain = selection.get("chain", "")

    if exchange not in desk.list_exchanges():
        return 404, None

    accounts = account_options(
        desk.list_accounts(exchange)
    )

    if (account, chain) not in accounts:
        return 404, None

    caps = set(desk.capabilities(exchange) or [])

    if not caps.intersection({"new_order", "market_order"}):
        return 404, None

    request = {
        "operation": "resolve_instrument",
        "exchange": exchange,
        "account": account,
        "symbol": symbol,
    }

    if chain:
        request["chain"] = chain

    response = desk.execute(request)

    if (
        response.operation != "resolve_instrument"
        or response.exchange != exchange
        or response.account != account
    ):
        return 502, None

    return 200, response


def instrument_resolution_page(
    session, desk, selection, symbol
):
    back = discovery_link(
        "/futures", "Back to instrument selection",
        **selection, operation="new_order"
    )

    def render(status, content):
        return status, page(
            '<section class="panel">'
            + header(session)
            + '<h2>New Order</h2>'
            + read_fields([
                ("Exchange", selection["exchange"]),
                ("Account", selection["account"]),
                ("Requested instrument", symbol),
            ])
            + content + back + '</section>'
        )

    try:
        status, response = resolve_futures_instrument(
            desk, selection, symbol
        )

        if response is None:
            return render(
                status,
                '<p class="error">'
                'Instrument resolution unavailable.</p>'
            )

        instrument = getattr(response, "instrument", None)

        if isinstance(instrument, dict):
            info = instrument
        elif instrument is not None:
            from dataclasses import asdict, is_dataclass
            info = (
                asdict(instrument)
                if is_dataclass(instrument)
                else {}
            )
        else:
            info = {}

        candidates = info.get("candidates") or []

        if candidates:
            content = '<h3>Matching instruments</h3>'

            for candidate in candidates:
                native = (
                    candidate.get("symbol")
                    if isinstance(candidate, dict)
                    else candidate
                )

                if isinstance(native, str) and native:
                    content += (
                        '<div class="tile">'
                        + read_value(native) + '</div>'
                    )

            return render(
                200,
                content
                + '<p>Select an exact native symbol '
                  'using Other instrument.</p>'
            )

        if not response.success or not info.get("symbol"):
            return render(
                422,
                '<p class="error">'
                'Instrument could not be resolved.</p>'
            )

        content = (
            '<h3>Instrument resolved</h3>'
            '<div class="tile">'
            + read_fields([
                ("Native instrument", info.get("symbol")),
                ("Market", info.get("market_type")),
                ("Price tick", info.get("price_tick")),
                ("Size increment", info.get("size_step")),
                ("Minimum size", info.get("min_qty")),
                ("Contract size", info.get("contract_size")),
                ("Volume step", info.get("volume_step")),
                ("Bid", info.get("bid")),
                ("Ask", info.get("ask")),
            ])
            + '</div>'
            '<p class="notice">Instrument resolution complete. '
            'Order entry will be enabled in the next patch.</p>'
        )

        return render(200, content)

    except Exception:
        return render(
            502,
            '<p class="error">'
            'Instrument resolution failed. Try again.</p>'
        )


def discovery_page(session, path, desk, query):
    title = MODULES[path][0]

    def render(content, status=200):
        return status, page(
            '<section class="panel">'
            + header(session)
            + '<a class="button secondary" href="/">Home</a>'
            + '<h2>' + esc(title) + '</h2>'
            + content
            + '</section>'
        )

    try:
        params = parse_qs(
            query,
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=4,
            errors="strict",
        )

        if (
            any(k not in {"exchange", "account", "chain", "operation"}
                for k in params)
            or any(len(v) != 1 for v in params.values())
        ):
            raise ValueError("Invalid selection")

        exchange = params.get("exchange", [""])[0]
        account = params.get("account", [""])[0]
        chain = params.get("chain", [""])[0]
        operation = params.get("operation", [""])[0]

        if (
            (operation and not account)
            or (operation and path != "/futures")
            or (operation and operation not in
                {*FUTURES_READ_OPERATIONS.values(), "new_order"})
            or (account and not exchange)
            or (chain and not account)
            or any(not v[0] for v in params.values()
                   if v is not params.get("chain"))
        ):
            raise ValueError("Invalid selection")

    except (ValueError, UnicodeError):
        return render(
            '<p class="error">Invalid selection.</p>', 400
        )

    exchanges = desk.list_exchanges()

    if not exchange:
        links = "".join(
            discovery_link(path, name, exchange=name)
            for name in exchanges
        )

        return render(
            '<h3>Select exchange</h3>'
            + (links or '<p>No exchanges available.</p>')
        )

    if exchange not in exchanges:
        return render(
            '<p class="error">Exchange unavailable.</p>'
            + discovery_link(path, "Select exchange"),
            404,
        )

    accounts = account_options(
        desk.list_accounts(exchange)
    )

    navigation = (
        '<p class="muted">Exchange: ' + esc(exchange) + '</p>'
        + discovery_link(path, "Change exchange")
    )

    if not account:
        links = "".join(
            discovery_link(
                path, label,
                exchange=exchange,
                account=alias,
                chain=network,
            )
            for (alias, network), label in accounts.items()
        )

        return render(
            navigation
            + '<h3>Select account</h3>'
            + (links or '<p>No configured accounts.</p>')
        )

    if (account, chain) not in accounts:
        return render(
            navigation
            + '<p class="error">Account unavailable.</p>',
            404,
        )

    # Futures and spot both reuse the existing agent capability contract.
    capability_method = getattr(desk, "capabilities", None)

    if callable(capability_method):
        caps = capability_method(exchange)
    else:
        agent = desk.agent_for(exchange)
        caps = agent.capabilities() if agent else []

    operations = operation_options(path, caps)

    selection = {
        "exchange": exchange,
        "account": account,
        "chain": chain,
    }

    enabled_reads = {
        label: action
        for label, action in FUTURES_READ_OPERATIONS.items()
        if path == "/futures" and label in operations
    }

    if operation == "new_order":
        if "New Order" not in operations:
            return render(
                '<p class="error">Operation unavailable.</p>',
                404,
            )

        return render(
            navigation
            + '<p>Account: '
            + esc(accounts[(account, chain)]) + '</p>'
            + discovery_link(
                path, "Back to operations", **selection
            )
            + instrument_selection(session, selection)
        )

    if operation:
        if operation not in enabled_reads.values():
            return render(
                navigation
                + '<p class="error">Operation unavailable.</p>',
                404,
            )

        status, content = futures_read_page(
            desk, exchange, account, chain, operation
        )

        return render(
            navigation
            + '<p>Account: '
            + esc(accounts[(account, chain)]) + '</p>'
            + discovery_link(
                path, "Back to operations", **selection
            )
            + content
            + discovery_link(
                path, "Refresh",
                **selection, operation=operation
            ),
            status,
        )

    if path == "/futures" and "New Order" in operations:
        enabled_reads["New Order"] = "new_order"

    tiles = "".join(
        discovery_link(
            path, label, **selection,
            operation=enabled_reads[label]
        )
        if label in enabled_reads else
        '<div class="tile">'
        '<strong>' + esc(label) + '</strong>'
        '<span class="muted">Not yet enabled</span></div>'
        for label in operations
    )

    return render(
        navigation
        + '<p>Account: '
        + esc(accounts[(account, chain)]) + '</p>'
        + discovery_link(
            path, "Change account", exchange=exchange
        )
        + '<h3>Trading operations</h3>'
        + (tiles or '<p>No supported operations.</p>')
        + (
            '<p class="notice">Balance and positions are read-only. '
            'Order submission is not yet available.</p>'
            if path == "/futures" else
            '<p class="notice">Discovery is available. '
            'Trading operations are not yet available.</p>'
        )
    )


class WebTradeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32

    def __init__(self, address, config):
        self.config = config
        self.auth = AuthStore()
        self.desks = {}
        self.desk_lock = threading.RLock()
        self.connection_slots = threading.BoundedSemaphore(32)
        super().__init__(address, WebTradeHandler)

    def desk(self, path):
        with self.desk_lock:
            if path not in self.desks:
                self.desks[path] = create_desk(path)

            return self.desks[path]

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(10)
        return sock, address

    def process_request(self, request, client_address):
        if not self.connection_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return

        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connection_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connection_slots.release()


class WebTradeHandler(BaseHTTPRequestHandler):
    server_version = "WebTrade"
    sys_version = ""
    protocol_version = "HTTP/1.0"

    def log_message(self, format, *args):
        # Do not log request URLs, form bodies or credentials.
        pass

    def _token(self):
        try:
            cookie = SimpleCookie()
            cookie.load(self.headers.get("Cookie", ""))
            morsel = cookie.get(COOKIE_NAME)
            return morsel.value if morsel else ""
        except Exception:
            return ""

    def _cookie(self, token, clear=False):
        value = "" if clear else token
        max_age = 0 if clear else SESSION_TTL

        return (
            f"{COOKIE_NAME}={value}; Path=/; "
            f"Max-Age={max_age}; HttpOnly; SameSite=Strict"
        )

    def _respond(
        self, status, content="", *,
        content_type="text/html; charset=utf-8",
        cookie=None, location=None,
    ):
        body = content.encode("utf-8")

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'self'; "
            "form-action 'self'; frame-ancestors 'none'; "
            "base-uri 'none'",
        )

        if cookie is not None:
            self.send_header("Set-Cookie", cookie)

        if location is not None:
            self.send_header("Location", location)

        if status == 429:
            self.send_header("Retry-After", str(LOGIN_WINDOW))

        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location, cookie=None):
        self._respond(303, cookie=cookie, location=location)

    def _form(self):
        if self.headers.get("Transfer-Encoding"):
            raise ValueError("Unsupported transfer encoding")

        if self.headers.get_content_type() != (
            "application/x-www-form-urlencoded"
        ):
            raise ValueError("Unsupported content type")

        lengths = self.headers.get_all("Content-Length") or []

        if len(lengths) != 1:
            raise ValueError("Invalid content length")

        length = int(lengths[0])

        if not 0 < length <= MAX_BODY:
            raise ValueError("Invalid request size")

        raw = self.rfile.read(length)

        if len(raw) != length:
            raise ValueError("Incomplete request")

        values = parse_qs(
            raw.decode("utf-8"),
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=8,
            errors="strict",
        )

        if any(len(items) != 1 for items in values.values()):
            raise ValueError("Duplicate form fields")

        return {key: items[0] for key, items in values.items()}

    def do_GET(self):
        path = urlsplit(self.path).path

        if path == "/style.css":
            self._respond(
                200, CSS,
                content_type="text/css; charset=utf-8",
            )
            return

        if path not in {"/", "/login", *MODULES}:
            self._respond(404, page("<h2>Not found</h2>"))
            return

        token = self._token()
        session = self.server.auth.get(token)

        if session is not None and session.authenticated:
            if path == "/login":
                self._redirect("/")
            elif path == "/":
                self._respond(200, home_page(session))
            elif path in {"/futures", "/spot"}:
                try:
                    status, content = discovery_page(
                        session, path,
                        self.server.desk(path),
                        urlsplit(self.path).query,
                    )
                except Exception:
                    status = 503
                    content = page(
                        '<section class="panel">'
                        + header(session)
                        + '<a href="/">Home</a>'
                        + '<p class="error">'
                          'Trading discovery unavailable. '
                          'Please try again later.</p></section>'
                    )

                self._respond(status, content)
            else:
                self._respond(200, module_page(session, path))
            return

        if path != "/login":
            self._redirect("/login")
            return

        cookie = None

        if session is None:
            token, session = self.server.auth.create()

            if session is None:
                self._respond(503, page("<h2>Try again later</h2>"))
                return

            cookie = self._cookie(token)

        self._respond(
            200,
            login_page(session, self.server.config.hint),
            cookie=cookie,
        )

    def do_POST(self):
        path = urlsplit(self.path).path

        if path not in {
            "/login", "/logout", "/futures/resolve"
        }:
            self._respond(404, page("<h2>Not found</h2>"))
            return

        try:
            form = self._form()
        except (ValueError, UnicodeError, OSError):
            self._respond(400, page("<h2>Invalid request</h2>"))
            return

        token = self._token()
        csrf = form.get("csrf", "")

        if path == "/futures/resolve":
            session = self.server.auth.get(token)

            if (
                session is None
                or not session.authenticated
                or not hmac.compare_digest(
                    csrf.encode("utf-8"),
                    session.csrf.encode("utf-8"),
                )
            ):
                self._respond(
                    403, page("<h2>Access denied</h2>")
                )
                return

            if set(form) != {
                "csrf", "exchange", "account",
                "chain", "symbol"
            }:
                self._respond(
                    400, page("<h2>Invalid request</h2>")
                )
                return

            selection = {
                key: form[key]
                for key in ("exchange", "account", "chain")
            }

            status, content = instrument_resolution_page(
                session,
                self.server.desk("/futures"),
                selection,
                form["symbol"],
            )

            self._respond(status, content)
            return

        if path == "/logout":
            if not self.server.auth.logout(token, csrf):
                self._respond(403, page("<h2>Access denied</h2>"))
                return

            self._redirect(
                "/login",
                cookie=self._cookie("", clear=True),
            )
            return

        status, new_token = self.server.auth.login(
            self.client_address[0],
            token,
            csrf,
            form.get("password", ""),
            self.server.config.password,
        )

        if status == "ok":
            self._redirect("/", cookie=self._cookie(new_token))
            return

        if status == "csrf":
            self._respond(403, page("<h2>Access denied</h2>"))
            return

        if status == "unavailable":
            self._respond(503, page("<h2>Try again later</h2>"))
            return

        session = self.server.auth.get(token)

        if session is None:
            self._redirect("/login")
            return

        limited = status == "limited"

        self._respond(
            429 if limited else 401,
            login_page(
                session,
                self.server.config.hint,
                "Too many login attempts. Try again later."
                if limited else "Incorrect password.",
            ),
        )


def main():
    parser = argparse.ArgumentParser(description="WebTrade")
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate configuration without opening a port",
    )
    args = parser.parse_args()

    try:
        config = WebConfig.load()
    except (ValueError, OSError) as exc:
        parser.exit(2, f"WebTrade configuration error: {exc}\n")

    if args.check_config:
        print("WebTrade configuration valid")
        print(f"Bind address: {config.host}:{config.port}")
        return

    try:
        with WebTradeServer(
            (config.host, config.port), config
        ) as server:
            print(
                f"WebTrade listening on "
                f"{config.host}:{config.port}",
                flush=True,
            )
            print(
                "WARNING: HTTP transport is not encrypted.",
                flush=True,
            )
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        parser.exit(1, f"WebTrade server error: {exc}\n")


if __name__ == "__main__":
    main()
