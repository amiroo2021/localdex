"""Portable WebTrade HTTP frontend.

This foundation deliberately exposes no trading execution endpoints.
"""

from plugins.trade.canonical import format_position_funding

import argparse
import hmac
import html
import ipaddress
import secrets
import ssl
from webtrade_tls import renew_certificate
import logging
from pathlib import Path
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
    https: bool = False
    ssl_cert: str = ""
    ssl_key: str = ""
    public_ip: str = ""
    certbot: str = ""

    def tls_context(self):
        if not self.https:
            return None

        if not self.ssl_cert or not self.ssl_key:
            raise ValueError(
                "HTTPS requires WEB_SSL_CERT and WEB_SSL_KEY"
            )

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.options |= ssl.OP_NO_COMPRESSION
        context.load_cert_chain(
            certfile=self.ssl_cert,
            keyfile=self.ssl_key,
        )
        return context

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

        https_value = (
            values.get("WEB_HTTPS") or "0"
        ).strip().lower()

        if https_value not in (
            "0", "1", "false", "true", "no", "yes"
        ):
            raise ValueError("Invalid WEB_HTTPS value")

        https = https_value in ("1", "true", "yes")

        if https and len(password) < 12:
            raise ValueError(
                "HTTPS requires a password of at least 12 characters"
            )

        return cls(
            password=password,
            hint=values.get("WEB_HINT") or "",
            host=host,
            port=port,
            https=https,
            ssl_cert=values.get("WEB_SSL_CERT") or "",
            ssl_key=values.get("WEB_SSL_KEY") or "",
            public_ip=values.get("WEB_PUBLIC_IP") or "",
            certbot=values.get("WEB_CERTBOT") or "",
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
        self.order_previews = {}

    def _prune(self):
        now = self.clock()

        for token, session in list(self.sessions.items()):
            if session.expires <= now:
                del self.sessions[token]

        for token, preview in list(self.order_previews.items()):
            if token not in self.sessions or preview[1] <= now:
                del self.order_previews[token]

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
            self.order_previews.pop(token, None)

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


CSS = '\n:root {\n    color-scheme: light dark;\n    --bg: #f4f6fa;\n    --panel: #ffffff;\n    --text: #172033;\n    --muted: #64748b;\n    --border: #dbe2ea;\n    --blue: #2563eb;\n}\n@media (prefers-color-scheme: dark) {\n    :root {\n        --bg: #10141c;\n        --panel: #19212d;\n        --text: #e5eaf2;\n        --muted: #a0aec0;\n        --border: #344155;\n        --blue: #3b82f6;\n    }\n}\n* { box-sizing: border-box; }\nbody {\n    margin: 0;\n    background: var(--bg);\n    color: var(--text);\n    font: 16px system-ui, sans-serif;\n}\nmain {\n    max-width: 760px;\n    margin: 48px auto;\n    padding: 20px;\n}\n.panel {\n    background: var(--panel);\n    border: 1px solid var(--border);\n    border-radius: 16px;\n    padding: 28px;\n}\n.login { max-width: 420px; margin: auto; }\nheader {\n    display: flex;\n    align-items: center;\n    justify-content: space-between;\n    gap: 12px;\n    margin-bottom: 28px;\n}\nh1 { font-size: 30px; margin: 0; }\nh2 { font-size: 22px; }\np { line-height: 1.5; }\n.muted, small { color: var(--muted); }\nlabel { display: block; margin-bottom: 8px; }\ninput {\n    width: 100%;\n    padding: 14px;\n    border: 1px solid var(--border);\n    border-radius: 9px;\n    background: var(--bg);\n    color: var(--text);\n    font: inherit;\n}\nbutton, .button {\n    display: inline-block;\n    padding: 12px 18px;\n    border: 0;\n    border-radius: 9px;\n    background: var(--blue);\n    color: white;\n    cursor: pointer;\n    font: inherit;\n    text-decoration: none;\n}\n.login button { width: 100%; margin-top: 16px; }\n.secondary {\n    background: var(--bg);\n    color: var(--text);\n    border: 1px solid var(--border);\n}\n.tile {\n    display: block;\n    color: var(--text);\n    text-decoration: none;\n    border: 1px solid var(--border);\n    border-radius: 12px;\n    padding: 22px;\n    margin-top: 14px;\n}\n.tile:hover { border-color: var(--blue); }\n.tile strong { display: block; font-size: 20px; }\n.tile span { display: block; margin-top: 6px; }\ndetails { margin-top: 20px; }\nsummary { cursor: pointer; color: var(--muted); }\n.error { color: #dc2626; }\n.notice {\n    padding: 14px;\n    border: 1px solid var(--border);\n    border-radius: 9px;\n}\nfooter {\n    margin-top: 24px;\n    text-align: center;\n    color: var(--muted);\n    font-size: 13px;\n}\n@media (max-width: 480px) {\n    main { margin: 12px auto; padding: 12px; }\n    .panel { padding: 20px; }\n}\n\n.order-directions {\n    display: grid;\n    grid-template-columns: 1fr 1fr;\n    gap: 12px;\n    margin: 12px 0;\n}\n.order-directions label {\n    padding: 12px;\n    border-radius: 8px;\n    font-weight: 600;\n}\n.order-buy {\n    color: #2563eb;\n    border: 1px solid #2563eb;\n}\n.order-sell {\n    color: #dc2626;\n    border: 1px solid #dc2626;\n}\n.order-directions input {\n    width: auto;\n}\nselect {\n    width: 100%;\n    padding: 10px;\n    border-radius: 8px;\n    font: inherit;\n}\nbutton:disabled {\n    opacity: 0.55;\n    cursor: not-allowed;\n}\n'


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
    "/exchange": (
        "Exchange Aggregates",
        "Multi-account balances, positions, orders and USD PnL",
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
            + '<p><strong>Funding:</strong> '
            + esc(format_position_funding(position)) + '</p>'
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

    if groups is not None:
        grouped = sum(g.order_count for g in groups)
        data = getattr(response, "data", None) or {}
        if (
            type(count) is int
            and count >= grouped
            and not data.get("orders_partial")
        ):
            if count != grouped:
                content += read_fields([
                    ("Grouped orders", grouped),
                    ("Other active orders", count - grouped),
                ])
        else:
            content += "<p>Order count unavailable or partial.</p>"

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




ORDER_PREVIEW_TTL = 300


def order_hidden_fields(values):
    return "".join(
        '<input type="hidden" name="' + esc(str(key))
        + '" value="' + esc(str(value)) + '">'
        for key, value in values.items()
    )


def instrument_info(response):
    from dataclasses import asdict, is_dataclass

    instrument = getattr(response, "instrument", None)

    if isinstance(instrument, dict):
        info = dict(instrument)
    elif is_dataclass(instrument):
        info = asdict(instrument)
    else:
        info = {}

    data = getattr(response, "data", None)

    if isinstance(data, dict):
        for key in (
            "candidates", "bid", "ask",
            "contract_size", "volume_step",
            "volume_min", "volume_max",
        ):
            if key in data and not info.get(key):
                info[key] = data[key]

    return info


def order_market_supported(desk, exchange):
    return "market_order" in set(
        desk.capabilities(exchange) or []
    )


def positive_order_decimal(value):
    import re
    from decimal import Decimal

    value = str(value).strip()

    if not re.fullmatch(
        r"[0-9]{1,18}(?:[.][0-9]{1,18})?",
        value,
    ):
        raise ValueError("Invalid numeric value.")

    number = Decimal(value)

    if not number.is_finite() or number <= 0:
        raise ValueError("Value must be positive.")

    return format(number, "f")


def order_entry_form(session, desk, selection, info):
    native = str(info.get("symbol") or "")

    if not native:
        return '<p class="error">Instrument unavailable.</p>'

    hidden = order_hidden_fields({
        **selection,
        "csrf": session.csrf,
        "symbol": native,
    })

    market_option = (
        '<option value="market">Market</option>'
        if order_market_supported(
            desk, selection["exchange"]
        )
        else ""
    )

    return (
        '<h3>Order details</h3>'
        '<form method="post" action="/futures/order-preview">'
        + hidden
        + '<label>Direction</label>'
        '<div class="order-directions">'
        '<label class="order-buy">'
        '<input type="radio" name="side" '
        'value="buy" required> BUY / LONG</label>'
        '<label class="order-sell">'
        '<input type="radio" name="side" '
        'value="sell" required> SELL / SHORT</label>'
        '</div>'
        '<label for="order_type">Order type</label>'
        '<select id="order_type" name="order_type">'
        '<option value="limit">Limit</option>'
        + market_option
        + '</select>'
        '<label for="volume">Volume</label>'
        '<input id="volume" name="volume" '
        'inputmode="decimal" maxlength="37" required>'
        '<p class="muted">Use the same volume units '
        'as the Telegram trading wizard.</p>'
        '<label for="price">Limit price</label>'
        '<input id="price" name="price" '
        'inputmode="decimal" maxlength="37">'
        '<p class="muted">Leave price empty for Market.</p>'
        '<button type="submit">Review order</button>'
        '</form>'
    )


def prepare_futures_order(desk, form):
    selection = {
        key: form[key]
        for key in ("exchange", "account", "chain")
    }

    side = form["side"]
    order_type = form["order_type"]

    if side not in {"buy", "sell"}:
        raise ValueError("Invalid direction.")

    if order_type not in {"limit", "market"}:
        raise ValueError("Invalid order type.")

    volume = positive_order_decimal(form["volume"])

    if order_type == "limit":
        price = positive_order_decimal(form["price"])
    else:
        if form["price"].strip():
            raise ValueError("Market price must be empty.")
        price = None

    status, response = resolve_futures_instrument(
        desk, selection, form["symbol"]
    )

    if status != 200 or response is None:
        raise ValueError("Instrument unavailable.")

    info = instrument_info(response)

    if (
        not response.success
        or info.get("candidates")
        or not info.get("symbol")
    ):
        raise ValueError("Select an exact instrument.")

    native = str(info["symbol"])

    if native != form["symbol"]:
        raise ValueError("Instrument changed.")

    caps = set(
        desk.capabilities(selection["exchange"]) or []
    )

    if "new_order" not in caps:
        raise ValueError("New orders unavailable.")

    if (
        order_type == "market"
        and not order_market_supported(
            desk, selection["exchange"]
        )
    ):
        raise ValueError("Market orders unavailable.")

    request = {
        "operation": "new_order",
        "exchange": selection["exchange"],
        "account": selection["account"],
        "symbol": native,
        "side": side,
        "order_type": order_type,
        "volume": volume,
    }

    if selection["chain"]:
        request["chain"] = selection["chain"]

    if price is not None:
        request["price"] = price

    return request



def consume_order_preview(auth, token, csrf, confirmation):
    with auth.lock:
        session = auth.get(token)

        if session is None or not session.authenticated:
            return 403, None, None

        if not hmac.compare_digest(
            csrf.encode("utf-8"),
            session.csrf.encode("utf-8"),
        ):
            return 403, session, None

        preview = auth.order_previews.get(token)

        if preview is None:
            return 409, session, None

        expected, expires, request = preview

        if expires <= auth.clock():
            auth.order_previews.pop(token, None)
            return 409, session, None

        if not hmac.compare_digest(
            confirmation.encode("utf-8"),
            expected.encode("utf-8"),
        ):
            return 409, session, None

        # Consume before any exchange execution.
        auth.order_previews.pop(token, None)

        return 200, session, dict(request)


def execute_confirmed_futures_order(desk, request):
    if request.get("operation") != "new_order":
        return "uncertain", None
    live_request = dict(request)
    live_request["dry_run"] = False

    try:
        response = desk.execute(live_request)
    except Exception:
        return "uncertain", None

    if (
        getattr(response, "operation", None) != "new_order"
        or getattr(response, "exchange", None)
        != request["exchange"]
        or getattr(response, "account", None)
        != request["account"]
    ):
        return "uncertain", None

    if not getattr(response, "success", False):
        # An error can occur after exchange acceptance.
        # Never automatically retry.
        return "uncertain", None

    order = getattr(response, "order", None)

    if order is None:
        return "uncertain", None

    status = str(
        getattr(order, "status", "") or ""
    ).strip().lower()

    if status in {
        "dry_run", "preview", "built", "simulated",
        "failed", "error", "rejected",
    }:
        return "uncertain", None

    if getattr(order, "verified", None) is True:
        return "verified", order

    return "unverified", order


def futures_order_result_page(session, request, outcome, order):
    selection = {
        "exchange": request["exchange"],
        "account": request["account"],
        "chain": request.get("chain", ""),
    }

    if outcome == "verified":
        heading = "Order submitted and verified"
        notice = (
            "The trading backend reports that the order "
            "was submitted and verified."
        )
    elif outcome == "unverified":
        heading = "Submission reported - verification pending"
        notice = (
            "The backend reported submission, but "
            "exchange verification is not confirmed. "
            "Check positions and orders before placing another order."
        )
    else:
        heading = "Order outcome uncertain"
        notice = (
            "The order may have reached the exchange. "
            "Do not submit it again until you have checked "
            "positions, open orders and exchange history."
        )

    fields = [
        ("Exchange", request["exchange"]),
        ("Account", request["account"]),
        ("Instrument", request["symbol"]),
        ("Direction", request["side"].upper()),
        ("Order type", request["order_type"].upper()),
        ("Requested volume", request["volume"]),
        ("Requested price", request.get("price", "Market")),
    ]

    if order is not None:
        fields.extend([
            ("Submitted volume",
                getattr(order, "submitted_volume", None)),
            ("Submitted price",
                getattr(order, "submitted_price", None)),
            ("Exchange order ID",
                getattr(order, "exchange_order_id", None)),
            ("Client order ID",
                getattr(order, "client_order_id", None)),
            ("Backend status",
                getattr(order, "status", None)),
        ])

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>' + esc(heading) + '</h2>'
        + '<div class="tile">'
        + read_fields(fields)
        + '</div>'
        + '<p class="notice">' + esc(notice) + '</p>'
        + discovery_link(
            "/futures",
            "Check positions and orders",
            **selection,
            operation="positions_orders"
        )
        + discovery_link(
            "/futures",
            "Back to operations",
            **selection
        )
        + '</section>'
    )


def live_confirmation_form(session, confirmation):
    return (
        '<form method="post" action="/futures/order-confirm">'
        + order_hidden_fields({
            "csrf": session.csrf,
            "confirmation": confirmation,
        })
        + '<p class="notice">'
        'Confirmation submits a real order to the exchange.'
        '</p>'
        '<button type="submit">Confirm Live Order</button>'
        '</form>'
    )


def order_preview_page(session, request, confirmation=None):
    selection = {
        "exchange": request["exchange"],
        "account": request["account"],
        "chain": request.get("chain", ""),
    }

    direction = (
        "🔵 BUY" if request["side"] == "buy"
        else "🔴 SELL"
    )

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>Confirm New Order</h2>'
        + '<div class="tile">'
        + read_fields([
            ("Exchange", request["exchange"]),
            ("Account", request["account"]),
            ("Instrument", request["symbol"]),
            ("Direction", direction),
            ("Type", request["order_type"].upper()),
            ("Volume", request["volume"]),
            ("Price", request.get("price", "Market")),
        ])
        + '</div>'
        + (
            live_confirmation_form(session, confirmation)
            if confirmation
            else '<button type="button" disabled>'
                 'Confirm Order - not yet enabled</button>'
        )
        + (
            '<form method="post" action="/futures/order-edit">'
            + order_hidden_fields({
                "csrf": session.csrf,
                "confirmation": confirmation,
            })
            + '<button type="submit">Edit order</button></form>'
            if confirmation
            else discovery_link(
                "/futures", "Edit order",
                **selection, operation="new_order"
            )
        )
        + discovery_link(
            "/futures", "Back to operations",
            **selection
        )
        + '</section>'
    )


def instrument_selection(session, selection, flow="new_order"):
    if flow not in {"new_order", "ladder"}:
        raise ValueError("Invalid instrument flow")

    title = "Ladder" if flow == "ladder" else "New Order"
    route = (
        "/futures/ladder-resolve"
        if flow == "ladder" else "/futures/resolve"
    )

    hidden = "".join(
        '<input type="hidden" name="' + esc(key)
        + '" value="' + esc(value) + '">'
        for key, value in {
            **selection, "csrf": session.csrf
        }.items()
    )

    return (
        '<h3>' + title + '</h3>' +
        '<p>Select instrument</p>'
        '<form method="post" action="' + route + '">'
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
        '<form method="post" action="' + route + '">'
        + hidden
        + '<label for="symbol">Symbol</label>'
        '<input id="symbol" name="symbol" '
        'maxlength="80" required '
        'placeholder="e.g. ZEC">'
        '<button type="submit">Resolve instrument</button>'
        '</form>'
    )


def resolve_futures_instrument(
    desk, selection, symbol, flow="new_order"
):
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

    if flow == "ladder":
        if "ladder" not in caps:
            return 404, None
    elif flow == "new_order":
        if not caps.intersection({"new_order", "market_order"}):
            return 404, None
    else:
        return 400, None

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



def futures_leverage_panel(
    session, desk, selection, symbol, flow
):
    from plugins.trade.leverage import read_leverage

    try:
        caps = set(
            desk.capabilities(selection["exchange"]) or []
        )
    except Exception:
        return ""

    if "get_leverage" not in caps:
        return ""

    info = read_leverage(
        desk,
        selection["exchange"],
        selection["account"],
        symbol,
        selection.get("chain", ""),
    )

    hidden = order_hidden_fields({
        **selection,
        "csrf": session.csrf,
        "symbol": symbol,
        "flow": flow,
    })

    if info is None:
        return (
            '<h3>Leverage</h3>'
            '<p class="notice">Leverage unavailable.</p>'
            '<form method="post" '
            'action="/futures/leverage-refresh">'
            + hidden
            + '<button type="submit">Refresh Leverage</button>'
            '</form>'
        )

    content = (
        '<h3>Leverage</h3>'
        '<div class="tile">'
        + read_fields([
            ("Current leverage", f"{info.current}x"),
            ("Maximum leverage", f"{info.maximum}x"),
            ("Margin mode", info.margin_mode.capitalize()),
        ])
        + '</div>'
    )

    if "set_leverage" not in caps:
        return content

    if info.current < info.maximum:
        content += (
            '<form method="post" '
            'action="/futures/leverage-preview">'
            + hidden
            + order_hidden_fields({
                "leverage": info.maximum,
            })
            + '<button type="submit">Set Maximum ('
            + str(info.maximum)
            + 'x)</button></form>'
        )

    content += (
        '<form method="post" '
        'action="/futures/leverage-preview">'
        + hidden
        + '<label for="leverage">Change Leverage</label>'
        '<input id="leverage" name="leverage" '
        'type="number" min="1" max="'
        + str(info.maximum)
        + '" step="1" value="'
        + str(info.current)
        + '" required>'
        '<button type="submit">Review Leverage Change</button>'
        '</form>'
    )

    return content


def prepare_futures_leverage(desk, form):
    from plugins.trade.leverage import read_leverage

    selection = {
        key: form[key]
        for key in ("exchange", "account", "chain")
    }

    flow = form["flow"]
    symbol = form["symbol"]

    if flow not in {"new_order", "ladder"}:
        raise ValueError("Invalid flow")

    status, response = resolve_futures_instrument(
        desk, selection, symbol, flow=flow
    )

    if status != 200 or response is None or not response.success:
        raise ValueError("Instrument unavailable")

    resolved = instrument_info(response)

    if (
        resolved.get("symbol") != symbol
        or resolved.get("candidates")
    ):
        raise ValueError("Exact instrument required")

    caps = set(
        desk.capabilities(selection["exchange"]) or []
    )

    if not {"get_leverage", "set_leverage"}.issubset(caps):
        raise ValueError("Leverage changes unavailable")

    info = read_leverage(
        desk,
        selection["exchange"],
        selection["account"],
        symbol,
        selection["chain"],
    )

    if info is None:
        raise ValueError("Leverage unavailable")

    target = info.validate_target(form["leverage"])

    return {
        "operation": "set_leverage",
        **selection,
        "symbol": symbol,
        "flow": flow,
        "leverage": target,
        "_web_leverage_info": info.to_dict(),
    }


def futures_leverage_return_form(session, stored):
    route = (
        "/futures/ladder-resolve"
        if stored["flow"] == "ladder"
        else "/futures/resolve"
    )

    return (
        '<form method="post" action="' + route + '">'
        + order_hidden_fields({
            "csrf": session.csrf,
            "exchange": stored["exchange"],
            "account": stored["account"],
            "chain": stored["chain"],
            "symbol": stored["symbol"],
        })
        + '<button type="submit">Return to Trading</button>'
        '</form>'
    )


def futures_leverage_preview_page(
    session, stored, confirmation
):
    info = stored["_web_leverage_info"]

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>Confirm Leverage Change</h2>'
        + read_fields([
            ("Exchange", stored["exchange"]),
            ("Account", stored["account"]),
            ("Instrument", stored["symbol"]),
            ("Current leverage", f"{info['current']}x"),
            ("New leverage", f"{stored['leverage']}x"),
            ("Maximum leverage", f"{info['maximum']}x"),
            ("Margin mode", info["margin_mode"]),
        ])
        + '<p class="notice">'
        'This changes the live exchange setting and may affect '
        'existing positions, margin and liquidation risk. '
        'Margin mode will remain unchanged.'
        '</p>'
        '<form method="post" '
        'action="/futures/leverage-confirm">'
        + order_hidden_fields({
            "csrf": session.csrf,
            "confirmation": confirmation,
        })
        + '<button type="submit">Confirm Leverage Change</button>'
        '</form>'
        + futures_leverage_return_form(session, stored)
        + '</section>'
    )


def execute_confirmed_futures_leverage(desk, stored):
    from plugins.trade.leverage import (
        LeverageInfo, change_leverage, read_leverage,
    )

    if stored.get("operation") != "set_leverage":
        return "wrong_type", None

    try:
        before = LeverageInfo(**stored["_web_leverage_info"])

        if before.symbol != stored["symbol"]:
            return "unavailable", None

        target = before.validate_target(stored["leverage"])

        fresh = prepare_futures_leverage(desk, {
            **stored,
            "leverage": target,
        })

        if fresh != stored:
            return "changed", None

    except Exception:
        return "unavailable", None

    if target == before.current:
        return "unchanged", before

    try:
        response = change_leverage(
            desk,
            stored["exchange"],
            stored["account"],
            before,
            target,
            stored["chain"],
        )

        acknowledged = (
            response.success is True
            and (response.data or {}).get("verified") is True
        )

    except Exception:
        acknowledged = False

    # Always read back, including after an uncertain response.
    # Never automatically repeat the write.
    after = read_leverage(
        desk,
        stored["exchange"],
        stored["account"],
        stored["symbol"],
        stored["chain"],
    )

    if (
        acknowledged
        and after is not None
        and after.current == target
        and after.margin_mode == before.margin_mode
    ):
        return "verified", after

    return "uncertain", after


def futures_leverage_result_page(
    session, stored, outcome, actual
):
    messages = {
        "verified": "Leverage updated and verified",
        "unchanged": "Leverage already at requested value",
        "changed": "Leverage changed since review. Review again.",
        "unavailable": "Leverage change unavailable",
        "uncertain": (
            "Change not confirmed. Refresh leverage "
            "before attempting another change."
        ),
    }

    content = (
        '<section class="panel">'
        + header(session)
        + '<h2>'
        + esc(messages.get(outcome, "Leverage unavailable"))
        + '</h2>'
    )

    if actual is not None:
        content += read_fields([
            ("Instrument", actual.symbol),
            ("Current leverage", f"{actual.current}x"),
            ("Maximum leverage", f"{actual.maximum}x"),
            ("Margin mode", actual.margin_mode),
        ])

    return page(
        content
        + futures_leverage_return_form(session, stored)
        + '</section>'
    )



def _instrument_picker_label(candidate, native):
    from plugins.trade.instrument_picker import (
        candidate_liquidity_label,
    )

    label = str(native)

    if isinstance(candidate, dict):
        price = candidate.get("price")
        if price not in (None, ""):
            label += " · " + str(price)

        liquidity = candidate_liquidity_label(candidate)

        if liquidity:
            label += " · " + liquidity

    return label


def instrument_resolution_page(
    session, desk, selection, symbol, flow="new_order"
):
    if flow not in {"new_order", "ladder"}:
        raise ValueError("Invalid instrument flow")

    title = "Ladder" if flow == "ladder" else "New Order"
    route = (
        "/futures/ladder-resolve"
        if flow == "ladder" else "/futures/resolve"
    )

    back = discovery_link(
        "/futures", "Back to instrument selection",
        **selection, operation=flow
    )

    def render(status, content):
        return status, page(
            '<section class="panel">'
            + header(session)
            + '<h2>' + title + '</h2>'
            + read_fields([
                ("Exchange", selection["exchange"]),
                ("Account", selection["account"]),
                ("Requested instrument", symbol),
            ])
            + content + back + '</section>'
        )

    try:
        status, response = resolve_futures_instrument(
            desk, selection, symbol, flow=flow
        )

        if response is None:
            return render(
                status,
                '<p class="error">'
                'Instrument resolution unavailable.</p>'
            )

        info = instrument_info(response)

        candidates = info.get("candidates") or []

        if selection["exchange"].lower() != "mt5":
            from plugins.trade.instrument_picker import (
                build_priced_candidates,
                candidate_symbol,
                is_instrument_lookup_unavailable,
            )

            caps = list(
                desk.capabilities(selection["exchange"]) or []
            )

            error = getattr(response, "error", None)

            if is_instrument_lookup_unavailable(
                getattr(error, "code", None),
                getattr(response, "data", None),
            ):
                return render(
                    502,
                    '<p class="error">'
                    'Instrument lookup unavailable.</p>'
                )

            if candidates or "list_instruments" in caps:
                primary = (
                    info.get("symbol")
                    if response.success else None
                )

                ranked = build_priced_candidates(
                    desk,
                    selection["exchange"],
                    selection["account"],
                    symbol,
                    primary_native=primary,
                    agent_candidates=candidates,
                    capabilities=caps,
                    chain=selection.get("chain", ""),
                    market_type="perp",
                )

                if not ranked:
                    return render(
                        422,
                        '<p class="error">'
                        'No eligible instrument found.</p>'
                    )

                if (
                    len(ranked) == 1
                    and primary
                    and candidate_symbol(ranked[0]) == primary
                ):
                    candidates = []
                else:
                    candidates = ranked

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
                        '<form method="post" '
                        'action="' + route + '">'
                        + order_hidden_fields({
                            **selection,
                            "csrf": session.csrf,
                            "symbol": native,
                        })
                        + '<button type="submit">'
                        + esc(_instrument_picker_label(candidate, native))
                        + '</button></form>'
                    )

            return render(
                200,
                content
                + '<p>Select an exact instrument.</p>'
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
                ("Price tick", info.get("price_increment")
                    or info.get("price_tick")),
                ("Size increment", info.get("size_increment")
                    or info.get("size_step")),
                ("Minimum size", info.get("minimum_size")
                    or info.get("min_qty")),
                ("Minimum notional", info.get("minimum_notional")),
                ("Contract size", info.get("contract_size")),
                ("Volume step", info.get("volume_step")),
                ("Bid", info.get("bid")),
                ("Ask", info.get("ask")),
            ])
            + '</div>'
            + futures_leverage_panel(
                session, desk, selection,
                info["symbol"], flow
            )
            + (
                ladder_entry_form(
                    session, desk, selection, info
                )
                if flow == "ladder"
                else order_entry_form(
                    session, desk, selection, info
                )
            )
        )

        return render(200, content)

    except Exception:
        return render(
            502,
            '<p class="error">'
            'Instrument resolution failed. Try again.</p>'
        )



FUTURES_MANAGEMENT_OPERATIONS = {
    "Cancel Orders": "cancel_orders",
    "Manage Positions": "manage_positions",
}


def futures_management_actions(capabilities, operation):
    caps = set(capabilities)

    if operation == "cancel_orders":
        definitions = (
            ("cancel_order", "Cancel Individual Order"),
            ("cancel_order_group", "Cancel Order Group"),
            ("cancel_orders", "Cancel Orders"),
            ("cancel_all_orders", "Cancel All Orders"),
        )
    elif operation == "manage_positions":
        definitions = (
            ("close_position", "Close Position"),
            ("set_tp", "Set Take Profit"),
            ("set_sl", "Set Stop Loss"),
        )
    else:
        return []

    return [
        (action, label)
        for action, label in definitions
        if action in caps
    ]


def futures_management_page(
    desk, exchange, account, chain, operation
):
    if operation not in FUTURES_MANAGEMENT_OPERATIONS.values():
        return 404, '<p class="notice">Unknown operation.</p>'

    try:
        caps = desk.capabilities(exchange)

        actions = futures_management_actions(caps, operation)

        if not actions:
            return 422, (
                '<p class="notice">'
                'No supported management actions were advertised.'
                '</p>'
            )

        request = {
            "operation": "positions_orders",
            "exchange": exchange,
            "account": account,
        }

        if chain:
            request["chain"] = chain

        response = desk.execute(request)

        if (
            not getattr(response, "success", False)
            or response.operation != "positions_orders"
            or response.exchange != exchange
            or response.account != account
        ):
            return 502, (
                '<p class="notice">'
                'Unable to retrieve current account state.'
                '</p>'
            )

        if operation == "cancel_orders":
            heading = "Cancel Orders"
            content = futures_order_groups(response)
        else:
            heading = "Manage Positions"
            content = futures_positions(
                getattr(response, "positions", None)
            )

        controls = "".join(
            '<button type="button" disabled>'
            + esc(label)
            + '</button>'
            for _, label in actions
        )

        return 200, (
            '<h2>' + esc(heading) + '</h2>'
            + content
            + '<h3>Supported actions</h3>'
            + '<div class="tiles">'
            + controls
            + '</div>'
            + '<p class="notice">'
            'Management execution is not yet enabled.'
            '</p>'
        )

    except Exception:
        return 502, (
            '<p class="notice">'
            'Unable to retrieve current account state.'
            '</p>'
        )



def cancel_side(value):
    value = str(value or "").strip().lower()
    return {"long": "buy", "short": "sell"}.get(value, value)


def cancellation_groups(response, exchange):
    groups = {}

    if exchange.lower() == "mt5":
        data = getattr(response, "data", None) or {}
        for row in data.get("pending_orders") or []:
            symbol = str(row.get("symbol") or "").strip()
            side = cancel_side(row.get("side"))
            ticket = str(row.get("ticket") or "").strip()

            if not symbol or side not in {"buy", "sell"}:
                raise ValueError("Invalid pending order")
            if not ticket:
                raise ValueError("Missing pending order ticket")

            key = (symbol, side, "")
            group = groups.setdefault(key, {
                "count": 0,
                "tickets": [],
            })

            if ticket in group["tickets"]:
                raise ValueError("Duplicate pending order ticket")

            group["tickets"].append(ticket)
            group["count"] += 1

        return groups

    for row in getattr(response, "order_groups", None) or []:
        symbol = str(row.symbol).strip()
        side = cancel_side(row.side)
        kind = str(getattr(row, "display_type", "") or "").strip()

        if not symbol or side not in {"buy", "sell"}:
            continue

        if not kind:
            continue

        key = (symbol, side, kind)

        group = groups.setdefault(key, {"count": 0})
        group["count"] += int(row.order_count)

    return groups


def cancellation_state(desk, selection):
    exchange = selection["exchange"]
    account = selection["account"]

    if exchange not in desk.list_exchanges():
        raise ValueError("Exchange unavailable")

    if (account, selection.get("chain", "")) not in account_options(
        desk.list_accounts(exchange)
    ):
        raise ValueError("Account unavailable")

    if "cancel_order_group" not in desk.capabilities(exchange):
        raise ValueError("Group cancellation unavailable")

    request = {
        "operation": "positions_orders",
        "exchange": exchange,
        "account": account,
    }

    if selection.get("chain"):
        request["chain"] = selection["chain"]

    response = desk.execute(request)

    if (
        not response.success
        or response.operation != "positions_orders"
        or response.exchange != exchange
        or response.account != account
    ):
        raise RuntimeError("Account state unavailable")

    return response


def non_mt5_cancellation_scope_safe(groups, symbol, side):
    """Reject ambiguous symbol-level cancellation scope."""

    if not isinstance(groups, (list, tuple)):
        return False

    if not isinstance(symbol, str) or not symbol.strip():
        return False

    if side not in {"buy", "sell"}:
        return False

    def normalized(value):
        return value.strip().upper().replace("/", "")

    target = normalized(symbol)

    if not target:
        return False

    matching = 0

    for row in groups:

        other_symbol = getattr(row, "symbol", None)

        if not isinstance(other_symbol, str):
            return False

        if not other_symbol.strip():
            return False

        if normalized(other_symbol) != target:
            continue

        other_side = cancel_side(
            getattr(row, "side", None)
        )

        count = getattr(row, "order_count", None)

        if (
            isinstance(count, bool)
            or not isinstance(count, int)
            or count <= 0
        ):
            return False

        if other_symbol != symbol or other_side != side:
            return False

        matching += 1

        if matching > 1:
            return False

        kind = str(
            getattr(row, "display_type", "") or ""
        ).upper()

        classification = str(
            getattr(row, "classification", "") or ""
        ).lower()

        if (
            kind != "LIMIT"
            or classification not in ("", "entry_limit")
            or getattr(row, "reduce_only", False)
        ):
            return False

    return matching == 1


def cancellation_controls(session, desk, selection):
    response = cancellation_state(desk, selection)
    groups = cancellation_groups(
        response, selection["exchange"]
    )

    forms = []

    for (symbol, side, kind), group in groups.items():
        if group["count"] <= 0:
            continue

        values = {
            **selection,
            "csrf": session.csrf,
            "symbol": symbol,
            "side": side,
            "order_type": kind,
        }

        label = (
            ("🔵 " if side == "buy" else "🔴 ")
            + symbol + " " + side.upper()
            + (" " + kind if kind else "")
            + " — " + str(group["count"]) + " orders"
        )

        if (
            selection["exchange"].lower() != "mt5"
            and not non_mt5_cancellation_scope_safe(
                getattr(response, "order_groups", None),
                symbol,
                side,
            )
        ):
            forms.append(
                '<p class="notice">'
                + esc(label)
                + ' — Cancellation unavailable: '
                'ambiguous or protected order scope.'
                '</p>'
            )
            continue

        forms.append(
            '<form method="post" action="/futures/cancel-preview">'
            + order_hidden_fields(values)
            + '<button type="submit">'
            + esc(label)
            + '</button></form>'
        )

    return (
        '<h3>Select group to cancel</h3>'
        + (
            "".join(forms)
            or '<p>No cancellable order groups reported.</p>'
        )
    )


def _original_prepare_group_cancellation(desk, form):
    selection = {
        key: form[key]
        for key in ("exchange", "account", "chain")
    }

    response = cancellation_state(desk, selection)
    groups = cancellation_groups(
        response, selection["exchange"]
    )

    key = (
        form["symbol"],
        form["side"],
        form["order_type"],
    )

    group = groups.get(key)

    if not group or group["count"] <= 0:
        raise ValueError("Order group unavailable")

    symbol, side, kind = key

    request = {
        "operation": "cancel_order_group",
        "exchange": selection["exchange"],
        "account": selection["account"],
        "symbol": symbol,
        "side": side,
    }

    if selection["chain"]:
        request["chain"] = selection["chain"]

    if kind:
        request["order_type"] = kind

    if selection["exchange"].lower() == "mt5":
        request["tickets"] = list(group["tickets"])

    return request, group["count"]


def cancellation_review(session, request, count, confirmation):
    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>Confirm Group Cancellation</h2>'
        + read_fields([
            ("Exchange", request["exchange"]),
            ("Account", request["account"]),
            ("Instrument", request["symbol"]),
            ("Side", request["side"].upper()),
            ("Order type", request.get("order_type", "All pending types")),
            ("Orders at review", count),
        ])
        + '<p class="notice">'
          'This is a live cancellation of the selected group. '
          'Orders may change before execution.'
          '</p>'
        + '<form method="post" action="/futures/cancel-confirm">'
        + order_hidden_fields({
            "csrf": session.csrf,
            "confirmation": confirmation,
        })
        + '<button type="submit">Confirm Live Cancellation</button>'
        + '</form>'
        + discovery_link(
            "/futures", "Back to orders",
            exchange=request["exchange"],
            account=request["account"],
            chain=request.get("chain", ""),
            operation="cancel_orders",
        )
        + '</section>'
    )


def _original_execute_group_cancellation(desk, request):
    if request.get("operation") != "cancel_order_group":
        raise ValueError("Invalid cancellation operation")

    if "cancel_order_group" not in desk.capabilities(
        request["exchange"]
    ):
        raise ValueError("Cancellation unavailable")

    if request["exchange"].lower() == "mt5":
        selection = {
            "exchange": request["exchange"],
            "account": request["account"],
            "chain": request.get("chain", ""),
        }

        reviewed = request.get("tickets")

        if (
            not isinstance(reviewed, (list, tuple))
            or not reviewed
            or any(
                not isinstance(ticket, str)
                or not ticket.isascii()
                or not ticket.isdecimal()
                or int(ticket) <= 0
                for ticket in reviewed
            )
            or len(set(reviewed)) != len(reviewed)
        ):
            return "Cancellation scope changed — review again", None

        try:
            fresh, count = _original_prepare_group_cancellation(
                desk,
                {
                    **selection,
                    "symbol": request["symbol"],
                    "side": request["side"],
                    "order_type": request.get("order_type", ""),
                },
            )
        except (ValueError, RuntimeError):
            return "Cancellation scope changed — review again", None

        current = fresh.get("tickets", [])

        if (
            count != len(reviewed)
            or len(current) != len(reviewed)
            or sorted(current) != sorted(reviewed)
        ):
            return "Cancellation scope changed — review again", None

    live = dict(request)
    live["dry_run"] = False

    response = desk.execute(live)

    if (
        response.operation != "cancel_order_group"
        or response.exchange != request["exchange"]
        or response.account != request["account"]
    ):
        raise RuntimeError("Unexpected cancellation response")

    result = getattr(response, "cancel_group", None)

    if result is None:
        return "Cancellation not confirmed", None

    verified = (
        response.success
        and result.verified is True
        and result.remaining_target_count == 0
        and result.targeted_order_count > 0
        and result.cancelled_order_count > 0
        and str(result.status).lower() == "success"
    )

    return (
        "Cancellation verified" if verified
        else "Cancellation not fully confirmed",
        result,
    )


def cancellation_result_page(session, desk, request):
    try:
        heading, result = execute_group_cancellation(
            desk, request
        )
    except Exception:
        heading = "Cancellation outcome uncertain"
        result = None

    content = read_fields([
        ("Exchange", request["exchange"]),
        ("Account", request["account"]),
        ("Instrument", request["symbol"]),
        ("Side", request["side"].upper()),
    ])

    if result is not None:
        content += read_fields([
            ("Targeted", result.targeted_order_count),
            ("Cancelled", result.cancelled_order_count),
            ("Confirmed absent", result.confirmed_absent_count),
            ("Remaining", result.remaining_target_count),
            ("Backend status", result.status),
        ])

    selection = {
        "exchange": request["exchange"],
        "account": request["account"],
        "chain": request.get("chain", ""),
    }

    try:
        response = cancellation_state(desk, selection)
        refreshed = (
            '<h3>Current Open Orders</h3>'
            + futures_order_groups(response)
        )
    except Exception:
        refreshed = (
            '<p>Unable to refresh open orders. '
            'Check account state before trying again.</p>'
        )

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>' + esc(heading) + '</h2>'
        + content
        + refreshed
        + discovery_link(
            "/futures", "Return to Cancel Orders",
            **selection, operation="cancel_orders"
        )
        + '</section>'
    )



POSITION_ACTIONS = {
    "close_position": "Close Positions",
    "set_tp": "Set TP",
    "set_sl": "Set SL",
}


def mt5_position_state(desk, selection):
    exchange = selection["exchange"]
    account = selection["account"]

    if exchange.lower() != "mt5":
        raise ValueError("Unsupported position contract")

    if exchange not in desk.list_exchanges():
        raise ValueError("Exchange unavailable")

    if (account, selection.get("chain", "")) not in account_options(
        desk.list_accounts(exchange)
    ):
        raise ValueError("Account unavailable")

    request = {
        "operation": "positions_orders",
        "exchange": exchange,
        "account": account,
    }

    if selection.get("chain"):
        request["chain"] = selection["chain"]

    response = desk.execute(request)

    if (
        not response.success
        or response.operation != "positions_orders"
        or response.exchange != exchange
        or response.account != account
        or response.positions is None
    ):
        raise RuntimeError("Position state unavailable")

    return response


def mt5_position_groups(response):
    groups = {}
    seen = set()

    for row in response.positions:
        symbol = str(row.symbol or "").strip()
        side = cancel_side(row.side)
        tickets = getattr(row, "tickets", None)
        count = getattr(row, "count", None)

        if not symbol or side not in {"buy", "sell"}:
            raise ValueError("Invalid position group")

        if not isinstance(tickets, (list, tuple)) or not tickets:
            raise ValueError("Missing position tickets")

        if count is None or int(count) != len(tickets):
            raise ValueError("Incomplete position group")

        key = (symbol, side)
        group = groups.setdefault(key, [])

        for ticket in tickets:
            raw = str(ticket).strip()

            if not raw.isascii() or not raw.isdigit():
                raise ValueError("Invalid position ticket")

            value = int(raw)

            if value <= 0 or value in seen:
                raise ValueError("Invalid or duplicate ticket")

            seen.add(value)
            group.append(value)

    return groups


def mt5_position_controls(session, desk, selection):
    response = mt5_position_state(desk, selection)
    groups = mt5_position_groups(response)
    caps = set(desk.capabilities(selection["exchange"]))

    content = (
        '<h2>Manage Positions</h2>'
        + futures_positions(response.positions)
    )

    for (symbol, side), tickets in groups.items():
        content += (
            '<div class="tile"><strong>'
            + read_direction(side)
            + ' ' + esc(symbol)
            + ' — ' + str(len(tickets)) + ' positions'
            + '</strong>'
        )

        for operation, label in POSITION_ACTIONS.items():
            if operation not in caps:
                continue

            values = {
                **selection,
                "csrf": session.csrf,
                "symbol": symbol,
                "side": side,
                "action": operation,
            }

            content += (
                '<form method="post" '
                'action="/futures/position-preview">'
                + order_hidden_fields(values)
            )

            if operation == "close_position":
                content += order_hidden_fields({"price": ""})
            else:
                content += (
                    '<label>' + esc(label) + ' price'
                    '<input name="price" inputmode="decimal" '
                    'maxlength="37" required></label>'
                )

            content += (
                '<button type="submit">'
                + esc(label)
                + '</button></form>'
            )

        content += '</div>'

    return content


def prepare_mt5_position_action(desk, form):
    operation = form["action"]

    if operation not in POSITION_ACTIONS:
        raise ValueError("Unsupported action")

    selection = {
        key: form[key]
        for key in ("exchange", "account", "chain")
    }

    if selection["exchange"].lower() != "mt5":
        raise ValueError("Unsupported position contract")

    if operation not in desk.capabilities(selection["exchange"]):
        raise ValueError("Action unavailable")

    response = mt5_position_state(desk, selection)
    groups = mt5_position_groups(response)

    key = (form["symbol"], form["side"])
    tickets = groups.get(key)

    if not tickets:
        raise ValueError("Position group unavailable")

    request = {
        "operation": operation,
        "exchange": selection["exchange"],
        "account": selection["account"],
        "symbol": key[0],
        "side": key[1],
        "tickets": sorted(tickets),
    }

    if selection["chain"]:
        request["chain"] = selection["chain"]

    if operation == "close_position":
        if form["price"]:
            raise ValueError("Unexpected price")
    else:
        request["price"] = positive_order_decimal(form["price"])

    return request


def mt5_position_review(session, request, confirmation):
    label = POSITION_ACTIONS[request["operation"]]

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>Confirm ' + esc(label) + '</h2>'
        + read_fields([
            ("Exchange", request["exchange"]),
            ("Account", request["account"]),
            ("Instrument", request["symbol"]),
            ("Side", request["side"].upper()),
            ("Positions", len(request["tickets"])),
            ("Price", request.get("price")),
        ])
        + '<p class="notice">'
          'This action applies to every position in the selected '
          'instrument and side group. The opposite side and other '
          'instruments are not targeted.'
          '</p>'
        + '<form method="post" action="/futures/position-confirm">'
        + order_hidden_fields({
            "csrf": session.csrf,
            "confirmation": confirmation,
        })
        + '<button type="submit">Confirm Live '
        + esc(label)
        + '</button></form>'
        + discovery_link(
            "/futures", "Back to positions",
            exchange=request["exchange"],
            account=request["account"],
            chain=request.get("chain", ""),
            operation="manage_positions",
        )
        + '</section>'
    )


def execute_mt5_position_action(desk, request):
    operation = request.get("operation")

    if (
        operation not in POSITION_ACTIONS
        or request.get("exchange", "").lower() != "mt5"
    ):
        raise ValueError("Unsupported position action")

    if operation not in desk.capabilities(request["exchange"]):
        raise ValueError("Action unavailable")

    selection = {
        "exchange": request["exchange"],
        "account": request["account"],
        "chain": request.get("chain", ""),
    }

    # Re-read the complete group before any write.
    response = mt5_position_state(desk, selection)
    groups = mt5_position_groups(response)

    current = groups.get(
        (request["symbol"], request["side"]), []
    )

    if not current or sorted(current) != request["tickets"]:
        return "Position group changed — review again", None

    live = dict(request)
    live["dry_run"] = False

    response = desk.execute(live)

    if (
        response.operation != operation
        or response.exchange != request["exchange"]
        or response.account != request["account"]
    ):
        raise RuntimeError("Unexpected position response")

    action = getattr(response, "position_action", None)

    if (
        response.success
        and action is not None
        and action.operation == operation
        and action.symbol == request["symbol"]
        and action.verified is True
        and str(action.status).lower() == "success"
    ):
        return "Backend reports verified success", response

    return "Position action not fully confirmed", response


def mt5_position_result_page(session, desk, request):
    try:
        heading, response = execute_mt5_position_action(
            desk, request
        )
    except Exception:
        heading = "Position action outcome uncertain"
        response = None

    content = read_fields([
        ("Action", POSITION_ACTIONS[request["operation"]]),
        ("Exchange", request["exchange"]),
        ("Account", request["account"]),
        ("Instrument", request["symbol"]),
        ("Side", request["side"].upper()),
        ("Requested positions", len(request["tickets"])),
        ("Requested price", request.get("price")),
    ])

    if response is not None:
        data = getattr(response, "data", None) or {}

        if isinstance(data, dict):
            failed = data.get("failed")

            content += read_fields([
                ("Targeted", data.get("targeted")),
                ("Succeeded", data.get("succeeded")),
                ("Failed", len(failed) if isinstance(failed, list)
                 else None),
            ])

    selection = {
        "exchange": request["exchange"],
        "account": request["account"],
        "chain": request.get("chain", ""),
    }

    try:
        fresh = mt5_position_state(desk, selection)
        refreshed = futures_positions(fresh.positions)
    except Exception:
        refreshed = (
            '<p>Unable to refresh positions. '
            'Check account state before another action.</p>'
        )

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>' + esc(heading) + '</h2>'
        + content
        + refreshed
        + discovery_link(
            "/futures", "Return to Manage Positions",
            **selection, operation="manage_positions"
        )
        + '</section>'
    )



def non_mt5_position_state(desk, selection):
    exchange = selection["exchange"]
    account = selection["account"]

    if exchange.lower() == "mt5":
        raise ValueError("MT5 requires its group contract")

    if exchange not in desk.list_exchanges():
        raise ValueError("Exchange unavailable")

    if (account, selection.get("chain", "")) not in account_options(
        desk.list_accounts(exchange)
    ):
        raise ValueError("Account unavailable")

    if "positions_orders" not in desk.capabilities(exchange):
        raise ValueError("Position state unavailable")

    request = {
        "operation": "positions_orders",
        "exchange": exchange,
        "account": account,
    }

    if selection.get("chain"):
        request["chain"] = selection["chain"]

    response = desk.execute(request)

    if (
        response.success is not True
        or response.operation != "positions_orders"
        or response.exchange != exchange
        or response.account != account
        or response.positions is None
    ):
        raise RuntimeError("Position state unavailable")

    return response


def non_mt5_position_index(response):
    from decimal import Decimal, InvalidOperation

    positions = {}

    for row in response.positions:
        symbol = str(row.symbol or "").strip()
        side = cancel_side(row.side)

        if not symbol or side not in {"buy", "sell"}:
            raise ValueError("Invalid position identity")

        try:
            size = abs(Decimal(str(row.size)))
        except (InvalidOperation, ValueError, TypeError):
            raise ValueError("Invalid position size")

        if not size.is_finite():
            raise ValueError("Invalid position size")

        if size == 0:
            continue

        key = (symbol, side)
        positions.setdefault(key, []).append(row)

    return positions


def position_fingerprint(row):
    from decimal import Decimal

    return (
        format(abs(Decimal(str(row.size))).normalize(), "f"),
        str(getattr(row, "entry_price", None)),
        str(getattr(row, "position_id", None)),
        str(getattr(row, "ticket", None)),
        str(getattr(row, "tp", None)),
        str(getattr(row, "sl", None)),
    )


# Directional qualifications are operation-specific.
# Add entries only after adapter-level contract tests establish
# native scope isolation and protection preservation.
DIRECTIONAL_SCOPE_QUALIFICATIONS = frozenset()

DIRECTIONAL_SCOPE_OPERATIONS = frozenset({
    "close_position",
    "set_tp",
    "set_sl",
    "cancel_order_group",
})


def directional_scope_qualified(exchange, operation):
    """Return whether an exact adapter operation is qualified."""
    if not isinstance(exchange, str):
        return False

    if not isinstance(operation, str):
        return False

    if not exchange or exchange != exchange.strip():
        return False

    if operation not in DIRECTIONAL_SCOPE_OPERATIONS:
        return False

    # MT5 uses its separate exact-ticket management path.
    if exchange.lower() == "mt5":
        return False

    return (
        exchange,
        operation,
    ) in DIRECTIONAL_SCOPE_QUALIFICATIONS


def non_mt5_position_scope_safe(positions, symbol, side):
    """Reject ambiguous symbol-level management on hedged positions."""

    if not isinstance(symbol, str) or not symbol.strip():
        return False

    if side not in {"buy", "sell"}:
        return False

    def normalized(value):
        return value.strip().upper().replace("/", "")

    target = normalized(symbol)

    if not target:
        return False

    selected = positions.get((symbol, side), [])

    if len(selected) != 1:
        return False

    for (other_symbol, other_side), rows in positions.items():

        if not rows:
            continue

        if normalized(other_symbol) != target:
            continue

        if (other_symbol, other_side) != (symbol, side):
            return False

    return True


def non_mt5_position_controls(session, desk, selection):
    response = non_mt5_position_state(desk, selection)
    positions = non_mt5_position_index(response)
    caps = set(desk.capabilities(selection["exchange"]))

    content = (
        '<h2>Manage Positions</h2>'
        + futures_positions(response.positions)
    )

    for (symbol, side), rows in positions.items():
        content += (
            '<div class="tile"><strong>'
            + read_direction(side)
            + ' ' + esc(symbol)
            + '</strong>'
        )

        if not non_mt5_position_scope_safe(
            positions, symbol, side
        ):
            content += (
                '<p class="notice">'
                'Ambiguous or hedged position scope. '
                'Management is unavailable for this selection '
                'because opposite-side protection cannot be guaranteed.'
                '</p></div>'
            )
            continue

        for operation, label in POSITION_ACTIONS.items():
            if operation not in caps:
                continue

            if operation == "close_position":
                label = "Close Position"

            values = {
                **selection,
                "csrf": session.csrf,
                "symbol": symbol,
                "side": side,
                "action": operation,
            }

            content += (
                '<form method="post" '
                'action="/futures/position-preview">'
                + order_hidden_fields(values)
            )

            if operation == "close_position":
                content += order_hidden_fields({"price": ""})
            else:
                if selection["exchange"] == "mexc":
                    content += (
                        '<p>Enter 0 to remove this protection.</p>'
                    )
                content += (
                    '<label>' + esc(label) + ' price'
                    '<input name="price" inputmode="decimal" '
                    'maxlength="37" required></label>'
                )

            content += (
                '<button type="submit">'
                + esc(label)
                + '</button></form>'
            )

        content += '</div>'

    return content


def prepare_non_mt5_position_action(desk, form):
    operation = form["action"]

    if operation not in POSITION_ACTIONS:
        raise ValueError("Unsupported action")

    selection = {
        key: form[key]
        for key in ("exchange", "account", "chain")
    }

    exchange = selection["exchange"]

    if exchange.lower() == "mt5":
        raise ValueError("MT5 requires its group contract")

    if operation not in desk.capabilities(exchange):
        raise ValueError("Action unavailable")

    response = non_mt5_position_state(desk, selection)
    positions = non_mt5_position_index(response)

    key = (form["symbol"], form["side"])
    rows = positions.get(key, [])

    if not non_mt5_position_scope_safe(
        positions, key[0], key[1]
    ):
        raise ValueError(
            "Position unavailable, ambiguous or hedged"
        )

    row = rows[0]

    request = {
        "operation": operation,
        "exchange": exchange,
        "account": selection["account"],
        "symbol": key[0],
        "side": key[1],
        "_web_position_snapshot": position_fingerprint(row),
    }

    if selection["chain"]:
        request["chain"] = selection["chain"]

    ticket = getattr(row, "ticket", None)

    if ticket not in (None, ""):
        request["ticket"] = ticket

    if operation == "close_position":
        if form["price"]:
            raise ValueError("Unexpected price")
    else:
        raw_price = form["price"].strip()
        if (
            exchange == "mexc"
            and raw_price == "0"
        ):
            request["price"] = "0"
        else:
            request["price"] = positive_order_decimal(raw_price)

    return request


def non_mt5_position_review(session, request, confirmation):
    label = POSITION_ACTIONS[request["operation"]]

    if request["operation"] == "close_position":
        label = "Close Position"

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>Confirm ' + esc(label) + '</h2>'
        + read_fields([
            ("Exchange", request["exchange"]),
            ("Account", request["account"]),
            ("Instrument", request["symbol"]),
            ("Side", request["side"].upper()),
            ("Position size", request["_web_position_snapshot"][0]),
            ("Price", request.get("price")),
        ])
        + '<p class="notice">'
          'This is a live position management action. '
          'Closing a position requests a full close. '
          'Exchange-specific protection and execution rules apply.'
          '</p>'
        + '<form method="post" action="/futures/position-confirm">'
        + order_hidden_fields({
            "csrf": session.csrf,
            "confirmation": confirmation,
        })
        + '<button type="submit">Confirm Live '
        + esc(label)
        + '</button></form>'
        + discovery_link(
            "/futures", "Back to positions",
            exchange=request["exchange"],
            account=request["account"],
            chain=request.get("chain", ""),
            operation="manage_positions",
        )
        + '</section>'
    )


def execute_non_mt5_position_action(desk, request):
    operation = request.get("operation")

    if (
        operation not in POSITION_ACTIONS
        or request.get("exchange", "").lower() == "mt5"
        or "_web_position_snapshot" not in request
    ):
        raise ValueError("Unsupported position action")

    if operation not in desk.capabilities(request["exchange"]):
        raise ValueError("Action unavailable")

    selection = {
        "exchange": request["exchange"],
        "account": request["account"],
        "chain": request.get("chain", ""),
    }

    response = non_mt5_position_state(desk, selection)
    positions = non_mt5_position_index(response)

    rows = positions.get(
        (request["symbol"], request["side"]), []
    )

    if (
        not non_mt5_position_scope_safe(
            positions, request["symbol"], request["side"]
        )
        or position_fingerprint(rows[0])
            != request["_web_position_snapshot"]
    ):
        return "Position changed — review again", None

    live = dict(request)
    live.pop("_web_position_snapshot")
    live["dry_run"] = False

    # Exactly one write request. Never automatically resubmit.
    response = desk.execute(live)

    if (
        response.operation != operation
        or response.exchange != request["exchange"]
        or response.account != request["account"]
    ):
        raise RuntimeError("Unexpected position response")

    action = getattr(response, "position_action", None)

    if (
        response.success is True
        and action is not None
        and getattr(action, "operation", None) == operation
        and getattr(action, "symbol", None) == request["symbol"]
        and getattr(action, "verified", False) is True
        and str(getattr(action, "status", "")).lower() == "success"
    ):
        # CanonicalPositionActionResult does not require a side.
        # If a backend supplies one, reject contradictory identity.
        reported_side = getattr(action, "side", None)

        if reported_side not in (None, ""):
            if cancel_side(reported_side) != request["side"]:
                return "Position action not fully confirmed", response

        return "Backend reports verified success", response

    return "Position action not fully confirmed", response


def non_mt5_position_result_page(session, desk, request):
    try:
        heading, response = execute_non_mt5_position_action(
            desk, request
        )
    except Exception:
        heading = "Position action outcome uncertain"
        response = None

    label = POSITION_ACTIONS[request["operation"]]

    if request["operation"] == "close_position":
        label = "Close Position"

    content = read_fields([
        ("Action", label),
        ("Exchange", request["exchange"]),
        ("Account", request["account"]),
        ("Instrument", request["symbol"]),
        ("Side", request["side"].upper()),
        ("Requested price", request.get("price")),
    ])

    if response is not None:
        action = getattr(response, "position_action", None)

        if action is not None:
            content += read_fields([
                ("Backend status", getattr(action, "status", None)),
                ("Backend verified", getattr(action, "verified", None)),
            ])

    selection = {
        "exchange": request["exchange"],
        "account": request["account"],
        "chain": request.get("chain", ""),
    }

    try:
        fresh = non_mt5_position_state(desk, selection)
        refreshed = futures_positions(fresh.positions)
    except Exception:
        refreshed = (
            '<p>Unable to refresh positions. '
            'Check account state before another action.</p>'
        )

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>' + esc(heading) + '</h2>'
        + content
        + '<p>Check the current position state before '
          'submitting another action.</p>'
        + refreshed
        + discovery_link(
            "/futures", "Return to Manage Positions",
            **selection, operation="manage_positions"
        )
        + '</section>'
    )


def prepare_position_action(desk, form):
    if form["exchange"].lower() == "mt5":
        return prepare_mt5_position_action(desk, form)

    return prepare_non_mt5_position_action(desk, form)


def position_action_review(session, request, confirmation):
    if request["exchange"].lower() == "mt5":
        return mt5_position_review(
            session, request, confirmation
        )

    return non_mt5_position_review(
        session, request, confirmation
    )


def position_action_result_page(session, desk, request):
    if request["exchange"].lower() == "mt5":
        return mt5_position_result_page(
            session, desk, request
        )

    return non_mt5_position_result_page(
        session, desk, request
    )



def non_mt5_cancellation_snapshot(desk, selection, symbol, side):
    response = cancellation_state(desk, selection)

    groups = getattr(response, "order_groups", None)

    if groups is None:
        raise ValueError("Order groups unavailable")

    if not non_mt5_cancellation_scope_safe(
        groups, symbol, side
    ):
        raise ValueError(
            "Ambiguous or protected cancellation scope"
        )

    matching = [
        row for row in groups
        if str(row.symbol) == symbol
        and cancel_side(row.side) == side
    ]

    # Existing agents may ignore order_type.
    # Do not allow a narrower cancellation than their actual scope.
    if len(matching) != 1:
        raise ValueError("Missing or ambiguous cancellation scope")

    row = matching[0]

    order_type = str(
        getattr(row, "display_type", "") or ""
    ).upper()

    classification = str(
        getattr(row, "classification", "") or ""
    ).lower()

    if (
        order_type != "LIMIT"
        or classification not in ("", "entry_limit")
        or getattr(row, "reduce_only", False)
    ):
        raise ValueError("Protective or unsupported order group")

    count = int(row.order_count)

    if count <= 0:
        raise ValueError("Empty cancellation group")

    order_ids = getattr(row, "order_ids", None)

    if str(selection.get("exchange") or "").lower() == "ondoperps":
        if (
            not isinstance(order_ids, (list, tuple))
            or not order_ids
            or any(
                not isinstance(oid, str)
                or not oid.strip()
                or oid != oid.strip()
                for oid in order_ids
            )
            or not str(
                getattr(row, "exchange_instrument", "") or ""
            ).strip()
        ):
            raise ValueError("Incomplete OndoPerps order identities")

    if order_ids is not None:
        order_ids = tuple(sorted(str(x) for x in order_ids))

        if len(order_ids) != count or len(set(order_ids)) != count:
            raise ValueError("Incomplete order identities")

    return (
        order_type,
        count,
        order_ids,
        str(getattr(row, "total_size", None)),
        str(getattr(row, "vwap", None)),
        str(getattr(row, "min_price", None)),
        str(getattr(row, "max_price", None)),
        str(getattr(row, "exchange_instrument", None)),
    )


def prepare_group_cancellation(desk, form):
    request, count = _original_prepare_group_cancellation(
        desk, form
    )

    if request["exchange"].lower() == "mt5":
        return request, count

    selection = {
        "exchange": request["exchange"],
        "account": request["account"],
        "chain": request.get("chain", ""),
    }

    snapshot = non_mt5_cancellation_snapshot(
        desk, selection, request["symbol"], request["side"]
    )

    if (
        snapshot[0] != str(request.get("order_type", "")).upper()
        or snapshot[1] != count
    ):
        raise ValueError("Cancellation scope changed")

    request["_web_cancel_snapshot"] = snapshot

    return request, count


def execute_group_cancellation(desk, request):
    if request.get("operation") != "cancel_order_group":
        raise ValueError("Unsupported cancellation action")

    if request["exchange"].lower() == "mt5":
        return _original_execute_group_cancellation(
            desk, request
        )

    expected = request.get("_web_cancel_snapshot")

    if expected is None:
        raise ValueError("Missing cancellation snapshot")

    selection = {
        "exchange": request["exchange"],
        "account": request["account"],
        "chain": request.get("chain", ""),
    }

    try:
        current = non_mt5_cancellation_snapshot(
            desk, selection,
            request["symbol"], request["side"]
        )
    except ValueError:
        return "Cancellation scope changed — review again", None

    if current != expected:
        return "Cancellation scope changed — review again", None

    live = dict(request)
    live.pop("_web_cancel_snapshot")

    if str(live.get("exchange") or "").lower() == "ondoperps":
        live["order_ids"] = list(expected[2])
        live["symbol"] = expected[-1]

    return _original_execute_group_cancellation(
        desk, live
    )




WEB_LADDER_MAX_CHILDREN = 1000


def ladder_metadata_decimal(info, *keys, default="0"):
    from decimal import Decimal

    for key in keys:
        value = info.get(key)

        if value not in (None, ""):
            number = Decimal(str(value))

            if not number.is_finite() or number < 0:
                raise ValueError("Invalid instrument constraints.")

            return number

    return Decimal(default)



def uses_agent_ladder_planning(exchange):
    from plugins.trade.tradedesk import (
        uses_agent_ladder_planning as policy,
    )
    return policy(exchange)



def prepare_agent_futures_ladder(desk, request, info, maximum):
    """Adapt the authoritative agent plan to WebTrade's preview schema."""
    from decimal import Decimal

    response = desk.plan_ladder(request)

    if not getattr(response, "success", False):
        error = getattr(response, "error", None)
        raise ValueError(
            str(getattr(error, "message", "") or "Ladder planning failed.")
        )

    data = getattr(response, "data", None)
    plan = data.get("plan") if isinstance(data, dict) else None

    if not isinstance(plan, dict):
        raise ValueError("Invalid agent ladder plan.")

    count = int(request["order_count"])
    volume = Decimal(request["total_volume"])

    if (
        plan.get("symbol") != request["symbol"]
        or plan.get("side") != request["side"]
        or plan.get("distribution") != request["distribution"]
        or plan.get("order_count") != count
        or Decimal(plan["requested_volume"]) != volume
    ):
        raise ValueError("Agent ladder plan does not match request.")

    instrument = plan["instrument"]
    raw_children = plan["children"]

    is_mt5 = str(request["exchange"]).lower() == "mt5"

    contract = (
        Decimal(str(instrument["contract_size"]))
        if is_mt5 else Decimal("1")
    )

    if not contract.is_finite() or contract <= 0:
        raise ValueError("Invalid broker contract size.")

    def native_quantity(value):
        quantity = Decimal(str(value))
        native = quantity / contract

        if native * contract != quantity:
            raise ValueError(
                "Quantity cannot be represented in native lots."
            )

        return format(native, "f")

    if not isinstance(raw_children, list) or len(raw_children) != count:
        raise ValueError("Incomplete agent ladder plan.")

    children = []

    for child in raw_children:
        price = Decimal(child["price"])
        size = Decimal(child["size"])

        if (
            not price.is_finite()
            or not size.is_finite()
            or price <= 0
            or size <= 0
        ):
            raise ValueError("Invalid agent ladder child.")

        children.append({
            "price": format(price, "f"),
            "size": format(size, "f"),
            "native_size": native_quantity(size),
        })

    allocated = sum(
        (Decimal(child["size"]) for child in children),
        Decimal("0"),
    )

    if (
        allocated <= 0
        or allocated > volume
        or allocated != Decimal(plan["allocated_volume"])
    ):
        raise ValueError("Invalid agent allocated volume.")

    preview = {
        "children": children,
        "allocated_volume": plan["allocated_volume"],
        "unallocated_volume": plan["unallocated_volume"],
        "estimated_notional": plan["estimated_notional"],
        "vwap": format(Decimal(plan["vwap"]), ".8f"),
        "minimum_price": plan["minimum_price"],
        "maximum_price": plan["maximum_price"],
        "maximum_orders": (
            maximum
            if type(maximum) is int and maximum > 0
            else None
        ),
        "contract_size": format(contract, "f"),
        "native_volume": native_quantity(
            plan["allocated_volume"]
        ),
        "native_volume_step": native_quantity(
            instrument["size_increment"]
        ),
        "native_volume_min": native_quantity(
            instrument["minimum_size"]
        ),
        "native_volume_max": native_quantity(
            instrument.get("maximum_size") or "0"
        ),
        "price_increment": instrument["price_increment"],
        "minimum_notional": instrument["minimum_notional"],
        "volume_unit": str(
            info.get("base_asset")
            or info.get("base_currency")
            or info.get("base")
            or info.get("currency_base")
            or ""
        ),
        "is_mt5": is_mt5,
        "_agent_ladder_plan": plan,
    }

    from plugins.trade.ladder_presentation import ladder_presentation

    preview["ladder_presentation"] = ladder_presentation(
        plan,
        request,
        instrument_info=info,
    )

    return request, preview


def prepare_futures_ladder(desk, form):
    import re
    from decimal import Decimal
    from plugins.trade.ladder_math import (
        LADDER_DISTRIBUTION_IDS,
        build_ladder_prices,
        allocate_constrained_ladder_sizes,
        validate_ladder_child_math,
    )

    selection = {
        key: form[key]
        for key in ("exchange", "account", "chain")
    }

    side = form["side"]
    distribution = form["distribution"]

    if side not in {"buy", "sell"}:
        raise ValueError("Invalid direction.")

    if distribution not in LADDER_DISTRIBUTION_IDS:
        raise ValueError("Invalid distribution.")

    raw_count = str(form["order_count"])

    if not re.fullmatch(r"[0-9]{1,6}", raw_count):
        raise ValueError("Invalid order count.")

    count = int(raw_count)

    if not 1 <= count <= WEB_LADDER_MAX_CHILDREN:
        raise ValueError("Order count outside WebTrade limits.")

    start = Decimal(positive_order_decimal(form["start_price"]))
    end = Decimal(positive_order_decimal(form["end_price"]))
    volume = Decimal(positive_order_decimal(form["total_volume"]))

    status, response = resolve_futures_instrument(
        desk, selection, form["symbol"], flow="ladder"
    )

    if status != 200 or response is None:
        raise ValueError("Instrument unavailable.")

    info = instrument_info(response)

    if (
        not response.success
        or info.get("candidates")
        or str(info.get("symbol") or "") != form["symbol"]
    ):
        raise ValueError("Select an exact instrument.")

    maximum = desk.ladder_max_orders_per_instrument(
        selection["exchange"]
    )

    if uses_agent_ladder_planning(selection["exchange"]):
        request = {
            "operation": "ladder",
            "exchange": selection["exchange"],
            "account": selection["account"],
            "symbol": form["symbol"],
            "side": side,
            "distribution": distribution,
            "order_count": str(count),
            "total_volume": format(volume, "f"),
            "start_price": format(start, "f"),
            "end_price": format(end, "f"),
        }

        if selection["chain"]:
            request["chain"] = selection["chain"]

        return prepare_agent_futures_ladder(
            desk, request, info, maximum
        )

    is_mt5 = selection["exchange"].lower() == "mt5"

    tick = ladder_metadata_decimal(
        info, "price_increment", "price_tick", "tick_size"
    )

    contract = Decimal("1")

    if is_mt5:
        contract = ladder_metadata_decimal(
            info, "contract_size"
        )

        step = ladder_metadata_decimal(
            info, "volume_step"
        )

        minimum = ladder_metadata_decimal(
            info, "volume_min"
        )

        max_qty = ladder_metadata_decimal(
            info, "volume_max"
        )

        min_notional = Decimal("0")

        if contract <= 0:
            raise ValueError("MT5 contract size unavailable.")

    else:
        step = ladder_metadata_decimal(
            info, "size_increment", "size_step"
        )

        minimum = ladder_metadata_decimal(
            info, "minimum_size", "min_qty"
        )

        max_qty = ladder_metadata_decimal(
            info, "maximum_size", "max_qty"
        )

        min_notional = ladder_metadata_decimal(
            info, "minimum_notional", "min_notional"
        )

    if step <= 0:
        raise ValueError("Size increment unavailable.")

    if tick <= 0:
        raise ValueError("Price increment unavailable.")

    prices = build_ladder_prices(
        start,
        end,
        count,
        tick,
        allow_duplicate_prices=True,
    )

    allocation = allocate_constrained_ladder_sizes(
        prices,
        volume / contract,
        step,
        distribution,
        min_qty=minimum,
        max_qty=max_qty,
        min_notional=min_notional,
    )

    # Support the shared allocator's quantity-list contract.
    # Also accept a (quantities, allocated_total) result
    # if provided by a compatible engine revision.
    if (
        isinstance(allocation, tuple)
        and len(allocation) == 2
        and isinstance(allocation[0], (list, tuple))
    ):
        sizes, reported_total = allocation
    else:
        sizes = allocation
        reported_total = None

    if len(prices) != count or len(sizes) != count:
        raise ValueError("Incomplete ladder calculation.")

    children = []

    for price, size in zip(prices, sizes):
        price = Decimal(str(price))
        size = Decimal(str(size))

        if (
            not price.is_finite()
            or not size.is_finite()
            or price <= 0
            or size <= 0
            or not min(start, end) <= price <= max(start, end)
        ):
            raise ValueError("Invalid calculated child order.")

        error = validate_ladder_child_math(
            price,
            size,
            price_increment=tick,
            size_increment=step,
            min_qty=minimum,
            max_qty=max_qty,
            min_notional=min_notional,
        )

        if error:
            raise ValueError("Invalid child constraints.")

        underlying = size * contract

        children.append({
            "price": format(price, "f"),
            "size": format(underlying, "f"),
            "native_size": format(size, "f"),
        })

    allocated = sum(
        Decimal(c["size"]) for c in children
    )

    native_volume = sum(
        Decimal(c["native_size"]) for c in children
    )

    notional = sum(
        Decimal(c["price"]) * Decimal(c["size"])
        for c in children
    )

    if allocated <= 0 or allocated > volume:
        raise ValueError("Invalid allocated volume.")

    if (
        reported_total is not None
        and native_volume != Decimal(str(reported_total))
    ):
        raise ValueError("Inconsistent allocated volume.")

    request = {
        "operation": "ladder",
        "exchange": selection["exchange"],
        "account": selection["account"],
        "symbol": form["symbol"],
        "side": side,
        "distribution": distribution,
        "order_count": str(count),
        "total_volume": format(volume, "f"),
        "start_price": format(start, "f"),
        "end_price": format(end, "f"),
    }

    if selection["chain"]:
        request["chain"] = selection["chain"]

    preview = {
        "children": children,
        "allocated_volume": format(allocated, "f"),
        "unallocated_volume": format(volume - allocated, "f"),
        "estimated_notional": format(notional, "f"),
        "vwap": format(notional / allocated, ".8f"),
        "minimum_price": format(min(prices), "f"),
        "maximum_price": format(max(prices), "f"),
        "maximum_orders": (
            maximum
            if type(maximum) is int and maximum > 0
            else None
        ),
        "contract_size": format(contract, "f"),
        "native_volume": format(native_volume, "f"),
        "native_volume_step": format(step, "f"),
        "native_volume_min": format(minimum, "f"),
        "native_volume_max": format(max_qty, "f"),
        "price_increment": format(tick, "f"),
        "minimum_notional": format(min_notional, "f"),
        "volume_unit": str(
            info.get("base_asset")
            or info.get("base_currency")
            or info.get("currency_base")
            or ""
        ),
        "is_mt5": is_mt5,
    }

    return request, preview


def ladder_preview_chart(request, preview):
    from decimal import Decimal

    children = preview["children"]

    if not children:
        return ""

    quantities = [
        Decimal(c["size"]) for c in children
    ]

    maximum = max(quantities)

    if maximum <= 0:
        return ""

    width = 600
    height = 180
    baseline = 150
    plot_height = 125
    slot = 560 / len(children)

    color = (
        "#2563eb"
        if request["side"] == "buy"
        else "#dc2626"
    )

    bars = []

    for index, quantity in enumerate(quantities):
        bar_height = float(quantity / maximum) * plot_height
        x = 20 + index * slot
        y = baseline - bar_height
        bar_width = max(0.25, slot * 0.86)

        bars.append(
            f'<rect x="{x:.3f}" y="{y:.3f}" '
            f'width="{bar_width:.3f}" '
            f'height="{bar_height:.3f}" '
            f'fill="{color}"/>'
        )

    return (
        '<h3>Estimated quantity distribution</h3>'
        '<svg xmlns="http://www.w3.org/2000/svg" '
        f'viewBox="0 0 {width} {height}" '
        'width="100%" role="img" '
        'aria-label="Estimated ladder quantity distribution">'
        '<path d="M20 15 V150 H580" '
        'stroke="currentColor" fill="none"/>'
        + "".join(bars)
        + '<text x="20" y="170" font-size="11" '
        'fill="currentColor">'
        + esc(request["start_price"])
        + '</text>'
        '<text x="580" y="170" font-size="11" '
        'text-anchor="end" fill="currentColor">'
        + esc(request["end_price"])
        + '</text></svg>'
        '<p class="muted">Horizontal axis: child order sequence '
        'from Start to End. Vertical axis: estimated quantity.</p>'
    )



def ladder_confirmation_allowed(request, preview):
    if request.get("operation") != "ladder":
        return False

    if request.get("exchange", "").lower() == "mt5":
        from decimal import Decimal

        try:
            contract = Decimal(preview["contract_size"])
            native = Decimal(preview["native_volume"])
            step = Decimal(preview["native_volume_step"])
            requested = Decimal(request["total_volume"])

            allocated = Decimal(
                preview["allocated_volume"]
                if uses_agent_ladder_planning(
                    request.get("exchange")
                )
                else request["total_volume"]
            )

            if (
                not preview.get("is_mt5")
                or not all(
                    n.is_finite()
                    for n in (
                        contract, native, step,
                        requested, allocated,
                    )
                )
                or min(
                    contract, native, step,
                    requested, allocated,
                ) <= 0
                or allocated > requested
                or native * contract != allocated
                or native % step != 0
            ):
                return False

        except (KeyError, ValueError, ArithmeticError):
            return False

    if uses_agent_ladder_planning(request.get("exchange")):
        if not isinstance(preview.get("_agent_ladder_plan"), dict):
            return False

    maximum = preview.get("maximum_orders")

    if maximum and int(request["order_count"]) > maximum:
        return False

    return True


def ladder_confirmation_form(session, request, preview, confirmation):
    if not ladder_confirmation_allowed(request, preview):
        return (
            '<p class="notice">Live confirmation is unavailable '
            'for this ladder. Check instrument compatibility '
            'and order limits.</p>'
            '<button disabled>Confirm Live Ladder</button>'
        )

    if not confirmation:
        return '<button disabled>Confirm Live Ladder</button>'

    if uses_agent_ladder_planning(request.get("exchange")):
        notice = (
            '<p class="notice">Confirmation submits the exact '
            'prepared limit orders if instrument constraints '
            'remain unchanged. Orders may fill immediately.</p>'
        )
    else:
        notice = (
            '<p class="notice">Confirmation submits real limit orders. '
            'The displayed child allocation is estimated; '
            'the exchange agent determines final executable quantities '
            'and prices. Orders may fill immediately.</p>'
        )

    return (
        notice
        + '<form method="post" action="/futures/ladder-confirm">'
        + order_hidden_fields({
            "csrf": session.csrf,
            "confirmation": confirmation,
        })
        + '<button type="submit">Confirm Live Ladder</button>'
        '</form>'
    )


def ladder_request_form(request):
    return {
        "exchange": request["exchange"],
        "account": request["account"],
        "chain": request.get("chain", ""),
        "symbol": request["symbol"],
        "side": request["side"],
        "distribution": request["distribution"],
        "order_count": request["order_count"],
        "total_volume": request["total_volume"],
        "start_price": request["start_price"],
        "end_price": request["end_price"],
    }


def execute_confirmed_futures_ladder(desk, stored, on_progress=None):
    import uuid

    if stored.get("operation") != "ladder":
        return "wrong_type", None

    previous_preview = stored.get("_web_ladder_preview")

    if not isinstance(previous_preview, dict):
        return "unavailable", None

    if not ladder_confirmation_allowed(stored, previous_preview):
        return "unavailable", None

    if uses_agent_ladder_planning(stored.get("exchange")):
        # The exchange agent checks the current instrument snapshot.
        # Do not recalculate an already confirmed authoritative plan.
        request = {
            k: v for k, v in stored.items()
            if k != "_web_ladder_preview"
        }
        current_preview = previous_preview

        confirmed = previous_preview.get("_agent_ladder_plan")

        if not isinstance(confirmed, dict):
            return "unavailable", None

        from plugins.trade.ladder_math import confirmed_futures_children

        try:
            prices, sizes = confirmed_futures_children(
                confirmed, request, confirmed["instrument"]
            )

            # Ensure the displayed children are the confirmed children.
            from decimal import Decimal

            displayed = previous_preview["children"]

            if len(displayed) != len(prices):
                return "changed", None

            is_mt5 = (
                str(request["exchange"]).lower() == "mt5"
            )

            contract = (
                Decimal(confirmed["instrument"]["contract_size"])
                if is_mt5 else Decimal("1")
            )

            if not contract.is_finite() or contract <= 0:
                return "changed", None

            if is_mt5:
                instrument = confirmed["instrument"]

                if (
                    Decimal(previous_preview["contract_size"])
                    != contract
                    or Decimal(previous_preview["native_volume"])
                    * contract
                    != Decimal(confirmed["allocated_volume"])
                    or Decimal(previous_preview["native_volume_step"])
                    * contract
                    != Decimal(instrument["size_increment"])
                ):
                    return "changed", None

            for child, price, size in zip(displayed, prices, sizes):
                if (
                    Decimal(child["price"]) != price
                    or Decimal(child["size"]) != size
                    or Decimal(child["native_size"]) * contract != size
                ):
                    return "changed", None

        except Exception:
            return "changed", None

    else:
        # Preserve existing behavior for unmigrated exchanges.
        try:
            request, current_preview = prepare_futures_ladder(
                desk, ladder_request_form(stored)
            )

            if request != {
                k: v for k, v in stored.items()
                if k != "_web_ladder_preview"
            }:
                return "changed", None

            if current_preview != previous_preview:
                return "changed", None

            if not ladder_confirmation_allowed(
                request, current_preview
            ):
                return "unavailable", None

        except Exception:
            return "unavailable", None

    # Use exactly the existing Telegram ladder request contract.
    # Only the authoritative confirmed plan reaches migrated agents.

    live = dict(request)

    if uses_agent_ladder_planning(live["exchange"]):
        confirmed = previous_preview.get("_agent_ladder_plan")

        if not isinstance(confirmed, dict):
            return "unavailable", None

        live["confirmed_plan"] = confirmed

    if (
        live["exchange"].lower() == "mt5"
        and not uses_agent_ladder_planning(live["exchange"])
    ):
        live["total_volume_underlying"] = request["total_volume"]
        live["total_volume"] = current_preview["native_volume"]
        live["size_increment"] = current_preview["native_volume_step"]
        live["contract_size"] = current_preview["contract_size"]
        live["volume_unit"] = current_preview["volume_unit"]

    live["execution_id"] = uuid.uuid4().hex
    live["dry_run"] = False

    try:
        if callable(on_progress):
            live["on_progress"] = on_progress
        response = desk.execute(live)

    except Exception:
        return "uncertain", None

    if (
        getattr(response, "operation", None) != "ladder"
        or getattr(response, "exchange", None) != live["exchange"]
        or getattr(response, "account", None) != live["account"]
    ):
        return "uncertain", None

    result = getattr(response, "ladder", None)

    if result is None:
        error = getattr(response, "error", None)

        if (
            uses_agent_ladder_planning(live["exchange"])
            and getattr(response, "success", None) is False
            and str(getattr(error, "message", "")).startswith(
                "CONFIRMED_LADDER_PLAN_CHANGED:"
            )
        ):
            return "changed", response

        return "uncertain", response

    status = str(getattr(result, "status", "")).lower()

    if status in {"dry_run", "preview", "built", "simulated"}:
        return "unconfirmed", response

    def count(field):
        value = getattr(result, field, None)

        if type(value) is int and value >= 0:
            return value

        return None

    requested = int(live["order_count"])

    if (
        getattr(response, "success", False) is True
        and getattr(result, "verified", False) is True
        and status in {"success", "submitted", "verified", "complete", "completed"}
        and count("requested_order_count") == requested
        and count("submitted_order_count") == requested
        and count("uncertain_child_count") in (None, 0)
        and count("rejected_child_count") in (None, 0)
        and count("not_attempted_child_count") in (None, 0)
        and not getattr(result, "partial", False)
    ):
        return "verified", response

    if count("uncertain_child_count"):
        return "uncertain", response

    if (
        getattr(result, "partial", False)
        or (
            count("submitted_order_count") is not None
            and 0 < count("submitted_order_count") < requested
        )
    ):
        return "partial", response

    return "unconfirmed", response


def futures_ladder_result_page(session, request, outcome, response):
    headings = {
        "verified": "Backend reports verified ladder submission",
        "partial": "Ladder partially submitted",
        "unconfirmed": "Ladder submission not fully confirmed",
        "uncertain": "Ladder submission outcome uncertain",
        "changed": "Ladder preview changed — review again",
        "unavailable": "Ladder execution unavailable",
        "wrong_type": "Wrong confirmation type",
    }

    fields = [
        ("Exchange", request.get("exchange")),
        ("Account", request.get("account")),
        ("Instrument", request.get("symbol")),
        ("Direction", str(request.get("side", "")).upper()),
        ("Requested orders", request.get("order_count")),
        ("Requested volume", request.get("total_volume")),
        ("Start price", request.get("start_price")),
        ("End price", request.get("end_price")),
    ]

    result = getattr(response, "ladder", None)

    if result is not None:
        for label, attribute in (
            ("Backend status", "status"),
            ("Submitted orders", "submitted_order_count"),
            ("Acknowledged orders", "accepted_child_count"),
            ("Rejected orders", "rejected_child_count"),
            ("Uncertain orders", "uncertain_child_count"),
            ("Not attempted", "not_attempted_child_count"),
            (
                "Submitted volume (underlying units)"
                if request.get("exchange", "").lower() == "mt5"
                else "Submitted volume",
                "submitted_volume",
            ),
            ("Backend verified", "verified"),
            ("Backend batch count", "batch_count"),
            ("Exchange rejection reason", "exchange_reason"),
            ("Rate limited", "rate_limited"),
        ):
            fields.append((
                label,
                getattr(result, attribute, None),
            ))

    batch_details = ""
    batches = getattr(result, "batches", None)

    if isinstance(batches, (list, tuple)):
        for index, batch in enumerate(batches, 1):
            if not isinstance(batch, dict):
                continue

            batch_fields = []

            for label, key in (
                ("Submitted", "submitted"),
                ("Acknowledged", "accepted"),
                ("Rejected", "rejected"),
                ("Uncertain", "uncertain"),
                ("Exchange response count", "response_count"),
                ("Acknowledged volume", "accepted_volume"),
                ("Complete acknowledgement", "ok"),
            ):
                value = batch.get(key)
                if isinstance(value, (str, int, float, bool)):
                    batch_fields.append((label, value))

            if batch_fields:
                batch_details += (
                    "<h3>Batch " + str(index) + "</h3>"
                    + read_fields(batch_fields)
                )

    if batch_details:
        batch_details = (
            "<h2>Backend batch details</h2>"
            + batch_details
        )

    if outcome in {"changed", "unavailable", "wrong_type"}:
        notice = "No ladder was submitted by this confirmation."

    elif outcome == "verified":
        notice = (
            "The existing exchange agent reports verification. "
            "Check Open Positions & Orders and exchange history "
            "for current orders and fills."
        )

    else:
        notice = (
            "Some or all orders may already exist or have filled. "
            "Do not resubmit the entire ladder. "
            "Check exchange orders and fills first."
        )

    selection = {
        "exchange": request.get("exchange", ""),
        "account": request.get("account", ""),
        "chain": request.get("chain", ""),
    }

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>' + esc(headings.get(outcome, "Outcome uncertain"))
        + '</h2>'
        + read_fields(fields)
        + batch_details
        + '<p class="notice">' + esc(notice) + '</p>'
        + discovery_link(
            "/futures", "Open Positions & Orders",
            **selection, operation="positions_orders"
        )
        + discovery_link(
            "/futures", "Back to operations", **selection
        )
        + '</section>'
    )


def futures_ladder_review(session, request, preview, confirmation=None):
    from plugins.trade.ladder_math import (
        ladder_distribution_label,
    )

    selection = {
        "exchange": request["exchange"],
        "account": request["account"],
        "chain": request.get("chain", ""),
    }

    summary = preview.get("ladder_presentation")

    if (
        uses_agent_ladder_planning(request.get("exchange"))
        and isinstance(summary, dict)
    ):
        rows = []

        for row in summary["rows"]:
            if row.get("gap"):
                rows.append(
                    '<tr><td colspan="3">…</td></tr>'
                )
            else:
                rows.append(
                    '<tr><td>' + esc(str(row["order"])) + '</td>'
                    '<td>' + esc(row["price"]) + '</td>'
                    '<td>' + esc(row["size"]) + '</td></tr>'
                )

        fields = [
            (
                "Exchange/Account",
                summary["exchange"] + " / " + summary["account"],
            ),
            ("Price range", summary["price_range"]),
        ]

        fields.extend(summary["fields"])

        if preview.get("is_mt5"):
            fields.extend([
                ("Contract size", preview["contract_size"]),
                ("Allocated lots", preview["native_volume"]),
                ("Broker lot increment", preview["native_volume_step"]),
                ("Minimum lots per order", preview["native_volume_min"]),
                ("Maximum lots per order", preview["native_volume_max"]),
            ])

        warning = ""
        maximum = preview.get("maximum_orders")

        if maximum and int(request["order_count"]) > maximum:
            warning = (
                '<p class="error">Requested order count exceeds '
                'the advertised per-instrument order cap.</p>'
            )

        return page(
            '<section class="panel">'
            + header(session)
            + '<h2>Confirm Ladder</h2>'
            + '<h3>'
            + esc(
                summary["direction"] + " "
                + summary["symbol"] + " "
                + summary["distribution"]
            )
            + '</h3>'
            + read_fields(fields)
            + warning
            + ladder_preview_chart(request, preview)
            + '<h3>Order preview</h3>'
            + '<table><thead><tr><th>Order</th>'
            '<th>Price</th><th>Size</th>'
            '</tr></thead><tbody>'
            + "".join(rows)
            + '</tbody></table>'
            + '<p class="notice">'
            '✓ Centralized ladder validated. '
            'The exact confirmed orders will be submitted '
            'if instrument constraints remain unchanged. '
            'No orders have been submitted.</p>'
            + ladder_confirmation_form(
                session, request, preview, confirmation
            )
            + discovery_link(
                "/futures", "Edit ladder",
                **selection, operation="ladder"
            )
            + '</section>'
        )

    fields = [
        ("Exchange", request["exchange"]),
        ("Account", request["account"]),
        ("Instrument", request["symbol"]),
        ("Direction", request["side"].upper()),
        ("Order type", "LIMIT"),
        ("Distribution", ladder_distribution_label(
            request["distribution"]
        )),
        ("Orders", request["order_count"]),
        ("Requested volume", request["total_volume"]),
        ("Estimated allocated volume",
            preview["allocated_volume"]),
        ("Unallocated volume",
            preview["unallocated_volume"]),
        ("Start price", request["start_price"]),
        ("End price", request["end_price"]),
        ("Estimated minimum price",
            preview["minimum_price"]),
        ("Estimated maximum price",
            preview["maximum_price"]),
        ("Estimated VWAP", preview["vwap"]),
        ("Estimated notional",
            preview["estimated_notional"]),
        ("Maximum orders per instrument",
            preview["maximum_orders"] or "Unknown"),
    ]

    if preview["is_mt5"]:
        fields.extend([
            ("Contract size", preview["contract_size"]),
            ("Estimated total lots", preview["native_volume"]),
            ("Broker lot increment", preview["native_volume_step"]),
            ("Minimum lots per order", preview["native_volume_min"]),
            ("Maximum lots per order", preview["native_volume_max"]),
        ])

    rows = []

    for index, child in enumerate(preview["children"], 1):
        rows.append(
            '<tr><td>' + str(index) + '</td>'
            '<td>' + esc(child["price"]) + '</td>'
            '<td>' + esc(child["size"]) + '</td>'
            + (
                '<td>' + esc(child["native_size"]) + '</td>'
                if preview["is_mt5"] else ""
            )
            + '</tr>'
        )

    warning = ""

    maximum = preview["maximum_orders"]

    if maximum and int(request["order_count"]) > maximum:
        warning = (
            '<p class="error">Requested order count exceeds '
            'the advertised per-instrument order cap.</p>'
        )

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>Review Ladder</h2>'
        + read_fields(fields)
        + warning
        + '<p class="notice">Estimated preview only. '
        'The exchange agent remains responsible for final '
        'rounding, constraints, capacity and execution. '
        'No orders have been submitted.</p>'
        + ladder_preview_chart(request, preview)
        + '<details><summary>Estimated child orders</summary>'
        '<table><thead><tr><th>#</th><th>Price</th>'
        '<th>Quantity</th>'
        + ('<th>Lots</th>' if preview["is_mt5"] else "")
        + '</tr></thead><tbody>'
        + "".join(rows)
        + '</tbody></table></details>'
        + ladder_confirmation_form(
            session, request, preview, confirmation
        )
        + discovery_link(
            "/futures", "Edit ladder",
            **selection, operation="ladder"
        )
        + '</section>'
    )


def ladder_entry_form(session, desk, selection, info):
    from plugins.trade.ladder_math import LADDER_DISTRIBUTIONS

    native = str(info.get("symbol") or "")

    if not native:
        return '<p class="error">Instrument unavailable.</p>'

    hidden = order_hidden_fields({
        **selection,
        "csrf": session.csrf,
        "symbol": native,
    })

    maximum = desk.ladder_max_orders_per_instrument(
        selection["exchange"]
    )

    maximum_label = (
        str(maximum)
        if type(maximum) is int and maximum > 0
        else "Unknown"
    )

    options = "".join(
        '<option value="' + esc(identifier) + '">'
        + esc(label) + '</option>'
        for identifier, label in LADDER_DISTRIBUTIONS
    )

    volume_note = (
        "Enter underlying asset quantity, not lots."
        if selection["exchange"].lower() == "mt5"
        else "Use the same volume units as Telegram."
    )

    return (
        '<h3>Ladder details</h3>'
        + read_fields([
            ("Order type", "LIMIT"),
            ("Maximum orders per instrument", maximum_label),
        ])
        + '<form method="post" action="/futures/ladder-preview">'
        + hidden
        + '<label>Direction</label>'
        '<div class="order-directions">'
        '<label class="order-buy">'
        '<input type="radio" name="side" '
        'value="buy" required> BUY / LONG</label>'
        '<label class="order-sell">'
        '<input type="radio" name="side" '
        'value="sell" required> SELL / SHORT</label>'
        '</div>'
        '<label for="start_price">Start price</label>'
        '<input id="start_price" name="start_price" '
        'inputmode="decimal" maxlength="37" required>'
        '<label for="end_price">End price</label>'
        '<input id="end_price" name="end_price" '
        'inputmode="decimal" maxlength="37" required>'
        '<label for="total_volume">Total volume</label>'
        '<input id="total_volume" name="total_volume" '
        'inputmode="decimal" maxlength="37" required>'
        '<p class="muted">' + esc(volume_note) + '</p>'
        '<label for="order_count">Number of orders</label>'
        '<input id="order_count" name="order_count" '
        'inputmode="numeric" maxlength="6" required>'
        '<label for="distribution">Distribution</label>'
        '<select id="distribution" name="distribution">'
        + options
        + '</select>'
        '<p class="muted">Gaussian sigma is fixed at 1.</p>'
        '<p class="notice">Review is read-only. '
        'No orders will be submitted.</p>'
        '<button type="submit">Review Ladder</button>'
        '</form>'
    )



SPOT_READ_OPERATIONS = {
    "Balance": "balance",
    "Holdings & Open Orders": "holdings_orders",
}



def spot_read_response(
    desk, exchange, account, chain, operation
):
    if operation not in {"balance", "orders", "open_orders"}:
        raise ValueError("Unsupported spot read operation")

    request = {
        "operation": operation,
        "exchange": exchange,
        "account": account,
    }

    if chain:
        request["chain"] = chain

    response = desk.execute(request)

    if (
        getattr(response, "success", False) is not True
        or getattr(response, "operation", None) != operation
        or getattr(response, "exchange", None) != exchange
        or getattr(response, "account", None) != account
    ):
        raise ValueError("Invalid spot response")

    return response


def spot_quantity(value):
    from decimal import Decimal

    if value is None or isinstance(value, bool):
        raise ValueError("Missing spot quantity")

    number = Decimal(str(value))

    if not number.is_finite() or number < 0:
        raise ValueError("Invalid spot quantity")

    if abs(number.adjusted()) > 100:
        raise ValueError("Spot quantity outside display bounds")

    return format(number, ",f")


def spot_table(headers, rows):
    return (
        '<div style="overflow-x:auto">'
        '<table><thead><tr>'
        + "".join(
            "<th>" + esc(str(value)) + "</th>"
            for value in headers
        )
        + '</tr></thead><tbody>'
        + "".join(
            "<tr>"
            + "".join(
                "<td>" + esc(str(value)) + "</td>"
                for value in row
            )
            + "</tr>"
            for row in rows
        )
        + "</tbody></table></div>"
    )


def spot_holdings_table(response):
    data = getattr(response, "data", None)

    if not isinstance(data, dict):
        raise ValueError("Missing spot holdings")

    assets = data.get("assets")

    if not isinstance(assets, list):
        raise ValueError("Missing spot assets")

    rows = []
    seen = set()

    for item in assets:
        if not isinstance(item, dict):
            raise ValueError("Invalid spot asset")

        asset = str(item.get("asset") or "").strip()

        if not asset or asset in seen:
            raise ValueError("Invalid spot asset identity")

        seen.add(asset)

        display = str(
            item.get("display_asset") or asset
        ).strip()

        label = (
            display + " (" + asset + ")"
            if display != asset
            else asset
        )

        rows.append((
            label,
            spot_quantity(item.get("free")),
            spot_quantity(item.get("locked")),
            spot_quantity(item.get("total")),
        ))

    count = data.get("nonzero_asset_count")

    if count is not None:
        if (
            isinstance(count, bool)
            or not isinstance(count, int)
            or count < len(rows)
        ):
            raise ValueError("Invalid spot asset count")

    content = '<h3>Asset Holdings</h3>'

    if not rows:
        content += '<p>No nonzero assets reported.</p>'
    else:
        content += spot_table(
            ("Asset", "Available", "Locked", "Total"),
            rows,
        )

    if count is not None and count > len(rows):
        content += (
            '<p class="notice">Showing '
            + str(len(rows))
            + " of "
            + str(count)
            + " reported assets.</p>"
        )

    return content


def spot_open_orders_table(response):
    groups = getattr(response, "order_groups", None)
    count = getattr(response, "open_order_count", None)
    data = getattr(response, "data", None)

    raw = (
        data.get("orders")
        if isinstance(data, dict)
        else None
    )

    if count is not None and (
        isinstance(count, bool)
        or not isinstance(count, int)
        or count < 0
    ):
        raise ValueError("Invalid open-order count")

    if groups is not None and not isinstance(groups, list):
        raise ValueError("Invalid spot order groups")

    if groups is None and not isinstance(raw, list):
        raise ValueError("Missing spot open orders")

    units = {}

    for item in raw or []:
        if not isinstance(item, dict):
            raise ValueError("Invalid spot order")

        symbol = str(
            item.get("display_symbol")
            or item.get("symbol")
            or item.get("pair")
            or ""
        ).upper().replace("/", "")

        if symbol:
            pair = (
                str(
                    item.get("base_asset")
                    or item.get("quantity_unit")
                    or ""
                ),
                str(
                    item.get("quote_asset")
                    or item.get("price_unit")
                    or ""
                ),
            )

            if symbol in units and units[symbol] != pair:
                raise ValueError("Inconsistent spot order units")

            units[symbol] = pair

    rows = []
    grouped_count = 0

    for group in groups or []:
        symbol = str(
            getattr(group, "symbol", "") or ""
        ).strip()

        side = str(
            getattr(group, "side", "") or ""
        ).upper()

        n = getattr(group, "order_count", None)

        if (
            not symbol
            or side not in {"BUY", "SELL"}
            or isinstance(n, bool)
            or not isinstance(n, int)
            or n <= 0
        ):
            raise ValueError("Invalid spot order group")

        grouped_count += n

        base, quote = units.get(
            symbol.upper().replace("/", ""),
            ("", ""),
        )

        volume = spot_quantity(group.total_size)
        vwap = spot_quantity(group.vwap)
        low = spot_quantity(group.min_price)
        high = spot_quantity(group.max_price)

        direction = (
            "🔵 BUY" if side == "BUY" else "🔴 SELL"
        )

        rows.append((
            symbol,
            direction,
            str(getattr(group, "display_type", "") or "—"),
            str(n),
            (volume + " " + base).strip(),
            (vwap + " " + quote).strip(),
            (low + " – " + high + " " + quote).strip(),
        ))

    if count is None and groups is not None:
        count = grouped_count

    if count is not None and grouped_count > count:
        raise ValueError("Inconsistent spot order count")

    content = '<h3>Open Orders</h3>'

    content += (
        '<p>Open orders: '
        + (str(count) if count is not None else "Unknown")
        + '</p>'
    )

    if rows:
        content += spot_table(
            (
                "Instrument", "Side", "Type", "Orders",
                "Total quantity", "VWAP", "Price range",
            ),
            rows,
        )

        if count is not None and grouped_count < count:
            content += (
                '<p class="notice">'
                'Some reported orders are not included in groups.'
                '</p>'
            )

    elif raw:
        raw_rows = []

        for item in raw:
            symbol = (
                item.get("display_symbol")
                or item.get("symbol")
                or item.get("pair")
                or "—"
            )

            side = str(item.get("side") or "").upper()

            direction = {
                "BUY": "🔵 BUY",
                "SELL": "🔴 SELL",
            }.get(side, "Unknown")

            quantity = item.get("origQty")

            if quantity is None:
                quantity = item.get("quantity")

            price = item.get("price")

            raw_rows.append((
                symbol,
                direction,
                spot_quantity(quantity)
                if quantity is not None else "—",
                spot_quantity(price)
                if price is not None else "—",
                item.get("status") or "—",
            ))

        content += spot_table(
            (
                "Instrument", "Side",
                "Reported quantity", "Price", "Status",
            ),
            raw_rows,
        )

    elif count == 0:
        content += '<p>No open orders reported.</p>'

    else:
        content += (
            '<p class="notice">'
            'Individual open-order details unavailable.'
            '</p>'
        )

    return content


def spot_holdings_orders_page(
    desk, exchange, account, chain
):
    try:
        if exchange not in desk.list_exchanges():
            return 404, '<p>Exchange unavailable.</p>'

        if (account, chain) not in account_options(
            desk.list_accounts(exchange)
        ):
            return 404, '<p>Account unavailable.</p>'

        caps = set(desk.capabilities(exchange))

    except Exception:
        return 502, '<p>Spot account unavailable.</p>'

    content = ""
    successful = 0
    failed = 0

    if "balance" in caps:
        try:
            response = spot_read_response(
                desk, exchange, account, chain, "balance"
            )

            content += spot_holdings_table(response)
            successful += 1

        except Exception:
            content += (
                '<h3>Asset Holdings</h3>'
                '<p class="error">Holdings unavailable.</p>'
            )
            failed += 1

    else:
        content += '<p>Holdings not supported.</p>'

    order_operation = next(
        (
            operation
            for operation in ("orders", "open_orders")
            if operation in caps
        ),
        None,
    )

    if order_operation:
        try:
            response = spot_read_response(
                desk, exchange, account, chain,
                order_operation,
            )

            content += spot_open_orders_table(response)
            successful += 1

        except Exception:
            content += (
                '<h3>Open Orders</h3>'
                '<p class="error">Open orders unavailable.</p>'
            )
            failed += 1

    else:
        content += (
            '<h3>Open Orders</h3>'
            '<p>Open-order retrieval is not supported '
            'by this exchange agent.</p>'
        )

    if successful:
        return 200, content

    return (502 if failed else 404), content


def spot_read_page(
    desk, exchange, account, chain, operation
):
    if operation == "holdings_orders":
        return spot_holdings_orders_page(
            desk, exchange, account, chain
        )

    if operation != "balance":
        return 404, '<p>Operation unavailable.</p>'

    try:
        if exchange not in desk.list_exchanges():
            return 404, '<p>Exchange unavailable.</p>'

        if (account, chain) not in account_options(
            desk.list_accounts(exchange)
        ):
            return 404, '<p>Account unavailable.</p>'

        if "balance" not in desk.capabilities(exchange):
            return 404, '<p>Operation unavailable.</p>'

        request = {
            "operation": "balance",
            "exchange": exchange,
            "account": account,
        }

        if chain:
            request["chain"] = chain

        response = desk.execute(request)

        if (
            getattr(response, "success", False) is not True
            or getattr(response, "operation", None) != operation
            or getattr(response, "exchange", None) != exchange
            or getattr(response, "account", None) != account
        ):
            return 502, '<p>Unable to retrieve spot balance.</p>'

        balance = getattr(response, "balance", None)

        if balance is None:
            return 502, '<p>Spot balance is unavailable.</p>'

        from decimal import Decimal

        value = Decimal(str(balance.value))
        unit = str(balance.unit).strip()

        if not value.is_finite() or not unit:
            return 502, '<p>Invalid spot balance response.</p>'

        holdings = ""

        data = getattr(response, "data", None)

        if isinstance(data, dict) and "assets" in data:
            try:
                holdings = spot_holdings_table(response)
            except Exception:
                holdings = (
                    '<p class="notice">'
                    'Asset details unavailable.</p>'
                )

        return 200, (
            '<h3>Spot Balance</h3>'
            '<div class="tile">'
            '<span class="muted">Reported balance</span>'
            '<strong>'
            + esc(format(value, ",f"))
            + " "
            + esc(unit)
            + '</strong></div>'
            '<p class="muted">'
            'Agent-reported summary; not necessarily total portfolio value.'
            '</p>'
            + holdings
        )

    except Exception:
        return 502, '<p>Unable to retrieve spot balance.</p>'



def spot_order_supported(desk, exchange):
    caps = set(desk.capabilities(exchange) or [])
    return {
        "new_order", "resolve_instrument", "balance"
    }.issubset(caps)


def spot_instrument_selection(session, selection):
    return instrument_selection(
        session, selection
    ).replace(
        'action="/futures/resolve"',
        'action="/spot/resolve"'
    ).replace(
        'Select instrument',
        'Select spot asset or trading pair'
    ).replace(
        'placeholder="e.g. ZEC"',
        'placeholder="e.g. BTC/USDT"'
    )


def spot_checked_read(desk, request):
    response = desk.execute(dict(request))

    if (
        getattr(response, "success", False) is not True
        or getattr(response, "operation", None)
            != request["operation"]
        or getattr(response, "exchange", None)
            != request["exchange"]
        or getattr(response, "account", None)
            != request["account"]
    ):
        raise ValueError("Spot operation unavailable")

    return response


def resolve_spot_instrument(desk, selection, symbol):
    exchange = selection["exchange"]
    account = selection["account"]
    chain = selection.get("chain", "")

    if exchange not in desk.list_exchanges():
        raise ValueError("Exchange unavailable")

    if (account, chain) not in account_options(
        desk.list_accounts(exchange)
    ):
        raise ValueError("Account unavailable")

    if not spot_order_supported(desk, exchange):
        raise ValueError("Spot orders unavailable")

    symbol = str(symbol).strip().upper()

    if not symbol or len(symbol) > 80:
        raise ValueError("Invalid instrument")

    request = {
        "operation": "resolve_instrument",
        "exchange": exchange,
        "account": account,
        "symbol": symbol,
    }

    if chain:
        request["chain"] = chain

    response = spot_checked_read(desk, request)
    info = instrument_info(response)
    data = getattr(response, "data", None)

    if isinstance(data, dict):
        extra = data.get("instrument")
        if isinstance(extra, dict):
            info.update(extra)

        if data.get("candidates"):
            info["candidates"] = data["candidates"]

    if str(exchange).lower() in {
        "hyperliquid", "hyperliquid_spot"
    }:
        from plugins.tradespot.instrument_constraints import (
            hyperliquid_spot_metadata,
        )

        info = hyperliquid_spot_metadata(info, data)

    if info.get("candidates"):
        return info

    if not all(
        info.get(key)
        for key in ("symbol", "base", "quote")
    ):
        raise ValueError("Incomplete instrument identity")

    if info.get("market_type") not in (None, "", "spot"):
        raise ValueError("Not a spot instrument")

    return info



def spot_order_entry(session, selection, info):
    return (
        '<h3>Order details</h3>'
        '<form method="post" action="/spot/order-preview">'
        + order_hidden_fields({
            **selection,
            "csrf": session.csrf,
            "symbol": str(info["symbol"]),
        })
        + '<label>Direction</label>'
        '<div class="order-directions">'
        '<label class="order-buy">'
        '<input type="radio" name="side" '
        'value="BUY" required> BUY</label>'
        '<label class="order-sell">'
        '<input type="radio" name="side" '
        'value="SELL" required> SELL</label>'
        '</div>'
        '<label>Order type</label>'
        '<p>LIMIT</p>'
        '<label for="quantity">Quantity ('
        + esc(str(info["base"]))
        + ')</label>'
        '<input id="quantity" name="quantity" '
        'inputmode="decimal" maxlength="37" required>'
        '<label for="price">Limit price ('
        + esc(str(info["quote"]))
        + ')</label>'
        '<input id="price" name="price" '
        'inputmode="decimal" maxlength="37" required>'
        '<button type="submit">Review order</button>'
        '</form>'
    )


def spot_order_decimal(value, allow_zero=False):
    from decimal import Decimal

    if value is None or isinstance(value, bool):
        raise ValueError("Missing decimal")

    number = Decimal(str(value))

    if not number.is_finite() or number < 0:
        raise ValueError("Invalid decimal")

    if not allow_zero and number == 0:
        raise ValueError("Positive decimal required")

    if abs(number.adjusted()) > 100:
        raise ValueError("Decimal outside bounds")

    return number


def spot_order_text(value):
    return format(value.normalize(), "f")


def spot_order_selection(form):
    return {
        key: str(form.get(key, ""))
        for key in ("exchange", "account", "chain")
    }


def spot_order_metadata(info):
    return {
        key: str(info.get(key) or "")
        for key in (
            "symbol", "native_symbol", "base", "quote",
            "size_increment", "price_increment",
            "minimum_size", "minimum_notional",
            "max_qty", "maximum_size",
        )
    }


def prepare_spot_order(desk, form):
    from decimal import Decimal, ROUND_DOWN

    selection = spot_order_selection(form)

    side = str(form.get("side") or "").upper()

    if side not in {"BUY", "SELL"}:
        raise ValueError("Invalid side")

    quantity = Decimal(
        positive_order_decimal(form.get("quantity", ""))
    )
    price = Decimal(
        positive_order_decimal(form.get("price", ""))
    )

    symbol = str(form.get("symbol") or "").strip().upper()

    info = resolve_spot_instrument(
        desk, selection, symbol
    )

    if (
        info.get("candidates")
        or str(info["symbol"]).upper() != symbol
    ):
        raise ValueError("Exact spot pair required")

    caps = set(desk.capabilities(selection["exchange"]))

    request = {
        "operation": "new_order",
        "exchange": selection["exchange"],
        "account": selection["account"],
        "symbol": str(info["symbol"]),
        "side": side,
        "order_type": "LIMIT",
    }

    if selection["chain"]:
        request["chain"] = selection["chain"]

    if "preview_order" in caps:
        preview_request = {
            **request,
            "operation": "preview_order",
            "quantity": spot_order_text(quantity),
            "price": spot_order_text(price),
        }

        response = spot_checked_read(
            desk, preview_request
        )

        data = getattr(response, "data", None)

        if not isinstance(data, dict):
            raise ValueError("Missing native preview")

        if str(
            data.get("validation_status") or ""
        ).lower() not in {"valid", "ok", "accepted"}:
            raise ValueError("Native preview rejected")

        preview_info = instrument_info(response)

        if (
            str(preview_info.get("symbol") or "").upper()
            != symbol
        ):
            raise ValueError("Preview instrument changed")

        normalized_qty = spot_order_decimal(
            data.get("quantity")
        )
        normalized_price = spot_order_decimal(
            data.get("limit_price")
        )

        available = spot_order_decimal(
            data.get("available"), allow_zero=True
        )
        required = spot_order_decimal(
            data.get("required")
        )
        notional = spot_order_decimal(
            data.get("estimated_notional")
        )
        minimum = spot_order_decimal(
            data.get("minimum_notional"),
            allow_zero=True,
        )

        required_asset = str(
            data.get("required_asset") or ""
        )

        if not required_asset:
            raise ValueError("Missing required asset")

        if normalized_qty > quantity:
            raise ValueError("Unexpected quantity increase")

        if (
            side == "BUY"
            and normalized_price > price
        ):
            raise ValueError("Unexpected buy price increase")

        if (
            side == "SELL"
            and normalized_price > price
        ):
            raise ValueError("Unexpected price normalization")

        if notional != normalized_qty * normalized_price:
            raise ValueError("Inconsistent native notional")

        expected = (
            notional if side == "BUY"
            else normalized_qty
        )

        if required != expected:
            raise ValueError("Inconsistent native requirement")

        quantity = normalized_qty
        price = normalized_price

    else:
        if info.get("isSpotTradingAllowed") is False:
            raise ValueError("Spot trading unavailable")

        if info.get("api_eligible") is False:
            raise ValueError("API trading unavailable")

        types = info.get("orderTypes")

        if types and "LIMIT" not in {
            str(value).upper() for value in types
        }:
            raise ValueError("Limit orders unavailable")

        size_step = spot_order_decimal(
            info.get("size_increment")
            or info.get("size_step")
        )
        price_step = spot_order_decimal(
            info.get("price_increment")
            or info.get("price_tick")
        )

        quantity = (
            (quantity / size_step).to_integral_value(
                rounding=ROUND_DOWN
            ) * size_step
        )
        price = (
            (price / price_step).to_integral_value(
                rounding=ROUND_DOWN
            ) * price_step
        )

        if quantity <= 0 or price <= 0:
            raise ValueError("Order rounds to zero")

        minimum_qty = spot_order_decimal(
            info.get("minimum_size")
            or info.get("min_qty")
            or "0",
            allow_zero=True,
        )

        maximum_qty = spot_order_decimal(
            info.get("maximum_size")
            or info.get("max_qty")
            or "0",
            allow_zero=True,
        )

        if quantity < minimum_qty:
            raise ValueError("Below minimum quantity")

        if maximum_qty and quantity > maximum_qty:
            raise ValueError("Above maximum quantity")

        minimum = spot_order_decimal(
            info.get("minimum_notional")
            or info.get("min_notional"),
            allow_zero=True,
        )

        notional = quantity * price

        required_asset = str(
            info["quote"] if side == "BUY"
            else info["base"]
        ).upper()

        required = (
            notional if side == "BUY" else quantity
        )

        balance_request = {
            "operation": "balance",
            "exchange": selection["exchange"],
            "account": selection["account"],
        }

        if selection["chain"]:
            balance_request["chain"] = selection["chain"]

        response = spot_checked_read(
            desk, balance_request
        )

        data = getattr(response, "data", None)

        if not isinstance(data, dict):
            raise ValueError("Missing balance data")

        assets = data.get("assets")

        if not isinstance(assets, list):
            raise ValueError("Missing available assets")

        matches = [
            item for item in assets
            if isinstance(item, dict)
            and str(item.get("asset") or "").upper()
                == required_asset
        ]

        if len(matches) != 1:
            raise ValueError("Required asset unavailable")

        available = spot_order_decimal(
            matches[0].get("free"), allow_zero=True
        )

    if notional < minimum:
        raise ValueError("Below minimum notional")

    if available < required:
        raise ValueError("Insufficient available balance")

    request.update({
        "quantity": spot_order_text(quantity),
        "price": spot_order_text(price),
    })

    preview = {
        "base": str(info["base"]),
        "quote": str(info["quote"]),
        "required_asset": required_asset,
        "required": spot_order_text(required),
        "available": spot_order_text(available),
        "estimated_notional": spot_order_text(notional),
        "minimum_notional": spot_order_text(minimum),
        "metadata": spot_order_metadata(info),
    }

    return request, preview


def spot_order_review(
    session, request, preview, confirmation
):
    fields = (
        ("Exchange", request["exchange"]),
        ("Account", request["account"]),
        ("Instrument", request["symbol"]),
        ("Side", request["side"]),
        ("Order type", "LIMIT"),
        ("Quantity", request["quantity"] + " " + preview["base"]),
        ("Limit price", request["price"] + " " + preview["quote"]),
        (
            "Estimated value",
            preview["estimated_notional"] + " " + preview["quote"],
        ),
        (
            "Required",
            preview["required"] + " " + preview["required_asset"],
        ),
        (
            "Available",
            preview["available"] + " " + preview["required_asset"],
        ),
        (
            "Minimum notional",
            preview["minimum_notional"] + " " + preview["quote"],
        ),
    )

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>Review Spot Order</h2>'
        + '<dl>'
        + "".join(
            '<dt>' + esc(label) + '</dt>'
            '<dd>' + esc(str(value)) + '</dd>'
            for label, value in fields
        )
        + '</dl>'
        '<p class="notice">Confirmation places a real LIMIT order. '
        'Fees are not included in the estimated value.</p>'
        '<form method="post" action="/spot/order-confirm">'
        + order_hidden_fields({
            "csrf": session.csrf,
            "confirmation": confirmation,
        })
        + '<button type="submit">Confirm Live Order</button>'
        '</form>'
        '<form method="post" action="/spot/order-edit">'
        + order_hidden_fields({
            "csrf": session.csrf,
            "confirmation": confirmation,
        })
        + '<button type="submit">Edit order</button>'
        '</form></section>'
    )


def execute_confirmed_spot_order(desk, stored):
    import uuid

    if stored.get("operation") != "spot_new_order":
        return "wrong_type", None

    original = stored.get("_web_spot_request")
    preview = stored.get("_web_spot_preview")

    if not isinstance(original, dict) or not isinstance(preview, dict):
        return "unavailable", None

    try:
        current, fresh = prepare_spot_order(
            desk, original
        )

        if current != original:
            return "changed", None

        # Available balance may change, provided it is still sufficient.
        for key in (
            "metadata", "base", "quote", "required_asset",
            "required", "estimated_notional", "minimum_notional",
        ):
            if fresh[key] != preview[key]:
                return "changed", None

    except Exception:
        return "unavailable", None

    live = {
        **current,
        "dry_run": False,
        "client_order_id": uuid.uuid4().hex,
    }

    try:
        response = desk.execute(live)
    except Exception:
        return "uncertain", None

    if (
        getattr(response, "operation", None) != "new_order"
        or getattr(response, "exchange", None) != live["exchange"]
        or getattr(response, "account", None) != live["account"]
    ):
        return "uncertain", None

    order = getattr(response, "order", None)

    if (
        getattr(response, "success", False) is not True
        or order is None
    ):
        return "uncertain", order

    try:
        result_status = str(order.status).lower()

        def normalized_pair(value):
            return str(value or "").upper().replace("/", "")

        allowed_symbols = {
            normalized_pair(current["symbol"]),
            normalized_pair(
                preview["metadata"].get("native_symbol")
            ),
        } - {""}

        if (
            normalized_pair(order.symbol) not in allowed_symbols
            or str(order.side).upper() != live["side"]
            or str(order.order_type).upper() != "LIMIT"
            or spot_order_decimal(order.submitted_volume)
                != spot_order_decimal(live["quantity"])
            or spot_order_decimal(order.submitted_price)
                != spot_order_decimal(live["price"])
        ):
            return "uncertain", order

        if (
            order.verified is True
            and order.exchange_order_id is not None
            and result_status in {
                "resting", "filled", "new",
                "partially_filled", "success",
                "accepted", "open",
            }
        ):
            return "verified", order

    except Exception:
        return "uncertain", order

    return "unconfirmed", order


def spot_order_result(session, stored, outcome, order):
    request = stored["_web_spot_request"]

    headings = {
        "verified": "Spot order accepted",
        "unconfirmed": "Spot order not fully confirmed",
        "uncertain": "Spot order outcome uncertain",
        "changed": "Order details changed — review again",
        "unavailable": "Order validation unavailable — no submission",
        "wrong_type": "Wrong confirmation type",
    }

    fields = [
        ("Exchange", request["exchange"]),
        ("Account", request["account"]),
        ("Instrument", request["symbol"]),
        ("Side", request["side"]),
        ("Requested quantity", request["quantity"]),
        ("Requested price", request["price"]),
    ]

    if order is not None:
        fields.extend([
            ("Submitted quantity", getattr(order, "submitted_volume", None)),
            ("Submitted price", getattr(order, "submitted_price", None)),
            ("Order ID", getattr(order, "exchange_order_id", None)),
            ("Backend status", getattr(order, "status", None)),
        ])

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>' + esc(headings[outcome]) + '</h2>'
        + '<dl>'
        + "".join(
            '<dt>' + esc(label) + '</dt>'
            '<dd>' + esc(str(value) if value is not None else "—")
            + '</dd>'
            for label, value in fields
        )
        + '</dl>'
        '<p class="notice">Check holdings, open orders and fills '
        'before placing another order. No automatic retry.</p>'
        + discovery_link(
            "/spot", "Holdings & Open Orders",
            **spot_order_selection(request),
            operation="holdings_orders",
        )
        + discovery_link(
            "/spot", "Back to operations",
            **spot_order_selection(request),
        )
        + '</section>'
    )



def spot_ladder_supported(desk, exchange):
    caps = set(desk.capabilities(exchange) or [])
    return (
        spot_order_supported(desk, exchange)
        and "ladder" in caps
    )


def spot_ladder_selection(session, selection):
    return spot_instrument_selection(
        session, selection
    ).replace(
        'action="/spot/resolve"',
        'action="/spot/ladder-resolve"'
    )


def spot_ladder_entry(session, selection, info):
    from plugins.trade.ladder_math import LADDER_DISTRIBUTIONS

    return (
        '<h3>Spot Ladder</h3>'
        '<p>BUY budget is measured in '
        + esc(str(info["quote"]))
        + '. SELL quantity is measured in '
        + esc(str(info["base"]))
        + '.</p>'
        '<form method="post" action="/spot/ladder-preview">'
        + order_hidden_fields({
            **selection,
            "csrf": session.csrf,
            "symbol": str(info["symbol"]),
        })
        + '<label>Direction</label>'
        '<div class="order-directions">'
        '<label class="order-buy">'
        '<input type="radio" name="side" '
        'value="BUY" required> BUY</label>'
        '<label class="order-sell">'
        '<input type="radio" name="side" '
        'value="SELL" required> SELL</label>'
        '</div>'
        '<label>Distribution</label>'
        '<select name="distribution" required>'
        + "".join(
            '<option value="' + esc(key) + '">'
            + esc(label) + '</option>'
            for key, label in LADDER_DISTRIBUTIONS
        )
        + '</select>'
        '<label>Start price</label>'
        '<input name="start_price" inputmode="decimal" required>'
        '<label>End price</label>'
        '<input name="end_price" inputmode="decimal" required>'
        '<label>Total BUY budget / SELL quantity</label>'
        '<input name="total_amount" inputmode="decimal" required>'
        '<label>Number of orders</label>'
        '<input name="order_count" inputmode="numeric" '
        'maxlength="4" required>'
        '<button type="submit">Review Ladder</button>'
        '</form>'
    )


def prepare_spot_ladder(desk, form):
    from decimal import Decimal
    from plugins.trade.ladder_math import LADDER_DISTRIBUTION_IDS

    selection = spot_order_selection(form)
    exchange = selection["exchange"]

    if not spot_ladder_supported(desk, exchange):
        raise ValueError("Spot ladder unavailable")

    side = str(form.get("side") or "").upper()

    if side not in {"BUY", "SELL"}:
        raise ValueError("Invalid side")

    distribution = str(form.get("distribution") or "")

    if distribution not in LADDER_DISTRIBUTION_IDS:
        raise ValueError("Invalid distribution")

    raw_count = str(form.get("order_count") or "")

    if (
        not raw_count.isascii()
        or not raw_count.isdigit()
        or len(raw_count) > 4
    ):
        raise ValueError("Invalid order count")

    count = int(raw_count)

    if not 1 <= count <= 500:
        raise ValueError("Invalid order count")

    start = Decimal(
        positive_order_decimal(form.get("start_price", ""))
    )
    end = Decimal(
        positive_order_decimal(form.get("end_price", ""))
    )
    total = Decimal(
        positive_order_decimal(form.get("total_amount", ""))
    )

    symbol = str(form.get("symbol") or "").strip().upper()

    info = resolve_spot_instrument(
        desk, selection, symbol
    )

    if (
        info.get("candidates")
        or str(info["symbol"]).upper() != symbol
    ):
        raise ValueError("Exact spot pair required")

    if (
        info.get("isSpotTradingAllowed") is False
        or info.get("api_eligible") is False
    ):
        raise ValueError("Spot trading unavailable")

    plan_request = {
        "exchange": exchange,
        "account": selection["account"],
        "side": side,
        "distribution": distribution,
        "start_price": start,
        "end_price": end,
        "order_count": count,
        "instrument": info,
        "total_volume": total if side == "SELL" else None,
        "total_quote_budget": total if side == "BUY" else None,
    }

    if selection["chain"]:
        plan_request["chain"] = selection["chain"]

    response = desk.plan_ladder(plan_request)

    if (
        getattr(response, "success", False) is not True
        or getattr(response, "operation", None) != "plan_ladder"
        or getattr(response, "exchange", None) != exchange
        or getattr(response, "account", None)
            != selection["account"]
    ):
        raise ValueError("Ladder planner unavailable")

    data = getattr(response, "data", None)

    if not isinstance(data, dict):
        raise ValueError("Missing ladder plan")

    plan = data.get("plan")

    if not isinstance(plan, dict) or plan.get("_error"):
        raise ValueError("Invalid ladder plan")

    if plan.get("distribution") != distribution:
        raise ValueError("Unexpected ladder distribution")

    raw_children = plan.get("children")

    if (
        not isinstance(raw_children, list)
        or len(raw_children) != count
    ):
        raise ValueError("Unexpected ladder child count")

    children = []
    total_size = Decimal("0")
    total_notional = Decimal("0")

    low, high = sorted((start, end))
    previous = None

    for child in raw_children:
        if not isinstance(child, dict):
            raise ValueError("Invalid ladder child")

        quantity = spot_order_decimal(child.get("size"))
        price = spot_order_decimal(child.get("price"))

        if not low <= price <= high:
            raise ValueError("Child outside price range")

        if previous is not None:
            if start <= end and price < previous:
                raise ValueError("Unexpected price sequence")

            if start > end and price > previous:
                raise ValueError("Unexpected price sequence")

        previous = price

        children.append({
            "size": spot_order_text(quantity),
            "price": spot_order_text(price),
        })

        total_size += quantity
        total_notional += quantity * price

    if spot_order_decimal(plan.get("total_size")) != total_size:
        raise ValueError("Inconsistent ladder quantity")

    if spot_order_decimal(
        plan.get("total_notional")
    ) != total_notional:
        raise ValueError("Inconsistent ladder notional")

    required = (
        total_notional if side == "BUY" else total_size
    )

    if required > total:
        raise ValueError("Ladder exceeds requested amount")

    asset = str(
        info["quote"] if side == "BUY" else info["base"]
    ).upper()

    balance_request = {
        "operation": "balance",
        "exchange": exchange,
        "account": selection["account"],
    }

    if selection["chain"]:
        balance_request["chain"] = selection["chain"]

    balance = spot_checked_read(desk, balance_request)

    balance_data = getattr(balance, "data", None)

    if not isinstance(balance_data, dict):
        raise ValueError("Missing balance")

    assets = balance_data.get("assets")

    if not isinstance(assets, list):
        raise ValueError("Missing assets")

    matches = [
        row for row in assets
        if isinstance(row, dict)
        and str(row.get("asset") or "").upper() == asset
    ]

    if len(matches) != 1:
        raise ValueError("Required asset unavailable")

    available = spot_order_decimal(
        matches[0].get("free"), allow_zero=True
    )

    if available < required:
        raise ValueError("Insufficient available balance")

    request = {
        **selection,
        "operation": "spot_ladder",
        "symbol": str(info["symbol"]),
        "side": side,
        "distribution": distribution,
        "start_price": spot_order_text(start),
        "end_price": spot_order_text(end),
        "total_amount": spot_order_text(total),
        "order_count": str(count),
    }

    preview = {
        "instrument": info,
        "children": children,
        "base": str(info["base"]),
        "quote": str(info["quote"]),
        "required_asset": asset,
        "required": spot_order_text(required),
        "available": spot_order_text(available),
        "unused_amount": spot_order_text(total - required),
        "total_size": spot_order_text(total_size),
        "total_notional": spot_order_text(total_notional),
        "vwap": spot_order_text(total_notional / total_size),
    }

    return request, preview


def spot_ladder_chart(request, preview):
    from decimal import Decimal

    children = preview["children"]
    sizes = [Decimal(child["size"]) for child in children]
    largest = max(sizes)

    width = 560
    step = width / len(children)

    color = (
        "#2563eb" if request["side"] == "BUY"
        else "#dc2626"
    )

    bars = []

    for index, size in enumerate(sizes):
        height = float(size / largest) * 130

        bars.append(
            '<rect x="' + str(round(20 + index * step, 3))
            + '" y="' + str(round(145 - height, 3))
            + '" width="' + str(round(step * 0.82, 3))
            + '" height="' + str(round(height, 3))
            + '" fill="' + color + '"/>'
        )

    return (
        '<svg viewBox="0 0 600 185" width="100%" '
        'role="img" aria-label="Ladder quantity distribution">'
        + "".join(bars)
        + '<line x1="20" y1="145" x2="580" y2="145" '
        'stroke="currentColor"/>'
        '<text x="20" y="165" font-size="11" '
        'fill="currentColor">'
        + esc(children[0]["price"])
        + '</text>'
        '<text x="580" y="165" text-anchor="end" '
        'font-size="11" fill="currentColor">'
        + esc(children[-1]["price"])
        + '</text></svg>'
    )



def spot_ladder_confirmation_form(session, confirmation):
    if not confirmation:
        return '<button disabled>Confirm Live Ladder</button>'

    return (
        '<form method="post" action="/spot/ladder-confirm">'
        + order_hidden_fields({
            "csrf": session.csrf,
            "confirmation": confirmation,
        })
        + '<button type="submit">Confirm Live Ladder</button>'
        '</form>'
    )


SPOT_LADDER_EXECUTION_ID_LENGTHS = {'hyperliquid': 16, 'mexc': 8}


def spot_ladder_execution_id(exchange):
    """Generate an ID matching the venue's reconciliation contract."""
    import uuid

    length = SPOT_LADDER_EXECUTION_ID_LENGTHS.get(
        exchange, 24
    )

    return uuid.uuid4().hex[:length]


def spot_ladder_submission_counts(
    response, result, execution_id, expected
):
    """Reconcile actual venue submission counts without guessing."""
    data = getattr(response, "data", None)

    if not isinstance(data, dict):
        raise ValueError("Missing ladder submission details")

    if data.get("execution_id") != execution_id:
        raise ValueError("Ladder execution ID mismatch")

    counts = {}

    for key in (
        "accepted",
        "rejected",
        "unknown",
        "not_attempted",
    ):
        value = data.get(key)

        if type(value) is not int or not 0 <= value <= expected:
            raise ValueError("Invalid ladder submission count")

        alias = key + "_count"

        if alias in data and (
            type(data[alias]) is not int
            or data[alias] != value
        ):
            raise ValueError("Conflicting ladder submission counts")

        counts[key] = value

    if sum(counts.values()) != expected:
        raise ValueError("Incomplete ladder submission accounting")

    accepted = counts["accepted"]
    omitted = expected - accepted

    for field, value in (
        ("requested_order_count", expected),
        ("submitted_order_count", accepted),
        ("accepted_child_count", accepted),
        ("omitted_order_count", omitted),
    ):
        actual = getattr(result, field, None)

        if type(actual) is not int or actual != value:
            raise ValueError("Canonical ladder count mismatch")

    for field, key in (
        ("rejected_child_count", "rejected"),
        ("uncertain_child_count", "unknown"),
        ("not_attempted_child_count", "not_attempted"),
    ):
        actual = getattr(result, field, None)

        if actual is not None and (
            type(actual) is not int
            or actual != counts[key]
        ):
            raise ValueError("Conflicting canonical ladder details")

    if "planned_child_count" in data and (
        type(data["planned_child_count"]) is not int
        or data["planned_child_count"] != expected
    ):
        raise ValueError("Planned child count mismatch")

    return counts


def spot_ladder_submission_outcome(
    response, result, execution_id, expected
):
    """Classify the venue result conservatively."""
    try:
        counts = spot_ladder_submission_counts(
            response, result, execution_id, expected
        )
    except (ValueError, TypeError, AttributeError):
        return "uncertain"

    status = str(
        getattr(result, "status", "") or ""
    ).strip().lower()

    if status in {
        "", "unknown", "uncertain", "timeout",
        "serialization_failed", "dry_run",
        "preview", "built", "simulated",
    }:
        return "uncertain"

    if counts["unknown"]:
        return "uncertain"

    if getattr(response, "success", False) is not True:
        return "uncertain"

    if (
        counts["rejected"]
        or counts["not_attempted"]
        or counts["accepted"] < expected
        or getattr(result, "partial", False)
        or getattr(result, "rate_limited", False)
    ):
        return "partial"

    if (
        counts["accepted"] == expected
        and getattr(result, "verified", False) is True
        and getattr(result, "partial", None) is False
        and status == "success"
    ):
        return "verified"

    return "unconfirmed"


class SpotLadderDisplayResult:
    """Presentation-only view of an immutable adapter result."""

    def __init__(self, result, counts=None):
        self._result = result
        self._counts = counts

    def __getattr__(self, name):
        fields = {
            "accepted_child_count": "accepted",
            "rejected_child_count": "rejected",
            "uncertain_child_count": "unknown",
            "not_attempted_child_count": "not_attempted",
        }

        if name in fields:
            if self._counts is None:
                return None

            return self._counts[fields[name]]

        return getattr(self._result, name)


def spot_ladder_display_result(
    response, result, execution_id, expected
):
    """Expose validated submission details without mutating the result."""
    try:
        counts = spot_ladder_submission_counts(
            response, result, execution_id, expected
        )
    except (ValueError, TypeError, AttributeError):
        counts = None

    return SpotLadderDisplayResult(result, counts)


def revalidate_confirmed_hyperliquid_spot_ladder(
    desk, original, preview
):
    """Check current execution conditions without rebuilding orders."""
    from copy import deepcopy
    from decimal import Decimal

    selection = spot_order_selection(original)
    exchange = selection["exchange"]

    if not spot_ladder_supported(desk, exchange):
        raise ValueError("Spot ladder unavailable")

    symbol = str(original["symbol"]).strip().upper()

    info = resolve_spot_instrument(
        desk, selection, symbol
    )

    if (
        info.get("candidates")
        or str(info["symbol"]).upper() != symbol
        or info.get("isSpotTradingAllowed") is False
        or info.get("api_eligible") is False
    ):
        raise ValueError("Spot instrument unavailable")

    # Preserve the existing conservative metadata comparison.
    # A changed instrument requires a new user confirmation.
    from plugins.tradespot.instrument_constraints import (
        same_hyperliquid_spot_constraints,
    )

    if not same_hyperliquid_spot_constraints(
        preview["instrument"], info
    ):
        return None

    side = original["side"]

    if side not in {"BUY", "SELL"}:
        raise ValueError("Invalid confirmed side")

    children = preview["children"]

    if (
        not isinstance(children, list)
        or len(children) != int(original["order_count"])
    ):
        raise ValueError("Invalid confirmed child count")

    asset = str(
        info["quote"] if side == "BUY" else info["base"]
    ).upper()

    if asset != preview["required_asset"]:
        return None

    required = spot_order_decimal(preview["required"])

    if required > spot_order_decimal(
        original["total_amount"]
    ):
        raise ValueError("Confirmed amount exceeds budget")

    balance_request = {
        "operation": "balance",
        "exchange": exchange,
        "account": selection["account"],
    }

    if selection["chain"]:
        balance_request["chain"] = selection["chain"]

    balance = spot_checked_read(desk, balance_request)
    balance_data = getattr(balance, "data", None)

    if not isinstance(balance_data, dict):
        raise ValueError("Missing balance")

    assets = balance_data.get("assets")

    if not isinstance(assets, list):
        raise ValueError("Missing assets")

    matches = [
        row for row in assets
        if isinstance(row, dict)
        and str(row.get("asset") or "").upper() == asset
    ]

    if len(matches) != 1:
        raise ValueError("Required asset unavailable")

    available = spot_order_decimal(
        matches[0].get("free"), allow_zero=True
    )

    if available < required:
        raise ValueError("Insufficient available balance")

    confirmed = deepcopy(preview)

    confirmed["available"] = spot_order_text(available)

    return confirmed


def execute_confirmed_spot_ladder(desk, stored, on_progress=None):
    import uuid

    if stored.get("operation") != "spot_ladder":
        return "wrong_type", None, None

    original = stored.get("_web_spot_ladder_request")
    preview = stored.get("_web_spot_ladder_preview")

    if not isinstance(original, dict) or not isinstance(preview, dict):
        return "unavailable", None, None

    try:
        if str(original.get("exchange") or "").lower() in {
            "hyperliquid", "hyperliquid_spot"
        }:
            current = original

            fresh = revalidate_confirmed_hyperliquid_spot_ladder(
                desk, original, preview
            )

            if fresh is None:
                return "changed", None, None

        else:
            # Preserve the existing MEXC and legacy paths.
            current, fresh = prepare_spot_ladder(
                desk, original
            )

            if current != original:
                return "changed", None, None

            old_plan = {
                key: value
                for key, value in preview.items()
                if key != "available"
            }

            new_plan = {
                key: value
                for key, value in fresh.items()
                if key != "available"
            }

            if old_plan != new_plan:
                return "changed", None, None

        execution_id = spot_ladder_execution_id(current["exchange"])

        children = []

        for index, child in enumerate(fresh["children"]):
            children.append({
                "instrument": fresh["instrument"],
                "symbol": current["symbol"],
                "side": current["side"],
                "quantity": child["size"],
                "price": child["price"],
                "client_order_id": (
                    f"ws_{execution_id}_{index:03d}"
                ),
            })

        if len(children) != int(current["order_count"]):
            return "changed", None, None

        if len({
            child["client_order_id"] for child in children
        }) != len(children):
            return "unavailable", None, None

        live = {
            "operation": "ladder",
            "exchange": current["exchange"],
            "account": current["account"],
            "distribution": current["distribution"],
            "children": children,
            "execution_id": execution_id,
            "dry_run": False,
        }

        if current["exchange"] in SPOT_LADDER_EXECUTION_ID_LENGTHS:
            live["instrument"] = dict(fresh["instrument"])

        if current.get("chain"):
            live["chain"] = current["chain"]

    except Exception:
        return "unavailable", None, None

    # Exactly one backend invocation.
    # Never retry an uncertain submission.

    try:
        if callable(on_progress):
            live["on_progress"] = on_progress
        response = desk.execute(live)
    except Exception:
        return "uncertain", None, execution_id

    if (
        getattr(response, "operation", None) != "ladder"
        or getattr(response, "exchange", None) != live["exchange"]
        or getattr(response, "account", None) != live["account"]
    ):
        return "uncertain", None, execution_id

    result = getattr(response, "ladder", None)

    if result is None:
        return "uncertain", None, execution_id

    try:
        expected = len(children)

        requested = result.requested_order_count
        submitted = result.submitted_order_count

        if (
            type(requested) is not int
            or type(submitted) is not int
            or requested != expected
            or not 0 <= submitted <= expected
        ):
            return "uncertain", result, execution_id

        def pair(value):
            return str(value or "").upper().replace("/", "")

        allowed_symbols = {
            pair(current["symbol"]),
            pair(fresh["instrument"].get("native_symbol")),
            pair(fresh["instrument"].get("display_symbol")),
        } - {""}

        if (
            pair(result.symbol) not in allowed_symbols
            or str(result.side).upper() != current["side"]
            or result.distribution != current["distribution"]
        ):
            return "uncertain", result, execution_id

        # Actual Spot adapters publish detailed submission
        # accounting separately from CanonicalLadderResult.
        if current["exchange"] in SPOT_LADDER_EXECUTION_ID_LENGTHS:
            outcome = spot_ladder_submission_outcome(
                response,
                result,
                execution_id,
                expected,
            )

            result = spot_ladder_display_result(
                response,
                result,
                execution_id,
                expected,
            )

            return outcome, result, execution_id

        counts = {}

        for key in (
            "accepted_child_count",
            "rejected_child_count",
            "uncertain_child_count",
            "not_attempted_child_count",
            "omitted_order_count",
        ):
            value = getattr(result, key, None)

            if value is not None:
                if (
                    type(value) is not int
                    or not 0 <= value <= expected
                ):
                    return "uncertain", result, execution_id

            counts[key] = value

        accepted = counts["accepted_child_count"]

        if accepted is not None and accepted > submitted:
            return "uncertain", result, execution_id

        status = str(result.status).lower()

        if status in {
            "dry_run", "preview", "built", "simulated"
        }:
            return "uncertain", result, execution_id

        if counts["uncertain_child_count"]:
            return "uncertain", result, execution_id

        if (
            result.partial is True
            or submitted < expected
            or counts["rejected_child_count"]
            or counts["not_attempted_child_count"]
            or counts["omitted_order_count"]
            or getattr(result, "rate_limited", False)
            or (
                accepted is not None
                and accepted < expected
            )
        ):
            return "partial", result, execution_id

        if (
            getattr(response, "success", False) is True
            and result.verified is True
            and submitted == expected
            and accepted == expected
            and status in {
                "success", "submitted", "verified",
                "complete", "completed", "accepted",
            }
        ):
            return "verified", result, execution_id

    except Exception:
        return "uncertain", result, execution_id

    return "unconfirmed", result, execution_id


def spot_ladder_result(
    session, stored, outcome, result, execution_id
):
    request = stored["_web_spot_ladder_request"]
    preview = stored["_web_spot_ladder_preview"]

    headings = {
        "verified": "Spot ladder accepted",
        "partial": "Spot ladder incomplete",
        "unconfirmed": "Spot ladder not fully confirmed",
        "uncertain": "Spot ladder outcome uncertain",
        "changed": "Ladder changed — review again",
        "unavailable": "Ladder validation unavailable — no submission",
        "wrong_type": "Wrong confirmation type",
    }

    fields = [
        ("Exchange", request["exchange"]),
        ("Account", request["account"]),
        ("Instrument", request["symbol"]),
        ("Side", request["side"]),
        ("Distribution", request["distribution"]),
        ("Requested orders", request["order_count"]),
        (
            "Planned quantity",
            preview["total_size"] + " " + preview["base"],
        ),
        (
            "Planned notional",
            preview["total_notional"] + " " + preview["quote"],
        ),
        ("Execution ID", execution_id),
    ]

    if result is not None:
        for label, key in (
            ("Submitted orders", "submitted_order_count"),
            ("Accepted orders", "accepted_child_count"),
            ("Rejected orders", "rejected_child_count"),
            ("Uncertain orders", "uncertain_child_count"),
            ("Not attempted", "not_attempted_child_count"),
            ("Omitted orders", "omitted_order_count"),
            ("Submitted quantity", "submitted_volume"),
            ("Backend status", "status"),
            ("Rate limited", "rate_limited"),
        ):
            fields.append((
                label, getattr(result, key, None)
            ))

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>' + esc(headings[outcome]) + '</h2>'
        + '<dl>'
        + "".join(
            '<dt>' + esc(label) + '</dt>'
            '<dd>' + esc(
                str(value) if value is not None else "—"
            ) + '</dd>'
            for label, value in fields
        )
        + '</dl>'
        '<p class="notice">Check exchange orders and fills '
        'before submitting another ladder. '
        'No automatic retry or replacement orders.</p>'
        + discovery_link(
            "/spot", "Holdings & Open Orders",
            **spot_order_selection(request),
            operation="holdings_orders",
        )
        + discovery_link(
            "/spot", "Back to operations",
            **spot_order_selection(request),
        )
        + '</section>'
    )


def spot_ladder_review(session, request, preview, confirmation=None):
    from plugins.trade.ladder_math import ladder_distribution_label

    asset = preview["required_asset"]

    fields = (
        ("Exchange", request["exchange"]),
        ("Account", request["account"]),
        ("Instrument", request["symbol"]),
        ("Side", request["side"]),
        ("Distribution", ladder_distribution_label(
            request["distribution"]
        )),
        ("Orders", request["order_count"]),
        ("Requested amount", request["total_amount"] + " " + asset),
        ("Required amount", preview["required"] + " " + asset),
        ("Available amount", preview["available"] + " " + asset),
        ("Unused amount", preview["unused_amount"] + " " + asset),
        ("Total quantity", preview["total_size"] + " " + preview["base"]),
        ("Total notional", preview["total_notional"] + " " + preview["quote"]),
        ("VWAP", preview["vwap"] + " " + preview["quote"]),
    )

    rows = [
        (index, child["price"], child["size"])
        for index, child in enumerate(
            preview["children"], start=1
        )
    ]

    sample_rows = []

    if str(request.get("exchange") or "").lower() in {
        "hyperliquid", "hyperliquid_spot"
    }:
        from plugins.trade.ladder_presentation import (
            spot_ladder_presentation,
        )

        summary = spot_ladder_presentation(
            preview,
            request,
            instrument_info=preview["instrument"],
        )

        fields = [
            (
                "Exchange/Account",
                summary["exchange"] + " / " + summary["account"],
            ),
            (
                "Ladder",
                summary["direction"] + " "
                + summary["symbol"] + " "
                + summary["distribution"],
            ),
            ("Price range", summary["price_range"]),
            *summary["fields"],
        ]

        sample_rows = [
            ("…", "…", "…")
            if row.get("gap")
            else (row["order"], row["price"], row["size"])
            for row in summary["rows"]
        ]

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>Review Spot Ladder</h2><dl>'
        + "".join(
            '<dt>' + esc(label) + '</dt>'
            '<dd>' + esc(str(value)) + '</dd>'
            for label, value in fields
        )
        + '</dl>'
        + spot_ladder_chart(request, preview)
        + (
            spot_table(
                ("Order", "Limit price", "Quantity"),
                sample_rows,
            )
            if sample_rows else ""
        )
        + '<details><summary>View individual orders</summary>'
        + spot_table(
            ("Order", "Limit price", "Quantity"), rows
        )
        + '</details>'
        + (
            '<p class="notice">Exact prepared ladder. Fees excluded. '
            'Confirmation submits real LIMIT orders if fresh '
            'instrument and balance checks pass.</p>'
            if str(request.get("exchange") or "").lower()
            in {"hyperliquid", "hyperliquid_spot"}
            else
            '<p class="notice">Estimated plan. Fees excluded. '
            'Confirmation submits real LIMIT orders.</p>'
        )
        + spot_ladder_confirmation_form(session, confirmation)
        + discovery_link(
            "/spot", "Edit ladder",
            **spot_order_selection(request),
            operation="ladder",
        )
        + '</section>'
    )


def spot_instrument_page(session, desk, selection, symbol, flow="new_order"):
    info = resolve_spot_instrument(
        desk, selection, symbol
    )

    content = (
        '<section class="panel">'
        + header(session)
        + ('<h2>Trade Spot — Ladder</h2>' if flow == "ladder" else '<h2>Trade Spot — New Order</h2>')
        + '<p>Exchange: '
        + esc(selection["exchange"])
        + ' / '
        + esc(selection["account"])
        + '</p>'
        + discovery_link(
            "/spot", "Back to operations", **selection
        )
    )

    candidates = info.get("candidates") or []

    from plugins.trade.instrument_picker import (
        build_priced_candidates,
        candidate_symbol,
    )

    caps = list(
        desk.capabilities(selection["exchange"]) or []
    )

    if candidates or "list_instruments" in caps:
        primary = (
            info.get("symbol") if not candidates else None
        )

        ranked = build_priced_candidates(
            desk,
            selection["exchange"],
            selection["account"],
            symbol,
            primary_native=primary,
            agent_candidates=candidates,
            capabilities=caps,
            chain=selection.get("chain", ""),
            market_type="spot",
            fetch_missing_prices=False,
        )

        if not ranked:
            raise ValueError("No eligible spot instrument found")

        if (
            len(ranked) == 1
            and primary
            and candidate_symbol(ranked[0]) == primary
        ):
            candidates = []
        else:
            candidates = ranked

    if candidates:
        content += '<h3>Select exact trading pair</h3>'

        for candidate in candidates:
            if isinstance(candidate, dict):
                pair = str(
                    candidate.get("symbol")
                    or candidate.get("display_symbol")
                    or ""
                )
            elif isinstance(candidate, str):
                pair = candidate
            else:
                continue

            if not pair or len(pair) > 80:
                continue

            content += (
                (
                    '<form method="post" action="/spot/ladder-resolve">'
                    if flow == "ladder"
                    else '<form method="post" action="/spot/resolve">'
                )
                + order_hidden_fields({
                    **selection,
                    "csrf": session.csrf,
                    "symbol": pair,
                })
                + '<button type="submit">'
                + esc(_instrument_picker_label(candidate, pair))
                + '</button></form>'
            )

        return page(content + '</section>')

    price = None

    if "market_price" in desk.capabilities(
        selection["exchange"]
    ):
        try:
            request = {
                "operation": "market_price",
                "exchange": selection["exchange"],
                "account": selection["account"],
                "symbol": info["symbol"],
            }

            if selection.get("chain"):
                request["chain"] = selection["chain"]

            response = spot_checked_read(desk, request)
            market = getattr(response, "market_price", None)

            if market is not None:
                price = (
                    getattr(market, "price", None)
                    or getattr(market, "mark_price", None)
                )

            if not price and isinstance(
                getattr(response, "data", None), dict
            ):
                price = response.data.get("price")

        except Exception:
            price = None

    content += '<h3>' + esc(info["symbol"]) + '</h3>'

    fields = [
        ("Base asset", info["base"]),
        ("Quote currency", info["quote"]),
        ("Market price", price),
        ("Quantity increment", info.get("size_increment")),
        ("Price increment", info.get("price_increment")),
        ("Minimum quantity", info.get("minimum_size")),
        ("Minimum notional", info.get("minimum_notional")),
    ]

    content += '<dl>'

    for label, value in fields:
        content += (
            '<dt>' + esc(label) + '</dt>'
            '<dd>' + esc(
                str(value) if value is not None else "Unavailable"
            ) + '</dd>'
        )

    content += (
        '</dl>'
        + (
            spot_ladder_entry(session, selection, info)
            if flow == "ladder"
            else spot_order_entry(session, selection, info)
        )
        + (
            spot_ladder_selection(session, selection)
            if flow == "ladder"
            else spot_instrument_selection(session, selection)
        )
        + '</section>'
    )

    return page(content)



def spot_cancel_supported(desk, exchange):
    caps = set(desk.capabilities(exchange) or [])

    return (
        "cancel_orders" in caps
        and bool({"orders", "open_orders"} & caps)
    )


CANONICAL_SPOT_CANCEL_EXCHANGES = frozenset(('hyperliquid', 'mexc'))


def spot_canonical_group_count(group):
    """Read the canonical count, retaining legacy test compatibility."""
    if hasattr(group, "order_count"):
        return group.order_count

    return getattr(group, "count", None)


def spot_order_group_key(symbol, side):
    if not isinstance(symbol, str):
        raise ValueError("Invalid spot order symbol")

    if not isinstance(side, str):
        raise ValueError("Invalid spot order side")

    symbol = symbol.strip().upper().replace("/", "")
    side = side.strip().upper()

    if not symbol or side not in {"BUY", "SELL"}:
        raise ValueError("Invalid spot order identity")

    return symbol, side


def spot_canonical_order_ids(response):
    """Reconcile every raw order ID with its canonical group."""
    groups = getattr(response, "order_groups", None)

    if not isinstance(groups, (list, tuple)):
        raise ValueError("Order groups unavailable")

    expected = {}

    for group in groups:
        key = spot_order_group_key(
            getattr(group, "symbol", None),
            getattr(group, "side", None),
        )

        count = getattr(group, "order_count", None)

        if type(count) is not int or count <= 0:
            raise ValueError("Invalid canonical order count")

        if key in expected:
            raise ValueError("Ambiguous canonical order group")

        expected[key] = count

    reported = getattr(response, "open_order_count", None)

    if reported is not None and (
        type(reported) is not int
        or reported != sum(expected.values())
    ):
        raise ValueError("Canonical order count mismatch")

    data = getattr(response, "data", None)

    if not isinstance(data, dict):
        raise ValueError("Raw order records unavailable")

    rows = data.get("orders")

    if not isinstance(rows, (list, tuple)):
        raise ValueError("Raw order records unavailable")

    collected = {key: [] for key in expected}
    seen = set()

    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid raw order record")

        symbol = (
            row.get("display_symbol")
            or row.get("symbol")
            or row.get("pair")
        )

        key = spot_order_group_key(
            symbol, row.get("side")
        )

        if key not in expected:
            raise ValueError("Raw order group mismatch")

        value = row.get("order_id")

        if isinstance(value, bool) or not isinstance(
            value, (str, int)
        ):
            raise ValueError("Missing or invalid raw order ID")

        if isinstance(value, int) and value <= 0:
            raise ValueError("Invalid numeric order ID")

        order_id = str(value)

        if (
            not order_id
            or order_id != order_id.strip()
            or order_id.lower() in {"none", "null"}
            or any(
                ord(c) < 32 or ord(c) == 127
                for c in order_id
            )
        ):
            raise ValueError("Invalid raw order ID")

        identity = (key[0], order_id)

        if identity in seen:
            raise ValueError("Duplicate raw order ID")

        seen.add(identity)
        collected[key].append(order_id)

    for key, count in expected.items():
        if len(collected[key]) != count:
            raise ValueError("Incomplete raw order IDs")

    return {
        key: tuple(sorted(ids))
        for key, ids in collected.items()
    }


def spot_cancel_snapshot(desk, selection):
    exchange = selection["exchange"]
    account = selection["account"]
    chain = selection.get("chain", "")

    if exchange not in desk.list_exchanges():
        raise ValueError("Unknown exchange")

    if (account, chain) not in {
        (entry[0], entry[1])
        for entry in account_options(
            desk.list_accounts(exchange)
        )
    }:
        raise ValueError("Unknown account")

    if not spot_cancel_supported(desk, exchange):
        raise ValueError("Cancellation unavailable")

    caps = set(desk.capabilities(exchange) or [])

    operation = (
        "orders" if "orders" in caps
        else "open_orders"
    )

    request = {
        "operation": operation,
        "exchange": exchange,
        "account": account,
    }

    if chain:
        request["chain"] = chain

    response = spot_checked_read(desk, request)

    groups = getattr(response, "order_groups", None)
    count = getattr(response, "open_order_count", None)

    if not isinstance(groups, (list, tuple)):
        raise ValueError("Order groups unavailable")

    canonical_ids = None

    if exchange in CANONICAL_SPOT_CANCEL_EXCHANGES:
        # Real supported spot venues must provide canonical
        # groups and complete individual order records.
        # Never fall back to embedded group IDs.
        canonical_ids = spot_canonical_order_ids(response)

    elif any(
        hasattr(group, "order_count")
        for group in groups
    ):
        canonical_ids = spot_canonical_order_ids(response)

    elif not groups:
        data = getattr(response, "data", None)

        if isinstance(data, dict) and "orders" in data:
            canonical_ids = spot_canonical_order_ids(response)

    snapshot = {}

    for group in groups:
        symbol = str(
            getattr(group, "symbol", "") or ""
        ).strip().upper()

        side = str(
            getattr(group, "side", "") or ""
        ).strip().upper()

        if side not in {"BUY", "SELL"} or not symbol:
            raise ValueError("Invalid order group")

        size = spot_canonical_group_count(group)

        if type(size) is not int or size <= 0:
            raise ValueError("Invalid order count")

        key = (symbol, side)

        if key in snapshot:
            raise ValueError("Ambiguous order group")

        if canonical_ids is not None:
            raw_ids = canonical_ids[
                spot_order_group_key(symbol, side)
            ]
        else:
            raw_ids = getattr(group, "order_ids", None)

        ids = ()

        if raw_ids:
            if not isinstance(raw_ids, (list, tuple)):
                raise ValueError("Invalid order IDs")

            ids = tuple(
                sorted(str(value) for value in raw_ids)
            )

            if (
                len(ids) != size
                or len(set(ids)) != size
                or any(not value for value in ids)
            ):
                raise ValueError("Incomplete order IDs")

        snapshot[key] = {
            "symbol": symbol,
            "side": side,
            "count": size,
            "order_ids": ids,
            "total_size": spot_quantity(
                getattr(group, "total_size", None)
            ),
            "vwap": spot_quantity(
                getattr(group, "vwap", None)
            ),
            "min_price": spot_quantity(
                getattr(group, "min_price", None)
            ),
            "max_price": spot_quantity(
                getattr(group, "max_price", None)
            ),
        }

    grouped_count = sum(
        item["count"] for item in snapshot.values()
    )

    if count is not None:
        if type(count) is not int or count != grouped_count:
            raise ValueError("Incomplete cancellation snapshot")

    return snapshot


def prepare_spot_cancellation(desk, form):
    selection = spot_order_selection(form)

    symbol = str(
        form.get("symbol") or ""
    ).strip().upper()

    side = str(
        form.get("side") or ""
    ).strip().upper()

    if (
        not symbol
        or len(symbol) > 80
        or side not in {"BUY", "SELL"}
    ):
        raise ValueError("Invalid cancellation scope")

    snapshot = spot_cancel_snapshot(desk, selection)

    group = snapshot.get((symbol, side))

    if group is None:
        raise ValueError("No matching open orders")

    return {
        **selection,
        "operation": "spot_cancel_orders",
        "symbol": symbol,
        "side": side,
        "_web_spot_cancel_snapshot": group,
    }


def spot_cancellation_scope_unchanged(desk, stored):
    if stored.get("operation") != "spot_cancel_orders":
        return False

    try:
        fresh = prepare_spot_cancellation(desk, stored)
    except Exception:
        return False

    return fresh == stored



def spot_cancel_exact_ids(group):
    ids = group.get("order_ids")

    if not isinstance(ids, (tuple, list)):
        raise ValueError("Exact order IDs unavailable")

    if (
        not ids
        or len(ids) != group["count"]
        or len(set(ids)) != len(ids)
        or any(
            not isinstance(value, str)
            or not value.strip()
            or value.strip() != value
            or value.lower() in {"none", "null"}
            for value in ids
        )
    ):
        raise ValueError("Invalid exact order IDs")

    return tuple(ids)


def spot_cancel_selection_page(session, desk, selection):
    snapshot = spot_cancel_snapshot(desk, selection)

    content = (
        '<h2>Cancel Spot Orders</h2>'
        '<p>Select an instrument and side.</p>'
    )

    if not snapshot:
        return content + '<p>No open orders.</p>'

    for key in sorted(snapshot):
        group = snapshot[key]

        symbol = group["symbol"]
        side = group["side"]

        marker = "🔵" if side == "BUY" else "🔴"

        content += (
            '<section class="panel">'
            '<h3>' + marker + ' '
            + esc(symbol) + ' ' + esc(side)
            + '</h3>'
            '<p>' + str(group["count"])
            + ' orders · quantity '
            + esc(group["total_size"])
            + '</p>'
            '<p>VWAP ' + esc(group["vwap"])
            + ' · range '
            + esc(group["min_price"])
            + '–' + esc(group["max_price"])
            + '</p>'
        )

        try:
            spot_cancel_exact_ids(group)
        except ValueError:
            content += (
                '<p class="notice">Exact order IDs unavailable. '
                'Cancellation disabled.</p>'
                '</section>'
            )
            continue

        content += (
            '<form method="post" action="/spot/cancel-preview">'
            + order_hidden_fields({
                **selection,
                "csrf": session.csrf,
                "symbol": symbol,
                "side": side,
            })
            + '<button type="submit">Review cancellation</button>'
            '</form></section>'
        )

    return content


def spot_cancel_review(session, stored, confirmation):
    group = stored["_web_spot_cancel_snapshot"]

    ids = spot_cancel_exact_ids(group)

    fields = (
        ("Exchange", stored["exchange"]),
        ("Account", stored["account"]),
        ("Instrument", stored["symbol"]),
        ("Side", stored["side"]),
        ("Targeted orders", str(group["count"])),
        ("Total quantity", group["total_size"]),
        ("VWAP", group["vwap"]),
        ("Minimum price", group["min_price"]),
        ("Maximum price", group["max_price"]),
    )

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>Review Spot Cancellation</h2><dl>'
        + "".join(
            '<dt>' + esc(label) + '</dt>'
            '<dd>' + esc(str(value)) + '</dd>'
            for label, value in fields
        )
        + '</dl>'
        '<details><summary>Targeted order IDs</summary>'
        + spot_table(
            ("Order ID",),
            [(value,) for value in ids],
        )
        + '</details>'
        '<p class="notice">Only the reviewed order IDs '
        'will be submitted for cancellation. '
        'Opposite-side orders and other instruments '
        'are not targeted.</p>'
        '<form method="post" action="/spot/cancel-confirm">'
        + order_hidden_fields({
            "csrf": session.csrf,
            "confirmation": confirmation,
        })
        + '<button type="submit">Confirm Live Cancellation</button>'
        '</form>'
        + discovery_link(
            "/spot", "Back to cancellation",
            **spot_order_selection(stored),
            operation="cancel_orders",
        )
        + '</section>'
    )


def execute_confirmed_spot_cancellation(desk, stored):
    if stored.get("operation") != "spot_cancel_orders":
        return "wrong_type", None, None

    try:
        target = stored["_web_spot_cancel_snapshot"]
        ids = spot_cancel_exact_ids(target)

        selection = spot_order_selection(stored)

        before = spot_cancel_snapshot(desk, selection)

        key = (stored["symbol"], stored["side"])

        if before.get(key) != target:
            return "changed", None, None

        # Require exact IDs for every group so the
        # post-cancellation check can detect collateral changes.
        for group in before.values():
            spot_cancel_exact_ids(group)

        # An ID must not appear in both sides of the
        # same instrument.
        for other_key, group in before.items():
            if (
                other_key != key
                and other_key[0] == key[0]
                and set(ids).intersection(group["order_ids"])
            ):
                return "unavailable", None, None

        live = {
            "operation": "cancel_orders",
            "exchange": stored["exchange"],
            "account": stored["account"],
            "symbol": stored["symbol"],
            "side": stored["side"],
            "order_ids": list(ids),
            "dry_run": False,
        }

        if stored.get("chain"):
            live["chain"] = stored["chain"]

    except Exception:
        return "unavailable", None, None

    response = None
    result = None

    try:
        response = desk.execute(live)
    except Exception:
        pass

    identity_valid = (
        response is not None
        and getattr(response, "operation", None)
            == "cancel_orders"
        and getattr(response, "exchange", None)
            == live["exchange"]
        and getattr(response, "account", None)
            == live["account"]
    )

    if identity_valid:
        result = getattr(response, "cancel_group", None)

    # Always attempt a fresh read, including after
    # submission errors. Never retry the write.
    try:
        after = spot_cancel_snapshot(desk, selection)

        for group in after.values():
            spot_cancel_exact_ids(group)

        remaining = set()

        for other_key, group in after.items():
            if other_key[0] == key[0]:
                remaining.update(
                    set(ids).intersection(group["order_ids"])
                )

        protected_before = {
            (other_key, oid)
            for other_key, group in before.items()
            if other_key != key
            for oid in group["order_ids"]
        }

        protected_after = {
            (other_key, oid)
            for other_key, group in after.items()
            if other_key != key
            for oid in group["order_ids"]
        }

        missing_protected = (
            protected_before - protected_after
        )

        verification = {
            "targeted": len(ids),
            "remaining": len(remaining),
            "absent": len(ids) - len(remaining),
            "other_orders_missing": len(missing_protected),
        }

    except Exception:
        return "uncertain", result, None

    if missing_protected:
        return "scope_warning", result, verification

    if remaining:
        return "incomplete", result, verification

    # Absence is not proof of cancellation: an order
    # may have filled independently.
    if not identity_valid or result is None:
        return "absent_unconfirmed", result, verification

    try:
        result_symbol = str(
            result.symbol or ""
        ).upper().replace("/", "")

        requested_symbol = str(
            live["symbol"]
        ).upper().replace("/", "")

        if (
            result_symbol != requested_symbol
            or str(result.side).upper() != live["side"]
        ):
            return "absent_unconfirmed", result, verification

        if (
            getattr(response, "success", False) is True
            and result.verified is True
            and result.partial is False
            and result.targeted_order_count == len(ids)
            and result.cancelled_order_count == len(ids)
            and result.confirmed_absent_count == len(ids)
            and result.remaining_target_count == 0
            and str(result.status).lower() in {
                "success", "verified", "complete", "completed"
            }
        ):
            return "verified", result, verification

    except Exception:
        pass

    return "absent_unconfirmed", result, verification


def spot_cancel_result(
    session, stored, outcome, result, verification
):
    group = stored["_web_spot_cancel_snapshot"]

    headings = {
        "verified": "Spot cancellation verified",
        "changed": "Cancellation scope changed — review again",
        "unavailable": "Cancellation unavailable — no submission",
        "wrong_type": "Wrong confirmation type",
        "uncertain": "Spot cancellation outcome uncertain",
        "incomplete": "Some targeted orders remain open",
        "absent_unconfirmed": "Targeted orders absent — cancellation unconfirmed",
        "scope_warning": "Other orders changed — check exchange state",
    }

    fields = [
        ("Exchange", stored["exchange"]),
        ("Account", stored["account"]),
        ("Instrument", stored["symbol"]),
        ("Side", stored["side"]),
        ("Targeted orders", group["count"]),
    ]

    if result is not None:
        fields.extend([
            (
                "Backend cancelled count",
                getattr(result, "cancelled_order_count", None),
            ),
            (
                "Backend status",
                getattr(result, "status", None),
            ),
        ])

    if verification is not None:
        fields.extend([
            (
                "Targeted orders absent",
                verification["absent"],
            ),
            (
                "Targeted orders still open",
                verification["remaining"],
            ),
            (
                "Other previously open orders now absent",
                verification["other_orders_missing"],
            ),
        ])

    return page(
        '<section class="panel">'
        + header(session)
        + '<h2>' + esc(headings[outcome]) + '</h2>'
        + '<dl>'
        + "".join(
            '<dt>' + esc(label) + '</dt>'
            '<dd>' + esc(
                str(value) if value is not None else "—"
            ) + '</dd>'
            for label, value in fields
        )
        + '</dl>'
        '<p class="notice">Orders may also disappear '
        'because of fills or independent exchange activity. '
        'Check order history before repeating cancellation. '
        'No automatic retry.</p>'
        + discovery_link(
            "/spot", "Holdings & Open Orders",
            **spot_order_selection(stored),
            operation="holdings_orders",
        )
        + discovery_link(
            "/spot", "Back to operations",
            **spot_order_selection(stored),
        )
        + '</section>'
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
            or (
                operation
                and path == "/spot"
                and operation not in {*SPOT_READ_OPERATIONS.values(), "new_order", "ladder", "cancel_orders"}
            )
            or (operation and (path == "/futures" and (operation not in
                {*(tuple(FUTURES_READ_OPERATIONS.values()) + tuple(FUTURES_MANAGEMENT_OPERATIONS.values()) + ('new_order',)), "new_order", "ladder"})))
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

    if path == "/futures":
        enabled_reads.update({
            label: action
            for label, action in FUTURES_MANAGEMENT_OPERATIONS.items()
            if label in operations
        })


    if path == "/spot":
        if (
            "Cancel Orders" in operations
            and spot_cancel_supported(desk, exchange)
        ):
            enabled_reads["Cancel Orders"] = "cancel_orders"

        if operation == "cancel_orders":
            if "Cancel Orders" not in enabled_reads:
                return render(
                    '<p class="error">Operation unavailable.</p>',
                    404,
                )

            try:
                content = spot_cancel_selection_page(
                    session, desk, selection
                )
            except Exception:
                return render(
                    "<h2>Cancellation scope unavailable</h2>",
                    502,
                )

            return render(
                navigation
                + discovery_link(
                    path, "Back to operations", **selection
                )
                + content
            )

        if (
            "Ladder" in operations
            and spot_ladder_supported(desk, exchange)
        ):
            enabled_reads["Ladder"] = "ladder"

        if operation == "ladder":
            if "Ladder" not in enabled_reads:
                return render(
                    '<p class="error">Operation unavailable.</p>',
                    404,
                )

            return render(
                navigation
                + discovery_link(
                    path, "Back to operations", **selection
                )
                + spot_ladder_selection(session, selection)
            )

        if (
            "New Order" in operations
            and spot_order_supported(desk, exchange)
        ):
            enabled_reads["New Order"] = "new_order"

        if operation == "new_order":
            if "New Order" not in enabled_reads:
                return render(
                    '<p class="error">Operation unavailable.</p>',
                    404,
                )

            return render(
                navigation
                + '<p>Account: ' + esc(account) + '</p>'
                + discovery_link(
                    path, "Back to operations", **selection
                )
                + spot_instrument_selection(session, selection)
            )

        enabled_reads.update({
            label: action
            for label, action in SPOT_READ_OPERATIONS.items()
            if label in operations
        })

        if operation:
            if operation not in enabled_reads.values():
                return render(
                    '<p class="error">Operation unavailable.</p>',
                    404,
                )

            status, content = spot_read_page(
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

    if operation in {"new_order", "ladder"}:
        label = "Ladder" if operation == "ladder" else "New Order"

        if label not in operations:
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
            + instrument_selection(session, selection, flow=operation)
        )

    if operation:
        if operation not in enabled_reads.values():
            return render(
                navigation
                + '<p class="error">Operation unavailable.</p>',
                404,
            )

        status, content = (futures_management_page if operation in FUTURES_MANAGEMENT_OPERATIONS.values() else futures_read_page)(
            desk, exchange, account, chain, operation
        )

        if (
            operation == "manage_positions"
            and exchange.lower() == "mt5"
            and status == 200
        ):
            try:
                content = mt5_position_controls(
                    session, desk, selection
                )
            except Exception:
                status = 502
                content = (
                    '<p>Unable to load complete position groups.</p>'
                )

        if (
            operation == "manage_positions"
            and exchange.lower() != "mt5"
            and status == 200
        ):
            try:
                content = non_mt5_position_controls(
                    session, desk, selection
                )
            except Exception:
                status = 502
                content = (
                    '<p>Unable to load manageable positions.</p>'
                )

        if (
            operation == "cancel_orders"
            and status == 200
            and "cancel_order_group" in caps
        ):
            try:
                content = cancellation_controls(
                    session, desk, selection
                )
            except Exception:
                status = 502
                content = (
                    '<p>Unable to load cancellable groups.</p>'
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

    if path == "/futures" and "Ladder" in operations:
        enabled_reads["Ladder"] = "ladder"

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
            'Trading actions require explicit confirmation.</p>'
            if path == "/futures" else
            '<p class="notice">Spot balance, holdings and open orders are read-only. '
            'Trading actions require explicit confirmation.</p>'
        )
    )


from plugins.backtest.web_jobs import WebBacktestJobs
from plugins.trade.web_ladder_jobs import WebLadderJobs, LadderBusy
from plugins.backtest import web_routes
from plugins.exchange import web_routes as exchange_web_routes


class WebTradeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32

    def __init__(self, address, config):
        self.config = config
        self.auth = AuthStore()
        self.backtest_jobs = WebBacktestJobs()
        self.ladder_jobs = WebLadderJobs()
        self.desks = {}
        self.desk_lock = threading.RLock()
        self.connection_slots = threading.BoundedSemaphore(32)
        super().__init__(address, WebTradeHandler)

    def desk(self, path):
        with self.desk_lock:
            if path not in self.desks:
                self.desks[path] = create_desk(path)

            return self.desks[path]

    def server_close(self):
        try:
            try:
                self.ladder_jobs.close()
            finally:
                self.backtest_jobs.close()
        finally:
            super().server_close()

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


def ladder_progress_page(session, snapshot):
    frame = snapshot.get("frame") or {}
    total = max(0, int(frame.get("total") or snapshot.get("total") or 0))
    placed = max(0, int(frame.get("placed") or 0))

    status = str(frame.get("status") or "submitting")

    label = (
        "Verifying ladder"
        if status == "verifying"
        else "Submitting ladder"
    )

    if snapshot.get("frame") is not None and total > 0:
        pct = min(100.0, placed * 100.0 / total)

        progress = (
            f'<progress max="100" value="{pct:.2f}"></progress>'
            f'<h2>{pct:.1f}%</h2>'
            f'<p>Acknowledged: {placed}/{total} orders</p>'
        )
    else:
        progress = (
            '<progress></progress>'
            '<p>Waiting for exchange progress...</p>'
        )

    omitted = int(frame.get("omitted") or 0)

    if omitted:
        progress += f'<p>Omitted orders: {omitted}</p>'

    if frame.get("confirmed_volume") is not None:
        progress += (
            '<p>Acknowledged volume: '
            + esc(frame["confirmed_volume"])
            + '</p>'
        )

    return page(
        header(session)
        + '<h2>' + esc(label) + '</h2>'
        + progress
        + '<p class="muted">This page refreshes automatically.</p>'
        + '<p>Do not resubmit the ladder. Closing this page '
          'does not cancel exchange execution.</p>'
    )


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

        cookie = (
            f"{COOKIE_NAME}={value}; Path=/; "
            f"Max-Age={max_age}; HttpOnly; SameSite=Strict"
        )
        if self.server.config.https:
            cookie += "; Secure"
        return cookie

    def _respond(
        self, status, content="", *,
        content_type="text/html; charset=utf-8",
        cookie=None, location=None,
        refresh=None, allow_images=False,
        download_name=None,
    ):
        body = (
            content if isinstance(content, bytes)
            else content.encode("utf-8")
        )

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
            "base-uri 'none'"
            + ("; img-src 'self'" if allow_images else ""),
        )

        if refresh is not None:
            self.send_header("Refresh", str(int(refresh)))

        if download_name is not None:
            if download_name not in {
                "report.txt", "buy.jpg", "sell.jpg"
            }:
                raise ValueError("Invalid download name")

            self.send_header(
                "Content-Disposition",
                'attachment; filename="' + download_name + '"',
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
            max_num_fields=11,
            errors="strict",
        )

        if any(len(items) != 1 for items in values.values()):
            raise ValueError("Duplicate form fields")

        return {key: items[0] for key, items in values.items()}

    def do_GET(self):
        if self.path.startswith("/ladder-progress/"):
            import re

            token = self._token()
            session = self.server.auth.get(token)

            if session is None or not session.authenticated:
                self._respond(403, page("<h2>Access denied</h2>"))
                return

            job_id = self.path[len("/ladder-progress/"):]

            if not re.fullmatch(r"[0-9a-f]{32}", job_id):
                self._respond(404, page("<h2>Ladder not found</h2>"))
                return

            snapshot = self.server.ladder_jobs.snapshot(token, job_id)

            if snapshot is None:
                self._respond(
                    404,
                    page(
                        "<h2>Ladder result unavailable</h2>"
                        "<p>Check exchange orders before retrying.</p>"
                    ),
                )
                return

            if snapshot["finished"]:
                result = snapshot["result"]

                if result is None:
                    self._respond(
                        502,
                        page(
                            "<h2>Ladder outcome uncertain</h2>"
                            "<p>Check exchange orders before retrying.</p>"
                        ),
                    )
                else:
                    status, body = result
                    self._respond(status, body)

                return

            self._respond(
                200,
                ladder_progress_page(session, snapshot),
                refresh=2,
            )
            return

        path = urlsplit(self.path).path

        if web_routes.handle_get(
            self, page=page, header=header
        ):
            return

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
            elif path == "/exchange":
                try:
                    status, content = exchange_web_routes.exchange_page(
                        session,
                        self.server.desk("/futures"),
                        urlsplit(self.path).query,
                        page=page,
                        header=header,
                    )
                except Exception:
                    status = 503
                    content = page(
                        '<section class="panel">'
                        + header(session)
                        + '<a href="/exchange">Exchange Aggregates</a>'
                        + '<p class="error">'
                          'Exchange report unavailable. '
                          'Please try again later.</p></section>'
                    )

                self._respond(status, content)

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

        from plugins.exchange import web_routes as exchange_routes

        if exchange_routes.handle_post(
            self,
            page=page,
            header=header,
            consume_order_preview=consume_order_preview,
            preview_ttl=ORDER_PREVIEW_TTL,
        ):
            return

        if web_routes.handle_post(
            self, page=page, header=header
        ):
            return

        if path not in {
            "/login", "/logout", "/futures/resolve",
            "/futures/leverage-preview",
            "/futures/leverage-confirm",
            "/futures/leverage-refresh",
            "/spot/resolve",
            "/spot/ladder-resolve",
            "/spot/ladder-preview",
            "/spot/ladder-confirm",
            "/spot/cancel-preview",
            "/spot/cancel-confirm",
            "/spot/order-preview",
            "/spot/order-confirm",
            "/spot/order-edit",
            "/futures/ladder-resolve",
            "/futures/ladder-preview",
            "/futures/ladder-confirm",
            "/futures/order-preview",
            "/futures/order-confirm",
            "/futures/order-edit", "/futures/cancel-preview", "/futures/cancel-confirm", "/futures/position-preview", "/futures/position-confirm",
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

        if path in {
            "/spot/order-preview",
            "/spot/order-confirm",
            "/spot/order-edit",
        }:
            auth = self.server.auth

            if path in {
                "/spot/order-confirm", "/spot/order-edit"
            }:
                if set(form) != {"csrf", "confirmation"}:
                    self._respond(
                        400, page("<h2>Invalid confirmation</h2>")
                    )
                    return

                status, session, stored = consume_order_preview(
                    auth, token, csrf, form["confirmation"]
                )

                if status != 200:
                    self._respond(
                        status,
                        page("<h2>Confirmation unavailable</h2>")
                    )
                    return

                if stored.get("operation") != "spot_new_order":
                    self._respond(
                        409, page("<h2>Wrong confirmation type</h2>")
                    )
                    return

                try:
                    desk = self.server.desk("/spot")

                    if path == "/spot/order-edit":
                        request = stored["_web_spot_request"]

                        body = spot_instrument_page(
                            session, desk,
                            spot_order_selection(request),
                            request["symbol"],
                        )

                        self._respond(200, body)
                        return

                    outcome, order = execute_confirmed_spot_order(
                        desk, stored
                    )

                    body = spot_order_result(
                        session, stored, outcome, order
                    )

                except Exception:
                    self._respond(
                        502,
                        page(
                            "<h2>Spot operation unavailable</h2>"
                            "<p>Check exchange state before retrying.</p>"
                        )
                    )
                    return

                status = (
                    409 if outcome == "changed"
                    else 422 if outcome == "unavailable"
                    else 502 if outcome == "uncertain"
                    else 200
                )

                self._respond(status, body)
                return

            session = auth.get(token)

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
                "csrf", "exchange", "account", "chain",
                "symbol", "side", "quantity", "price",
            }:
                self._respond(
                    400, page("<h2>Invalid request</h2>")
                )
                return

            with auth.lock:
                auth.order_previews.pop(token, None)

            try:
                request, preview = prepare_spot_order(
                    self.server.desk("/spot"), form
                )

                confirmation = secrets.token_urlsafe(32)

                body = spot_order_review(
                    session, request, preview, confirmation
                )

            except (ValueError, ArithmeticError):
                self._respond(
                    422,
                    page(
                        "<h2>Invalid spot order</h2>"
                        "<p>Check quantity, price, instrument "
                        "constraints and available balance.</p>"
                        '<a href="/spot">Trade Spot</a>'
                    )
                )
                return

            except Exception:
                self._respond(
                    502, page("<h2>Spot preview unavailable</h2>")
                )
                return

            with auth.lock:
                if auth.get(token) is not session:
                    self._respond(
                        403, page("<h2>Session expired</h2>")
                    )
                    return

                auth.order_previews[token] = (
                    confirmation,
                    auth.clock() + ORDER_PREVIEW_TTL,
                    {
                        "operation": "spot_new_order",
                        "_web_spot_request": request,
                        "_web_spot_preview": preview,
                    },
                )

            self._respond(200, body)
            return

        if path == "/spot/cancel-preview":
            auth = self.server.auth
            session = auth.get(token)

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
                "chain", "symbol", "side",
            }:
                self._respond(
                    400, page("<h2>Invalid request</h2>")
                )
                return

            with auth.lock:
                auth.order_previews.pop(token, None)

            try:
                stored = prepare_spot_cancellation(
                    self.server.desk("/spot"), form
                )

                spot_cancel_exact_ids(
                    stored["_web_spot_cancel_snapshot"]
                )

                confirmation = secrets.token_urlsafe(32)

                body = spot_cancel_review(
                    session, stored, confirmation
                )

            except (ValueError, ArithmeticError):
                self._respond(
                    422,
                    page(
                        "<h2>Cancellation scope unavailable</h2>"
                        "<p>Exact matching order IDs are required.</p>"
                        '<a href="/spot">Trade Spot</a>'
                    )
                )
                return

            except Exception:
                self._respond(
                    502,
                    page("<h2>Cancellation preview unavailable</h2>")
                )
                return

            with auth.lock:
                if auth.get(token) is not session:
                    self._respond(
                        403, page("<h2>Session expired</h2>")
                    )
                    return

                auth.order_previews[token] = (
                    confirmation,
                    auth.clock() + ORDER_PREVIEW_TTL,
                    stored,
                )

            self._respond(200, body)
            return

        if path == "/spot/cancel-confirm":
            if set(form) != {"csrf", "confirmation"}:
                self._respond(
                    400, page("<h2>Invalid confirmation</h2>")
                )
                return

            status, session, stored = consume_order_preview(
                self.server.auth,
                token,
                csrf,
                form["confirmation"],
            )

            if status != 200:
                self._respond(
                    status,
                    page("<h2>Confirmation unavailable</h2>")
                )
                return

            if stored.get("operation") != "spot_cancel_orders":
                self._respond(
                    409, page("<h2>Wrong confirmation type</h2>")
                )
                return

            try:
                outcome, result, verification = (
                    execute_confirmed_spot_cancellation(
                        self.server.desk("/spot"), stored
                    )
                )

                body = spot_cancel_result(
                    session, stored, outcome,
                    result, verification,
                )

            except Exception:
                self._respond(
                    502,
                    page(
                        "<h2>Cancellation outcome unavailable</h2>"
                        "<p>Check exchange state before retrying.</p>"
                    )
                )
                return

            status = (
                409 if outcome == "changed"
                else 422 if outcome == "unavailable"
                else 502 if outcome == "uncertain"
                else 200
            )

            self._respond(status, body)
            return

        if path == "/spot/ladder-confirm":
            if set(form) != {"csrf", "confirmation"}:
                self._respond(
                    400, page("<h2>Invalid confirmation</h2>")
                )
                return

            status, session, stored = consume_order_preview(
                self.server.auth,
                token,
                csrf,
                form["confirmation"],
            )

            if status != 200:
                self._respond(
                    status,
                    page("<h2>Confirmation unavailable</h2>")
                )
                return

            if stored.get("operation") != "spot_ladder":
                self._respond(
                    409, page("<h2>Wrong confirmation type</h2>")
                )
                return

            def execute_job(progress):
                try:

                    outcome, result, execution_id = (
                        execute_confirmed_spot_ladder(
                            self.server.desk("/spot"),
                            stored,
                            on_progress=progress,
                        )
                    )

                    body = spot_ladder_result(
                        session, stored, outcome,
                        result, execution_id,
                    )

                except Exception:
                    return 502, page(
                        "<h2>Ladder outcome uncertain</h2>"
                        "<p>Check exchange orders before retrying.</p>"
                    )

                status = (
                    409 if outcome == "changed"
                    else 422 if outcome == "unavailable"
                    else 502 if outcome == "uncertain"
                    else 200
                )

                return status, body

            try:
                job_id = self.server.ladder_jobs.start(
                    token, 0, execute_job
                )
            except LadderBusy:
                self._respond(
                    409,
                    page(
                        "<h2>Ladder execution busy</h2>"
                        "<p>This confirmation did not start a new ladder.</p>"
                        "<p>Return to trading after the active job finishes.</p>"
                    ),
                )
                return
            except Exception:
                self._respond(
                    502,
                    page(
                        "<h2>Ladder startup unavailable</h2>"
                        "<p>Check exchange orders before retrying.</p>"
                    ),
                )
                return

            self._redirect("/ladder-progress/" + job_id)
            return

        if path == "/spot/ladder-preview":
            auth = self.server.auth
            session = auth.get(token)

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
                "csrf", "exchange", "account", "chain",
                "symbol", "side", "distribution",
                "start_price", "end_price",
                "total_amount", "order_count",
            }:
                self._respond(
                    400, page("<h2>Invalid request</h2>")
                )
                return

            with auth.lock:
                auth.order_previews.pop(token, None)

            try:
                request, preview = prepare_spot_ladder(
                    self.server.desk("/spot"), form
                )

                confirmation = secrets.token_urlsafe(32)

                body = spot_ladder_review(
                    session, request, preview, confirmation
                )

            except (ValueError, ArithmeticError):
                self._respond(
                    422,
                    page(
                        "<h2>Invalid spot ladder</h2>"
                        "<p>Check instrument, order count, "
                        "price range and available balance.</p>"
                        '<a href="/spot">Trade Spot</a>'
                    )
                )
                return

            except Exception:
                self._respond(
                    502, page("<h2>Spot planner unavailable</h2>")
                )
                return

            with auth.lock:
                if auth.get(token) is not session:
                    self._respond(
                        403, page("<h2>Session expired</h2>")
                    )
                    return

                auth.order_previews[token] = (
                    confirmation,
                    auth.clock() + ORDER_PREVIEW_TTL,
                    {
                        "operation": "spot_ladder",
                        "_web_spot_ladder_request": request,
                        "_web_spot_ladder_preview": preview,
                    },
                )

            self._respond(200, body)
            return

        if path in {"/spot/resolve", "/spot/ladder-resolve"}:
            auth = self.server.auth
            session = auth.get(token)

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
                "csrf", "exchange", "account", "chain", "symbol"
            }:
                self._respond(
                    400, page("<h2>Invalid request</h2>")
                )
                return

            with auth.lock:
                auth.order_previews.pop(token, None)

            selection = {
                key: form[key]
                for key in ("exchange", "account", "chain")
            }

            try:
                body = spot_instrument_page(
                    session,
                    self.server.desk("/spot"),
                    selection,
                    form["symbol"],
                    flow=(
                        "ladder" if path == "/spot/ladder-resolve"
                        else "new_order"
                    ),
                )
            except ValueError:
                self._respond(
                    422,
                    page(
                        "<h2>Spot instrument unavailable</h2>"
                        '<a href="/spot">Select another pair</a>'
                    ),
                )
                return
            except Exception:
                self._respond(
                    502, page("<h2>Spot resolution unavailable</h2>")
                )
                return

            self._respond(200, body)
            return




        if path in {
            "/futures/position-preview",
            "/futures/position-confirm",
        }:
            auth = self.server.auth

            if path == "/futures/position-confirm":
                if set(form) != {"csrf", "confirmation"}:
                    self._respond(
                        400, page("<h2>Invalid request</h2>")
                    )
                    return

                status, session, request = consume_order_preview(
                    auth, token, csrf, form["confirmation"]
                )

                if status != 200:
                    self._respond(
                        status,
                        page("<h2>Confirmation unavailable</h2>")
                    )
                    return

                if (
                    request.get("operation") not in POSITION_ACTIONS
                    or not request.get("exchange")
                ):
                    self._respond(
                        409, page("<h2>Wrong confirmation type</h2>")
                    )
                    return

                try:
                    body = position_action_result_page(
                        session,
                        self.server.desk("/futures"),
                        request,
                    )
                except Exception:
                    self._respond(
                        502,
                        page("<h2>Position outcome uncertain</h2>")
                    )
                    return

                self._respond(200, body)
                return

            session = auth.get(token)

            if (
                session is None
                or not session.authenticated
                or not hmac.compare_digest(
                    session.csrf.encode("utf-8"),
                    csrf.encode("utf-8"),
                )
            ):
                self._respond(
                    403, page("<h2>Access denied</h2>")
                )
                return

            with auth.lock:
                auth.order_previews.pop(token, None)

            if set(form) != {
                "csrf", "exchange", "account", "chain",
                "symbol", "side", "action", "price",
            }:
                self._respond(
                    400, page("<h2>Invalid request</h2>")
                )
                return

            try:
                request = prepare_position_action(
                    self.server.desk("/futures"), form
                )
            except ValueError:
                self._respond(
                    422, page("<h2>Invalid position action</h2>")
                )
                return
            except Exception:
                self._respond(
                    502, page("<h2>Unable to review positions</h2>")
                )
                return

            confirmation = secrets.token_urlsafe(32)

            with auth.lock:
                if auth.get(token) is not session:
                    self._respond(
                        403, page("<h2>Access denied</h2>")
                    )
                    return

                auth.order_previews[token] = (
                    confirmation,
                    auth.clock() + ORDER_PREVIEW_TTL,
                    dict(request),
                )

            self._respond(
                200,
                position_action_review(
                    session, request, confirmation
                ),
            )
            return

        if path in {
            "/futures/cancel-preview",
            "/futures/cancel-confirm",
        }:
            auth = self.server.auth

            if path == "/futures/cancel-confirm":
                if set(form) != {"csrf", "confirmation"}:
                    self._respond(400, page("<h2>Invalid request</h2>"))
                    return

                status, session, request = consume_order_preview(
                    auth, token, csrf, form["confirmation"]
                )

                if status != 200:
                    self._respond(
                        status, page("<h2>Confirmation unavailable</h2>")
                    )
                    return

                if request.get("operation") != "cancel_order_group":
                    self._respond(409, page("<h2>Wrong confirmation type</h2>"))
                    return

                try:
                    desk = self.server.desk("/futures")
                    body = cancellation_result_page(
                        session, desk, request
                    )
                except Exception:
                    self._respond(
                        502, page("<h2>Cancellation outcome uncertain</h2>")
                    )
                    return

                self._respond(200, body)
                return

            session = auth.get(token)

            if (
                session is None
                or not session.authenticated
                or not hmac.compare_digest(
                    session.csrf.encode("utf-8"),
                    csrf.encode("utf-8"),
                )
            ):
                self._respond(403, page("<h2>Access denied</h2>"))
                return

            with auth.lock:
                auth.order_previews.pop(token, None)

            if set(form) != {
                "csrf", "exchange", "account", "chain",
                "symbol", "side", "order_type",
            }:
                self._respond(400, page("<h2>Invalid request</h2>"))
                return

            try:
                request, count = prepare_group_cancellation(
                    self.server.desk("/futures"), form
                )
            except ValueError:
                self._respond(422, page("<h2>Group unavailable</h2>"))
                return
            except Exception:
                self._respond(502, page("<h2>Unable to review cancellation</h2>"))
                return

            confirmation = secrets.token_urlsafe(32)

            with auth.lock:
                if auth.get(token) is not session:
                    self._respond(403, page("<h2>Access denied</h2>"))
                    return

                auth.order_previews[token] = (
                    confirmation,
                    auth.clock() + ORDER_PREVIEW_TTL,
                    dict(request),
                )

            self._respond(
                200,
                cancellation_review(
                    session, request, count, confirmation
                ),
            )
            return

        if path == "/futures/order-edit":
            if set(form) != {"csrf", "confirmation"}:
                self._respond(
                    400, page("<h2>Invalid request</h2>")
                )
                return

            status, session, request = consume_order_preview(
                self.server.auth,
                token,
                csrf,
                form["confirmation"],
            )

            if status != 200:
                self._respond(
                    status,
                    page("<h2>Order preview unavailable</h2>"),
                )
                return

            if request.get("operation") != "new_order":
                self._respond(
                    409, page("<h2>Wrong confirmation type</h2>")
                )
                return

            selection = {
                "exchange": request["exchange"],
                "account": request["account"],
                "chain": request.get("chain", ""),
            }

            try:
                status, body = instrument_resolution_page(
                    session,
                    self.server.desk("/futures"),
                    selection,
                    request["symbol"],
                )
            except Exception:
                status = 502
                body = page("<h2>Instrument unavailable</h2>")

            self._respond(status, body)
            return

        if path == "/futures/order-confirm":
            if set(form) != {"csrf", "confirmation"}:
                self._respond(
                    400, page("<h2>Invalid confirmation</h2>")
                )
                return

            status, session, request = consume_order_preview(
                self.server.auth,
                token,
                csrf,
                form["confirmation"],
            )

            if status != 200:
                self._respond(
                    status,
                    page(
                        '<h2>Confirmation unavailable</h2>'
                        '<p>The confirmation is invalid, expired '
                        'or already used.</p>'
                        '<a href="/futures">Trade Futures</a>'
                    ),
                )
                return

            if request.get("operation") != "new_order":
                self._respond(
                    409, page("<h2>Wrong confirmation type</h2>")
                )
                return

            if request.get("operation") != "new_order":
                self._respond(
                    409, page("<h2>Wrong confirmation type</h2>")
                )
                return

            try:
                desk = self.server.desk("/futures")
                outcome, order = execute_confirmed_futures_order(
                    desk, request
                )
            except Exception:
                outcome, order = "uncertain", None

            self._respond(
                200 if outcome != "uncertain" else 502,
                futures_order_result_page(
                    session, request, outcome, order
                ),
            )
            return



        if path == "/futures/ladder-confirm":
            if set(form) != {"csrf", "confirmation"}:
                self._respond(
                    400, page("<h2>Invalid confirmation</h2>")
                )
                return

            status, session, request = consume_order_preview(
                self.server.auth,
                token,
                csrf,
                form["confirmation"],
            )

            if status != 200:
                self._respond(
                    status,
                    page("<h2>Confirmation unavailable</h2>")
                )
                return

            if request.get("operation") != "ladder":
                self._respond(
                    409, page("<h2>Wrong confirmation type</h2>")
                )
                return

            def execute_job(progress):
                try:

                    outcome, response = execute_confirmed_futures_ladder(
                        self.server.desk("/futures"),
                        request,
                        on_progress=progress,
                    )

                    body = futures_ladder_result_page(
                        session, request, outcome, response
                    )

                except Exception:
                    return 502, page(
                        "<h2>Ladder outcome uncertain</h2>"
                        "<p>Check exchange orders before retrying.</p>"
                    )

                status = (
                    409 if outcome == "changed"
                    else 422 if outcome == "unavailable"
                    else 502 if outcome == "uncertain"
                    else 200
                )

                return status, body

            try:
                job_id = self.server.ladder_jobs.start(
                    token, 0, execute_job
                )
            except LadderBusy:
                self._respond(
                    409,
                    page(
                        "<h2>Ladder execution busy</h2>"
                        "<p>This confirmation did not start a new ladder.</p>"
                        "<p>Return to trading after the active job finishes.</p>"
                    ),
                )
                return
            except Exception:
                self._respond(
                    502,
                    page(
                        "<h2>Ladder startup unavailable</h2>"
                        "<p>Check exchange orders before retrying.</p>"
                    ),
                )
                return

            self._redirect("/ladder-progress/" + job_id)
            return

        if path == "/futures/ladder-preview":
            auth = self.server.auth
            session = auth.get(token)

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

            with auth.lock:
                auth.order_previews.pop(token, None)

            if set(form) != {
                "csrf", "exchange", "account", "chain",
                "symbol", "side", "start_price",
                "end_price", "total_volume",
                "order_count", "distribution",
            }:
                self._respond(
                    400, page("<h2>Invalid request</h2>")
                )
                return

            try:
                request, preview = prepare_futures_ladder(
                    self.server.desk("/futures"), form
                )

                confirmation = None

                if ladder_confirmation_allowed(request, preview):
                    confirmation = secrets.token_urlsafe(32)

                body = futures_ladder_review(
                    session, request, preview, confirmation
                )

            except (ValueError, ArithmeticError):
                self._respond(
                    422,
                    page(
                        "<h2>Invalid ladder details</h2>"
                        "<p>Check prices, volume, order count "
                        "and instrument constraints.</p>"
                        '<a href="/futures">Trade Futures</a>'
                    ),
                )
                return

            except Exception:
                self._respond(
                    502, page("<h2>Ladder preview unavailable</h2>")
                )
                return

            with auth.lock:
                if auth.get(token) is not session:
                    self._respond(
                        403, page("<h2>Session expired</h2>")
                    )
                    return

                if confirmation:
                    stored = dict(request)
                    stored["_web_ladder_preview"] = preview

                    auth.order_previews[token] = (
                        confirmation,
                        auth.clock() + ORDER_PREVIEW_TTL,
                        stored,
                    )

            self._respond(200, body)
            return

        if path == "/futures/order-preview":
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
                "csrf", "exchange", "account", "chain",
                "symbol", "side", "order_type",
                "volume", "price",
            }:
                self._respond(
                    400, page("<h2>Invalid request</h2>")
                )
                return

            with self.server.auth.lock:
                self.server.auth.order_previews.pop(token, None)

            try:
                request = prepare_futures_order(
                    self.server.desk("/futures"), form
                )
            except ValueError:
                self._respond(
                    422,
                    page(
                        '<h2>Invalid order details</h2>'
                        '<p>Check instrument, type, '
                        'volume and price.</p>'
                        '<a href="/futures">Trade Futures</a>'
                    ),
                )
                return
            except Exception:
                self._respond(
                    502,
                    page("<h2>Order preparation unavailable</h2>")
                )
                return

            with self.server.auth.lock:
                current = self.server.auth.get(token)

                if current is not session:
                    self._respond(
                        403, page("<h2>Session expired</h2>")
                    )
                    return

                confirmation = secrets.token_urlsafe(32)

                self.server.auth.order_previews[token] = (
                    confirmation,
                    self.server.auth.clock() + ORDER_PREVIEW_TTL,
                    dict(request),
                )

            self._respond(
                200, order_preview_page(
                    session, request, confirmation
                )
            )
            return

        if path in {
            "/futures/leverage-preview",
            "/futures/leverage-confirm",
            "/futures/leverage-refresh",
        }:
            auth = self.server.auth
            session = auth.get(token)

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

            if path == "/futures/leverage-confirm":
                if set(form) != {"csrf", "confirmation"}:
                    self._respond(
                        400, page("<h2>Invalid confirmation</h2>")
                    )
                    return

                status, session, stored = consume_order_preview(
                    auth, token, csrf, form["confirmation"]
                )

                if status != 200:
                    self._respond(
                        status,
                        page("<h2>Confirmation unavailable</h2>")
                    )
                    return

                if stored.get("operation") != "set_leverage":
                    self._respond(
                        409, page("<h2>Wrong confirmation type</h2>")
                    )
                    return

                outcome, actual = execute_confirmed_futures_leverage(
                    self.server.desk("/futures"), stored
                )

                self._respond(
                    200 if outcome in {"verified", "unchanged"}
                    else 409,
                    futures_leverage_result_page(
                        session, stored, outcome, actual
                    ),
                )
                return

            expected = {
                "csrf", "exchange", "account",
                "chain", "symbol", "flow",
            }

            if path == "/futures/leverage-preview":
                expected.add("leverage")

            if (
                set(form) != expected
                or form["flow"] not in {"new_order", "ladder"}
            ):
                self._respond(
                    400, page("<h2>Invalid request</h2>")
                )
                return

            with auth.lock:
                auth.order_previews.pop(token, None)

            desk = self.server.desk("/futures")

            if path == "/futures/leverage-refresh":
                selection = {
                    key: form[key]
                    for key in ("exchange", "account", "chain")
                }

                status, content = instrument_resolution_page(
                    session, desk, selection,
                    form["symbol"], flow=form["flow"]
                )

                self._respond(status, content)
                return

            try:
                stored = prepare_futures_leverage(desk, form)
            except ValueError:
                self._respond(
                    422, page("<h2>Invalid leverage request</h2>")
                )
                return
            except Exception:
                self._respond(
                    502, page("<h2>Leverage unavailable</h2>")
                )
                return

            with auth.lock:
                if auth.get(token) is not session:
                    self._respond(
                        403, page("<h2>Session expired</h2>")
                    )
                    return

                confirmation = secrets.token_urlsafe(32)

                auth.order_previews[token] = (
                    confirmation,
                    auth.clock() + ORDER_PREVIEW_TTL,
                    dict(stored),
                )

            self._respond(
                200,
                futures_leverage_preview_page(
                    session, stored, confirmation
                ),
            )
            return

        if path in {
            "/futures/resolve",
            "/futures/ladder-resolve",
        }:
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

            with self.server.auth.lock:
                self.server.auth.order_previews.pop(token, None)

            status, content = instrument_resolution_page(
                session,
                self.server.desk("/futures"),
                selection,
                form["symbol"],
                flow=(
                    "ladder"
                    if path == "/futures/ladder-resolve"
                    else "new_order"
                ),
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



class HTTPSWebTradeServer(WebTradeServer):
    """Native TLS transport for the existing WebTrade backend."""

    def __init__(self, address, config, *args, **kwargs):
        self._tls_context = config.tls_context()
        self._connection_slots = threading.BoundedSemaphore(32)
        super().__init__(address, config, *args, **kwargs)

        self._renewal_stop = threading.Event()
        self._renewal_thread = None

        if config.certbot and config.public_ip:
            self._renewal_thread = threading.Thread(
                target=self._certificate_renewal_loop,
                name="webtrade-certificate-renewal",
                daemon=True,
            )
            self._renewal_thread.start()

    def _certificate_renewal_loop(self):
        logger = logging.getLogger("webtrade.https")
        config = self.config

        while not self._renewal_stop.is_set():
            delay = 6 * 60 * 60

            try:
                renew_certificate(
                    config.certbot,
                    config.public_ip,
                )

                # Load a new context before replacing the old one.
                # Existing TLS connections retain their old context.
                new_context = config.tls_context()
                self._tls_context = new_context

                logger.info("WebTrade TLS context refreshed")

            except Exception as exc:
                logger.warning(
                    "Certificate renewal unavailable (%s); "
                    "retaining existing HTTPS context; "
                    "retrying in 30 minutes",
                    type(exc).__name__,
                )
                delay = 30 * 60

            self._renewal_stop.wait(delay)

    def server_close(self):
        if hasattr(self, "_renewal_stop"):
            self._renewal_stop.set()

        super().server_close()

    def process_request(self, request, client_address):
        if not self._connection_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return

        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connection_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        connection = request
        try:
            request.settimeout(10)
            connection = self._tls_context.wrap_socket(
                request,
                server_side=True,
            )
            connection.settimeout(30)
            super().process_request_thread(
                connection, client_address
            )
        except (ssl.SSLError, OSError):
            self.shutdown_request(connection)
        finally:
            self._connection_slots.release()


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
        config.tls_context()
    except (ValueError, OSError) as exc:
        parser.exit(2, f"WebTrade configuration error: {exc}\n")

    if args.check_config:
        print("WebTrade configuration valid")
        print(f"Bind address: {config.host}:{config.port}")
        print("Transport: HTTPS" if config.https else "Transport: HTTP")
        return

    try:
        server_class = (
            HTTPSWebTradeServer if config.https
            else WebTradeServer
        )
        with server_class(
            (config.host, config.port), config
        ) as server:
            print(
                f"WebTrade listening on "
                f"{config.host}:{config.port}",
                flush=True,
            )
            if config.https:
                print("Native HTTPS enabled.", flush=True)
            else:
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
