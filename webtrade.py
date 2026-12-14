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
                        + esc(native)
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

        if len(rows) != 1:
            content += (
                '<p>Ambiguous position identity. '
                'Management is unavailable for this selection.</p>'
                '</div>'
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

    if len(rows) != 1:
        raise ValueError("Position unavailable or ambiguous")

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
        request["price"] = positive_order_decimal(form["price"])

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
        len(rows) != 1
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

            if (
                not preview.get("is_mt5")
                or not all(
                    n.is_finite()
                    for n in (contract, native, step, requested)
                )
                or min(contract, native, step, requested) <= 0
                or native * contract != requested
                or native % step != 0
            ):
                return False

        except (KeyError, ValueError, ArithmeticError):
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

    return (
        '<p class="notice">Confirmation submits real limit orders. '
        'The displayed child allocation is estimated; '
        'the exchange agent determines final executable quantities '
        'and prices. Orders may fill immediately.</p>'
        '<form method="post" action="/futures/ladder-confirm">'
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


def execute_confirmed_futures_ladder(desk, stored):
    import uuid

    if stored.get("operation") != "ladder":
        return "wrong_type", None

    previous_preview = stored.get("_web_ladder_preview")

    if not isinstance(previous_preview, dict):
        return "unavailable", None

    if not ladder_confirmation_allowed(stored, previous_preview):
        return "unavailable", None

    # Re-resolve the instrument and recalculate the preview.
    # No write is performed if the reviewed plan has changed.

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

        if not ladder_confirmation_allowed(request, current_preview):
            return "unavailable", None

    except Exception:
        return "unavailable", None

    # Use exactly the existing Telegram ladder request contract.
    # No preview data or browser-only fields reach the agent.

    live = dict(request)

    if live["exchange"].lower() == "mt5":
        live["total_volume_underlying"] = request["total_volume"]
        live["total_volume"] = current_preview["native_volume"]
        live["size_increment"] = current_preview["native_volume_step"]
        live["contract_size"] = current_preview["contract_size"]
        live["volume_unit"] = current_preview["volume_unit"]

    live["execution_id"] = uuid.uuid4().hex
    live["dry_run"] = False

    try:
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
                "Submitted volume (lots)"
                if request.get("exchange", "").lower() == "mt5"
                else "Submitted volume",
                "submitted_volume",
            ),
            ("Backend verified", "verified"),
        ):
            fields.append((
                label,
                getattr(result, attribute, None),
            ))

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
                {*(tuple(FUTURES_READ_OPERATIONS.values()) + tuple(FUTURES_MANAGEMENT_OPERATIONS.values()) + ('new_order',)), "new_order", "ladder"})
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
            max_num_fields=11,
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
            "/login", "/logout", "/futures/resolve",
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

            try:
                outcome, response = execute_confirmed_futures_ladder(
                    self.server.desk("/futures"),
                    request,
                )

                body = futures_ladder_result_page(
                    session, request, outcome, response
                )

            except Exception:
                self._respond(
                    502,
                    page(
                        "<h2>Ladder outcome uncertain</h2>"
                        "<p>Check orders and fills before retrying.</p>"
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
