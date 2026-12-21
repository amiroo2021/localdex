"""WebTrade presentation for the shared exchange aggregates engine."""

import hmac
import json
import secrets
from html import escape
from urllib.parse import parse_qs, urlencode

from plugins.exchange import exchange_aggregates as engine


def esc(value):
    return escape(str(value), quote=True)


def exchange_link(exchange, operation):
    return "/exchange?" + urlencode({
        "exchange": exchange,
        "operation": operation,
    })


def exchange_page(session, desk, query, *, page, header):
    """Render exchange-wide reports without duplicating aggregation."""

    def render(body):
        return page(
            '<section class="panel">'
            + header(session)
            + '<p><a href="/">Home</a> | '
              '<a href="/exchange">Exchange Aggregates</a></p>'
            + '<h2>Exchange Aggregates</h2>'
            + body
            + '</section>'
        )

    params = parse_qs(query, keep_blank_values=True)

    if (
        set(params) - {"exchange", "operation"}
        or any(len(values) != 1 for values in params.values())
    ):
        return 400, render(
            '<p class="error">Invalid selection.</p>'
        )

    exchange = params.get("exchange", [""])[0]
    operation = params.get("operation", [""])[0]

    exchanges = engine.discover_exchanges(desk)

    if not exchange:
        if operation:
            return 400, render(
                '<p class="error">Select an exchange first.</p>'
            )

        if not exchanges:
            return 200, render(
                '<p>No configured exchanges available.</p>'
            )

        links = "".join(
            '<p><a href="'
            + esc("/exchange?" + urlencode({"exchange": name}))
            + '">'
            + esc(name.upper())
            + '</a></p>'
            for name in exchanges
        )

        return 200, render(
            '<p>Select an exchange to aggregate all its accounts.</p>'
            + links
        )

    if exchange not in exchanges:
        return 404, render(
            '<p class="error">Exchange unavailable.</p>'
        )

    if operation not in {"", "balance", "positions_orders", "manage", "cancel"}:
        return 400, render(
            '<p class="error">Invalid operation.</p>'
        )

    accounts = engine.discover_accounts(desk, exchange)

    if not accounts:
        return 200, render(
            '<h3>' + esc(exchange.upper()) + '</h3>'
            '<p>No configured accounts available.</p>'
        )

    account_labels = ", ".join(
        engine.account_name(account)
        for account in accounts
    )

    navigation = (
        '<h3>' + esc(exchange.upper()) + '</h3>'
        '<p><strong>Accounts:</strong> '
        + esc(account_labels)
        + '</p>'
        '<p><a href="'
        + esc(exchange_link(exchange, "balance"))
        + '">Balances</a></p>'
        '<p><a href="'
        + esc(exchange_link(exchange, "positions_orders"))
        + '">Open Positions &amp; Orders</a></p>'
        '<p><a href="'
        + esc(exchange_link(exchange, "manage"))
        + '">Positions Management</a></p>'
        '<p><a href="'
        + esc(exchange_link(exchange, "cancel"))
        + '">Cancel Pending Orders</a></p>'
    )

    if not operation:
        return 200, render(navigation)

    if operation in {"manage", "cancel"}:
        snapshot = engine.collect_positions_orders(
            desk, exchange, accounts
        )

        return 200, render(
            navigation
            + management_controls(
                session, desk, snapshot, operation
            )
        )

    if operation == "balance":
        totals, rows, failures = engine.collect_balances(
            desk, exchange, accounts
        )

        report = engine.render_balances(
            exchange, accounts, totals, rows, failures
        )

    else:
        snapshot = engine.collect_positions_orders(
            desk, exchange, accounts
        )

        report = engine.render_positions_orders(snapshot)

    body = (
        navigation
        + '<p><a href="'
        + esc(exchange_link(exchange, operation))
        + '">Refresh</a></p>'
        + '<pre style="white-space:pre-wrap;'
          'overflow-wrap:anywhere;font-family:inherit">'
        + esc(report)
        + '</pre>'
    )

    return 200, render(body)


POSITION_ACTIONS = {
    "set_tp": "Set TP",
    "set_sl": "Set SL",
    "close_position": "Close Positions",
}

AGGREGATE_CONFIRMATION = "exchange_aggregate_management"


def hidden(name, value):
    return (
        '<input type="hidden" name="'
        + esc(name)
        + '" value="'
        + esc(value)
        + '">'
    )


def report_html(report):
    return (
        '<pre style="white-space:pre-wrap;'
        'overflow-wrap:anywhere;font-family:inherit">'
        + esc(report)
        + '</pre>'
    )


def management_form(
    session, exchange, identity, operation, label
):
    body = (
        '<form method="post" action="/exchange/preview">'
        + hidden("csrf", session.csrf)
        + hidden("exchange", exchange)
        + hidden("identity", json.dumps(identity))
        + hidden("action", operation)
    )

    if operation in {"set_tp", "set_sl"}:
        body += (
            '<label>Price (0 to remove) '
            '<input name="price" type="text" '
            'inputmode="decimal" maxlength="40" '
            'required></label> '
        )
    else:
        body += hidden("price", "")

    return (
        body
        + '<button type="submit">'
        + esc(label)
        + '</button></form>'
    )


def management_controls(
    session, desk, snapshot, operation
):
    exchange = snapshot.exchange
    capabilities = set(desk.capabilities(exchange))
    sections = []

    if operation == "manage":
        sections.append("<h3>Positions Management</h3>")

        if snapshot.position_failures:
            sections.append(
                '<p class="error">'
                'Position coverage incomplete. '
                'Management disabled.</p>'
            )

        if not snapshot.positions:
            sections.append("<p>No reported positions.</p>")

        for group in snapshot.positions:
            body = report_html(
                engine.render_position_detail(
                    snapshot, group
                )
            )

            try:
                engine.validate_group(snapshot, group)
            except ValueError as exc:
                body += (
                    '<p class="error">'
                    + esc(exc)
                    + '</p>'
                )
            else:
                for action, label in POSITION_ACTIONS.items():
                    if action in capabilities:
                        body += management_form(
                            session,
                            exchange,
                            engine.position_key(group),
                            action,
                            label,
                        )

            sections.append(
                '<section class="panel">'
                + body
                + '</section>'
            )

    else:
        sections.append("<h3>Cancel Pending Orders</h3>")

        if snapshot.order_failures:
            sections.append(
                '<p class="error">'
                'Order coverage incomplete. '
                'Cancellation disabled.</p>'
            )

        if not snapshot.orders:
            sections.append("<p>No reported orders.</p>")

        for group in snapshot.orders:
            body = (
                '<h4>'
                + esc(engine.order_group_label(
                    group, len(snapshot.accounts)
                ))
                + '</h4>'
            )

            if (
                "cancel_order_group" in capabilities
                and engine.cancellation_scope_safe(
                    snapshot, group
                )
            ):
                body += management_form(
                    session,
                    exchange,
                    engine.group_identity(group),
                    "cancel_order_group",
                    "Review Cancellation",
                )
            else:
                body += (
                    '<p>Aggregate cancellation unavailable '
                    'for this group.</p>'
                )

            sections.append(
                '<section class="panel">'
                + body
                + '</section>'
            )

    return "".join(sections)


def prepare_management(desk, form):
    expected = {
        "csrf", "exchange", "identity",
        "action", "price",
    }

    if set(form) != expected:
        raise ValueError("Invalid management request.")

    exchange = form["exchange"]
    action = form["action"]

    if exchange not in engine.discover_exchanges(desk):
        raise ValueError("Exchange unavailable.")

    if action not in (
        set(POSITION_ACTIONS) | {"cancel_order_group"}
    ):
        raise ValueError("Unsupported management action.")

    if action not in desk.capabilities(exchange):
        raise ValueError("Operation unavailable.")

    if len(form["identity"]) > 1024:
        raise ValueError("Invalid group identity.")

    identity = json.loads(form["identity"])

    if not isinstance(identity, list):
        raise ValueError("Invalid group identity.")

    accounts = engine.discover_accounts(desk, exchange)

    if not accounts:
        raise ValueError("No configured accounts.")

    snapshot = engine.collect_positions_orders(
        desk, exchange, accounts
    )

    price = None

    if action == "cancel_order_group":
        if form["price"]:
            raise ValueError("Unexpected price.")

        matches = [
            group for group in snapshot.orders
            if list(engine.group_identity(group)) == identity
        ]

        if len(matches) != 1:
            raise ValueError("Order group unavailable.")

        group = matches[0]

        if not engine.cancellation_scope_safe(
            snapshot, group
        ):
            raise ValueError(
                "Cancellation scope incomplete or ambiguous."
            )

        fingerprint = engine.cancellation_fingerprint(group)

        review = engine.render_cancel_confirmation(
            snapshot, group
        )

        review += (
            "\n\nCancel matching live pending orders "
            "on the listed accounts?"
        )

    else:
        matches = [
            group for group in snapshot.positions
            if list(engine.position_key(group)) == identity
        ]

        if len(matches) != 1:
            raise ValueError("Position group unavailable.")

        group = matches[0]

        engine.validate_group(snapshot, group)

        fingerprint = engine.position_fingerprint(group)

        review = engine.render_position_detail(
            snapshot, group
        )

        if action == "close_position":
            if form["price"]:
                raise ValueError("Unexpected price.")

            review += (
                "\n\nClose 100% of each listed position?"
            )

        else:
            raw = form["price"].strip()

            if len(raw) > 40:
                raise ValueError("Price is too long.")

            price = engine.parse_position_price(raw)

            if price != 0 and not -15 <= price.adjusted() <= 15:
                raise ValueError(
                    "Price outside supported range."
                )

            if price == 0:
                leg = "TP" if action == "set_tp" else "SL"
                review += (
                    f"\n\nRemove {leg}"
                    f"\nNew {leg}: -"
                    f"\nRemove {leg} from every listed account?"
                )
            else:
                review += (
                    f"\n\n{POSITION_ACTIONS[action]}: {price}"
                    "\nApply this absolute price to every "
                    "listed account?"
                )

    return {
        "operation": AGGREGATE_CONFIRMATION,
        "exchange": exchange,
        "accounts": list(accounts),
        "selected": group,
        "fingerprint": fingerprint,
        "action": action,
        "price": price,
        "review": review,
    }


def execute_management(desk, stored):
    if stored.get("operation") != AGGREGATE_CONFIRMATION:
        raise ValueError("Wrong confirmation type.")

    if stored["action"] == "cancel_order_group":
        return engine.execute_group_cancellation(
            desk,
            stored["exchange"],
            stored["accounts"],
            stored["selected"],
            stored["fingerprint"],
        )

    return engine.execute_position_operation(
        desk,
        stored["exchange"],
        stored["accounts"],
        stored["selected"],
        stored["fingerprint"],
        stored["action"],
        stored["price"],
    )


def management_page(
    session, exchange, body, *, page, header
):
    return page(
        '<section class="panel">'
        + header(session)
        + '<p><a href="/">Home</a> | '
        '<a href="/exchange">Exchange Aggregates</a></p>'
        + '<h2>Exchange Aggregates</h2>'
        + body
        + '<p><a href="'
        + esc(exchange_link(exchange, "manage"))
        + '">Refresh Positions</a> | <a href="'
        + esc(exchange_link(exchange, "cancel"))
        + '">Refresh Orders</a></p>'
        + '</section>'
    )


def handle_post(
    handler, *, page, header,
    consume_order_preview, preview_ttl
):
    from urllib.parse import urlsplit

    path = urlsplit(handler.path).path

    if path not in {
        "/exchange/preview",
        "/exchange/confirm",
    }:
        return False

    def respond(status, body):
        handler._respond(status, body)
        return True

    if urlsplit(handler.path).query:
        return respond(
            400, page("<h2>Invalid request</h2>")
        )

    try:
        form = handler._form()
    except (ValueError, UnicodeError, OSError):
        return respond(
            400, page("<h2>Invalid request</h2>")
        )

    auth = handler.server.auth
    token = handler._token()
    session = auth.get(token)
    csrf = form.get("csrf", "")

    if (
        session is None
        or not session.authenticated
        or not hmac.compare_digest(
            csrf.encode("utf-8"),
            session.csrf.encode("utf-8"),
        )
    ):
        return respond(
            403, page("<h2>Access denied</h2>")
        )

    if path == "/exchange/confirm":
        if set(form) != {"csrf", "confirmation"}:
            return respond(
                400, page("<h2>Invalid confirmation</h2>")
            )

        status, session, stored = consume_order_preview(
            auth, token, csrf, form["confirmation"]
        )

        if status != 200:
            return respond(
                status,
                page("<h2>Confirmation unavailable</h2>"),
            )

        if stored.get("operation") != AGGREGATE_CONFIRMATION:
            return respond(
                409, page("<h2>Wrong confirmation type</h2>")
            )

        try:
            result = execute_management(
                handler.server.desk("/futures"),
                stored,
            )

            body = management_page(
                session,
                stored["exchange"],
                "<h3>Management Result</h3>"
                + report_html(result),
                page=page,
                header=header,
            )

        except Exception:
            return respond(
                502,
                page(
                    "<h2>Operation outcome uncertain</h2>"
                    "<p>Refresh exchange state before "
                    "retrying.</p>"
                ),
            )

        return respond(200, body)

    with auth.lock:
        auth.order_previews.pop(token, None)

    try:
        stored = prepare_management(
            handler.server.desk("/futures"),
            form,
        )

        confirmation = secrets.token_urlsafe(32)

        body = management_page(
            session,
            stored["exchange"],
            "<h3>Confirm Live Operation</h3>"
            + report_html(stored["review"])
            + '<form method="post" '
              'action="/exchange/confirm">'
            + hidden("csrf", session.csrf)
            + hidden("confirmation", confirmation)
            + '<button type="submit">'
              'Confirm Live Operation'
              '</button></form>',
            page=page,
            header=header,
        )

    except (ValueError, ArithmeticError) as exc:
        return respond(
            422,
            page(
                "<h2>Management unavailable</h2><p>"
                + esc(exc)
                + '</p><a href="/exchange">Back</a>'
            ),
        )

    except Exception:
        return respond(
            502, page("<h2>Preview unavailable</h2>")
        )

    with auth.lock:
        if auth.get(token) is not session:
            return respond(
                403, page("<h2>Session expired</h2>")
            )

        auth.order_previews[token] = (
            confirmation,
            auth.clock() + preview_ttl,
            stored,
        )

    return respond(200, body)
