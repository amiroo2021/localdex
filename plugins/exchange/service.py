"""Exchange-scoped discovery and read-only aggregation."""

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation


@dataclass(frozen=True)
class Account:
    alias: str
    label: str
    chain: str = ""

    def request(self, exchange, operation):
        request = {
            "exchange": exchange,
            "account": self.alias,
            "operation": operation,
        }
        if self.chain:
            request["chain"] = self.chain
        return request


def discover_exchanges(desk):
    return sorted(
        set(desk.list_exchanges()),
        key=str.casefold,
    )


def discover_accounts(desk, exchange):
    accounts = []
    seen = set()

    for entry in desk.list_accounts(exchange):
        if isinstance(entry, str):
            account = Account(entry, entry)
        elif isinstance(entry, dict):
            alias = str(entry.get("account", "")).strip()
            if not alias:
                continue
            account = Account(
                alias,
                str(entry.get("label") or alias),
                str(entry.get("chain") or ""),
            )
        else:
            continue

        identity = (account.alias, account.chain)

        if identity not in seen:
            accounts.append(account)
            seen.add(identity)

    return sorted(
        accounts,
        key=lambda a: (
            a.alias.casefold(),
            a.chain.casefold(),
        ),
    )


def decimal_value(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def account_name(account):
    if account.chain:
        return f"{account.label} ({account.chain})"
    return account.label


def collect_balances(desk, exchange, accounts):
    totals = defaultdict(Decimal)
    rows = []
    failures = []

    for account in accounts:
        try:
            response = desk.execute(
                account.request(exchange, "balance")
            )

            balance = response.balance

            if not response.success or balance is None:
                failures.append(account)
                continue

            value = decimal_value(balance.value)
            unit = str(balance.unit or "").strip().upper()

            if value is None or not unit:
                failures.append(account)
                continue

            totals[unit] += value
            rows.append((account, value, unit))

        except Exception:
            failures.append(account)

    return dict(totals), rows, failures


def render_balances(exchange, accounts, totals, rows, failures):
    lines = [
        "Balance",
        "",
        f"Exchange: {exchange}",
        "Account: " + ", ".join(
            account_name(a) for a in accounts
        ),
        "",
        f"Accounts: {len(rows)}/{len(accounts)}",
        "",
    ]

    for account, value, unit in rows:
        lines.append(
            f"{account_name(account)}: {value:,.2f} {unit}"
        )

    lines.extend(["", "Total balance:"])

    if totals:
        for unit, value in sorted(totals.items()):
            lines.append(f"{value:,.2f} {unit}")
    else:
        lines.append("Unavailable")

    if failures:
        lines.extend([
            "",
            "⚠️ Partial or unavailable balance",
            "Failed accounts: " + ", ".join(
                account_name(a) for a in failures
            ),
        ])

    return "\n".join(lines)


def field_value(row, name, default=None):
    if isinstance(row, dict):
        return row.get(name, default)
    return getattr(row, name, default)


def normalized_side(value):
    value = str(value or "").strip().lower()
    return {
        "long": "buy",
        "short": "sell",
    }.get(value, value)


def display_number(value):
    if value is None:
        return "—"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def display_price(value):
    """Format weighted prices for display without changing calculations."""
    number = decimal_value(value)

    if number is None or not number.is_finite():
        return display_number(None)

    magnitude = abs(number)

    if magnitude == 0:
        return "0"

    if magnitude >= Decimal("100"):
        places = 2
    elif magnitude >= Decimal("1"):
        places = 4
    elif magnitude >= Decimal("0.1"):
        places = 6
    else:
        places = 5 - magnitude.adjusted()

    text = format(number, f".{places}f")

    if "." in text:
        text = text.rstrip("0").rstrip(".")

    return text


def weighted_statistics(members, size_field, price_field):
    size = Decimal("0")
    notional = Decimal("0")
    size_complete = True
    price_complete = True

    for _, row in members:
        quantity = decimal_value(
            field_value(row, size_field)
        )
        price = decimal_value(
            field_value(row, price_field)
        )

        if quantity is None:
            size_complete = False
            price_complete = False
            continue

        quantity = abs(quantity)
        size += quantity

        if price is None or price <= 0:
            price_complete = False
        else:
            notional += quantity * price

    return (
        size if size_complete else None,
        notional / size
        if size_complete and price_complete and size > 0
        else None,
    )


@dataclass
class OrderGroup:
    symbol: str
    instrument: str
    side: str
    classification: str
    display_type: str
    reduce_only: bool
    members: list

    @property
    def accounts(self):
        return list(dict.fromkeys(
            account for account, _ in self.members
        ))

    @property
    def count(self):
        return sum(
            int(field_value(row, "order_count", 0) or 0)
            for _, row in self.members
        )

    @property
    def statistics(self):
        return weighted_statistics(
            self.members, "total_size", "vwap"
        )

    @property
    def price_range(self):
        lows = [
            decimal_value(field_value(row, "min_price"))
            for _, row in self.members
        ]
        highs = [
            decimal_value(field_value(row, "max_price"))
            for _, row in self.members
        ]

        if not lows or any(
            x is None for x in lows + highs
        ):
            return None, None

        return min(lows), max(highs)


@dataclass
class PositionGroup:
    symbol: str
    instrument: str
    side: str
    members: list
    pnl_units: dict = field(default_factory=dict)

    @property
    def accounts(self):
        return list(dict.fromkeys(
            account for account, _ in self.members
        ))

    @property
    def statistics(self):
        return weighted_statistics(
            self.members, "size", "entry_price"
        )


_USD_EQUIVALENT_PNL_UNITS = frozenset({
    "USD", "USDC", "USDT", "USDG", "USDE",
    "USDS", "DAI", "FDUSD", "PYUSD", "USDP",
    "TUSD", "GUSD", "USDD", "RLUSD",
})


def position_pnl_unit(response, row, exchange=""):
    """Resolve PnL denomination from metadata or known venue semantics."""
    data = field_value(response, "data") or {}

    candidates = (
        field_value(row, "pnl_unit"),
        field_value(row, "pnl_currency"),
        field_value(data, "pnl_unit"),
        field_value(data, "pnl_currency"),
    )

    for candidate in candidates:
        unit = str(candidate or "").strip().upper()
        if unit and unit not in {"?", "UNKNOWN", "NONE"}:
            return unit

    summary = field_value(response, "portfolio_summary")
    balance = field_value(response, "balance")

    for source in (summary, balance):
        unit = str(
            field_value(source, "unit") or ""
        ).strip().upper()

        if unit and unit not in {"?", "UNKNOWN", "NONE"}:
            return unit

    # Lighter perpetual PnL is USD-denominated.
    # Its positions response may omit currency metadata.
    if str(exchange or "").strip().lower() == "lighter":
        return "USD"

    return ""


def position_pnl_value(row):
    raw = field_value(row, "pnl")

    if isinstance(raw, str):
        raw = raw.strip().replace(",", "")

    return decimal_value(raw)


def position_pnl_text(group, failures=(), account=None):
    """Render compatible currency totals from the existing snapshot."""
    from plugins.trade.portfolio_report import (
        _monetary_normalization,
    )

    totals = defaultdict(Decimal)
    usd_components = defaultdict(Decimal)
    unknown = []
    missing = 0

    for owner, row in group.members:
        if account is not None and owner != account:
            continue

        value = position_pnl_value(row)

        if value is None:
            missing += 1
            continue

        unit = group.pnl_units.get(
            (owner, id(row)), ""
        )

        if not unit:
            unknown.append(value)
            continue

        unit = str(unit).strip().upper()

        if unit in _USD_EQUIVALENT_PNL_UNITS:
            # Preserve original currency subtotals.
            # Nominal USD-equivalent reporting, not live FX.
            usd_components[unit] += value
            normalized, factor = "USD", Decimal("1")
        else:
            normalized, factor = _monetary_normalization(
                "", unit
            )

        totals[normalized] += value * factor

    parts = []

    for unit, value in sorted(totals.items()):
        if unit == "USD" and usd_components:
            if len(usd_components) == 1:
                original_unit, subtotal = next(
                    iter(usd_components.items())
                )
                if subtotal == value:
                    parts.append(
                        f"{subtotal:+,.2f} {original_unit}"
                    )
                else:
                    parts.append(f"{value:+,.2f} USD")
            else:
                breakdown = " ".join(
                    f"{subtotal:+,.2f} {currency}"
                    for currency, subtotal
                    in usd_components.items()
                )
                parts.append(
                    f"{breakdown}; Total: {value:+,.2f} USD"
                )
        else:
            parts.append(f"{value:+,.2f} {unit}")

    # Unknown currencies must not be silently combined.
    if len(unknown) == 1:
        parts.append(
            f"{unknown[0]:+,.2f} (unit unconfirmed)"
        )
    elif unknown:
        parts.append(
            f"{len(unknown)} PnL values with unknown units"
        )

    text = " / ".join(parts) or "Unavailable"

    incomplete = (
        bool(missing)
        or bool(unknown)
        or (
            bool(failures)
            if account is None
            else account in failures
        )
    )

    if incomplete and text != "Unavailable":
        text += " [partial]"

    return text


@dataclass
class ExchangeSnapshot:
    exchange: str
    accounts: list
    positions: list
    orders: list
    position_failures: list
    order_failures: list


def collect_positions_orders(desk, exchange, accounts):
    positions = {}
    orders = {}
    position_failures = []
    order_failures = []

    for account in accounts:
        try:
            response = desk.execute(
                account.request(exchange, "positions_orders")
            )
        except Exception:
            position_failures.append(account)
            order_failures.append(account)
            continue

        if not response.success:
            position_failures.append(account)
            order_failures.append(account)
            continue

        data = response.data or {}
        if not isinstance(data, dict):
            data = {}

        if response.positions is None or data.get(
            "positions_partial"
        ):
            position_failures.append(account)

        if (
            response.order_groups is None
            or data.get("orders_partial")
            or str(data.get("pending_orders", "")).upper()
            in {"NOT_IMPLEMENTED", "UNSUPPORTED"}
        ):
            order_failures.append(account)

        for row in response.positions or []:
            symbol = str(field_value(row, "symbol") or "")
            instrument = str(
                field_value(row, "exchange_instrument")
                or symbol
            )
            side = normalized_side(field_value(row, "side"))

            if not symbol or side not in {"buy", "sell"}:
                if account not in position_failures:
                    position_failures.append(account)
                continue

            key = (symbol, instrument, side)

            if key not in positions:
                positions[key] = PositionGroup(
                    symbol, instrument, side, []
                )

            positions[key].members.append((account, row))
            positions[key].pnl_units[(account, id(row))] = (
                position_pnl_unit(response, row, exchange)
            )

        for row in response.order_groups or []:
            symbol = str(field_value(row, "symbol") or "")
            instrument = str(
                field_value(row, "exchange_instrument")
                or symbol
            )
            side = normalized_side(field_value(row, "side"))

            classification = str(
                field_value(row, "classification")
                or "other"
            )

            display_type = str(
                field_value(row, "display_type")
                or "OTHER"
            )

            reduce_only = bool(
                field_value(row, "reduce_only", False)
            )

            if not symbol or side not in {"buy", "sell"}:
                if account not in order_failures:
                    order_failures.append(account)
                continue

            key = (
                symbol,
                instrument,
                side,
                classification,
                display_type,
                reduce_only,
            )

            if key not in orders:
                orders[key] = OrderGroup(*key, [])

            orders[key].members.append((account, row))

    return ExchangeSnapshot(
        exchange=exchange,
        accounts=list(accounts),
        positions=[positions[k] for k in sorted(positions)],
        orders=[orders[k] for k in sorted(orders)],
        position_failures=position_failures,
        order_failures=order_failures,
    )


def direction_emoji(side):
    return "🔵" if side == "buy" else "🔴"


def order_group_label(group, total_accounts):
    return (
        f"{direction_emoji(group.side)} "
        f"{group.symbol} {group.display_type} "
        f"{group.count} orders in "
        f"{len(group.accounts)}/{total_accounts} accounts"
    )


def render_positions_orders(snapshot):
    total_accounts = len(snapshot.accounts)

    lines = [
        "📋 Open Orders & 💼 Positions",
        "",
        f"Exchange: {snapshot.exchange}",
        "Account: " + ", ".join(
            account_name(a) for a in snapshot.accounts
        ),
        "",
        "Current Positions",
        "",
    ]

    if not snapshot.positions:
        lines.append(
            "No reported positions."
            if snapshot.position_failures
            else "No open positions."
        )

    for group in snapshot.positions:
        size, entry = group.statistics
        side = "LONG" if group.side == "buy" else "SHORT"

        lines.extend([
            f"{direction_emoji(group.side)} "
            f"{group.symbol} {side}",
            f"Accounts: "
            f"{len(group.accounts)}/{total_accounts}",
            f"Size: {display_number(size)} "
            f"Entry: {display_price(entry)}",
            "PnL: " + position_pnl_text(
                group, snapshot.position_failures
            ),
            "",
        ])

    lines.extend([
        "",
        f"Open orders: {sum(g.count for g in snapshot.orders)}",
        "",
    ])

    if not snapshot.orders:
        lines.append(
            "No reported orders."
            if snapshot.order_failures
            else "No open orders."
        )

    for group in snapshot.orders:
        size, vwap = group.statistics
        low, high = group.price_range

        lines.extend([
            order_group_label(group, total_accounts),
            f"Size: {display_number(size)} "
            f"VWAP: {display_price(vwap)}",
            f"Range: {display_number(low)}"
            f"-{display_number(high)}",
            "",
        ])

    for label, failures in (
        ("Positions", snapshot.position_failures),
        ("Orders", snapshot.order_failures),
    ):
        if failures:
            lines.extend([
                f"⚠️ {label} incomplete:",
                ", ".join(account_name(a) for a in failures),
            ])

    return "\n".join(lines).rstrip()


def render_cancel_confirmation(snapshot, group):
    size, vwap = group.statistics
    low, high = group.price_range

    vwap_text = display_price(vwap)

    size_text = (
        f"{size:,.8f}".rstrip("0").rstrip(".")
        if size is not None else "—"
    )

    return "\n".join([
        "⚠️ Confirm Cancellation",
        "",
        f"Exchange: {snapshot.exchange}",
        "Account: " + ", ".join(
            account_name(a) for a in group.accounts
        ),
        "",
        f"{direction_emoji(group.side)} "
        f"{group.symbol} {group.side}",
        "",
        f"Orders: {group.count}",
        f"Total size: {size_text}",
        f"VWAP: {vwap_text}",
        f"Range: {display_number(low)}"
        f"-{display_number(high)}",
        "",
        f"Cancel this {group.symbol} "
        f"{group.side.title()} group?",
    ])


def cancellation_fingerprint(group):
    members = []

    for account, row in group.members:
        ids = field_value(row, "order_ids")

        members.append((
            account.alias,
            account.chain,
            int(field_value(row, "order_count", 0) or 0),
            str(field_value(row, "total_size", "")),
            str(field_value(row, "vwap", "")),
            str(field_value(row, "min_price", "")),
            str(field_value(row, "max_price", "")),
            tuple(sorted(str(i) for i in (ids or []))),
        ))

    return (
        group.symbol,
        group.instrument,
        group.side,
        group.classification,
        group.display_type,
        group.reduce_only,
        tuple(sorted(members)),
    )


def normalized_symbol(symbol):
    return str(symbol or "").strip().upper().replace("/", "")


def group_identity(group):
    return (
        group.symbol,
        group.instrument,
        group.side,
        group.classification,
        group.display_type,
        group.reduce_only,
    )


def hyperliquid_entry_order_ids(group, account):
    """Return exact, complete entry-limit IDs or reject the scope."""
    if group.classification != "entry_limit":
        return None

    if group.reduce_only:
        return None

    if group.side not in {"buy", "sell"}:
        return None

    display = group.display_type.strip().upper()

    if display not in {
        "LIMIT",
        f"{group.side.upper()} LIMIT",
    }:
        return None

    rows = [
        row for owner, row in group.members
        if owner == account
    ]

    if len(rows) != 1:
        return None

    row = rows[0]
    count = field_value(row, "order_count")
    ids = field_value(row, "order_ids")

    if type(count) is not int or count <= 0:
        return None

    if not isinstance(ids, (list, tuple)):
        return None

    if len(ids) != count:
        return None

    if any(type(oid) is not int or oid <= 0 for oid in ids):
        return None

    if len(set(ids)) != count:
        return None

    return list(ids)


EXPLICIT_ID_CANCEL_EXCHANGES = frozenset({
    "hyperliquid",
    "lighter",
})


def cancellation_scope_safe(snapshot, selected):
    if snapshot.order_failures:
        return False

    if selected.count <= 0 or selected.reduce_only:
        return False

    if snapshot.exchange.lower() in EXPLICIT_ID_CANCEL_EXCHANGES:
        if not selected.symbol or not selected.accounts:
            return False

        for account in selected.accounts:
            ids = hyperliquid_entry_order_ids(
                selected, account
            )

            if not ids:
                return False

            # Explicit IDs must not overlap another group.
            selected_ids = set(ids)

            for group in snapshot.orders:
                if group is selected:
                    continue

                for owner, row in group.members:
                    if owner != account:
                        continue

                    other_ids = field_value(
                        row, "order_ids"
                    ) or []

                    if selected_ids.intersection(other_ids):
                        return False

        return True

    if selected.display_type.strip().upper() != "LIMIT":
        return False

    if snapshot.exchange.lower() == "mt5":
        return False

    target = normalized_symbol(selected.symbol)

    if not target:
        return False

    for account in selected.accounts:
        matching = []

        for group in snapshot.orders:
            if normalized_symbol(group.symbol) != target:
                continue

            if group.side != selected.side:
                continue

            matching.extend(
                (group, row)
                for owner, row in group.members
                if owner == account
            )

        if len(matching) != 1:
            return False

        group, row = matching[0]

        if group_identity(group) != group_identity(selected):
            return False

        count = field_value(row, "order_count")

        if (
            isinstance(count, bool)
            or not isinstance(count, int)
            or count <= 0
        ):
            return False

    return True


def complete_account_order_ids(snapshot, account):
    """Return all observed order IDs, or None for incomplete evidence."""
    if snapshot.order_failures:
        return None

    ids = set()

    for group in snapshot.orders:
        for owner, row in group.members:
            if owner != account:
                continue

            row_ids = field_value(row, "order_ids")
            count = field_value(row, "order_count")

            if type(count) is not int or count <= 0:
                return None

            if not isinstance(row_ids, (list, tuple)):
                return None

            if len(row_ids) != count:
                return None

            if any(
                type(oid) is not int or oid <= 0
                for oid in row_ids
            ):
                return None

            if len(set(row_ids)) != count:
                return None

            if ids.intersection(row_ids):
                return None

            ids.update(row_ids)

    return ids


def cancellation_read_retry(
    desk, exchange, account, predicate,
):
    """Bounded read-only retry; never submit a cancellation."""
    import time

    latest = None

    for delay in (0, 1, 2):
        if delay:
            time.sleep(delay)

        try:
            latest = collect_positions_orders(
                desk, exchange, [account]
            )

            if predicate(latest):
                return latest
        except Exception:
            latest = None

    return latest


def execute_hyperliquid_cancellation(
    desk, exchange, current,
):
    """Process confirmed explicit IDs independently per account."""
    lines = [
        "Cancellation Result",
        "",
        f"Exchange: {exchange}",
        f"{direction_emoji(current.side)} "
        f"{current.symbol} {current.side}",
        "",
    ]

    verified_accounts = 0
    verified_absent = 0
    reported_cancelled = 0
    attempted_accounts = 0

    for account in current.accounts:
        expected = OrderGroup(
            *group_identity(current),
            [
                (owner, row)
                for owner, row in current.members
                if owner == account
            ],
        )

        expected_ids = hyperliquid_entry_order_ids(
            expected, account
        )

        if not expected_ids:
            lines.append(
                f"⚠️ {account_name(account)}: "
                "Incomplete confirmed IDs; skipped."
            )
            continue

        target_ids = set(expected_ids)

        def valid_preflight(snapshot):
            if complete_account_order_ids(
                snapshot, account
            ) is None:
                return False

            candidates = [
                group for group in snapshot.orders
                if group_identity(group)
                == group_identity(expected)
            ]

            return (
                len(candidates) == 1
                and cancellation_scope_safe(
                    snapshot, candidates[0]
                )
                and cancellation_fingerprint(
                    candidates[0]
                ) == cancellation_fingerprint(expected)
            )

        latest = cancellation_read_retry(
            desk, exchange, account, valid_preflight
        )

        if latest is None or not valid_preflight(latest):
            lines.append(
                f"⚠️ {account_name(account)}: "
                "Orders changed or unavailable; skipped."
            )
            continue

        before_ids = complete_account_order_ids(
            latest, account
        )

        protected_ids = before_ids - target_ids

        request = account.request(
            exchange, "cancel_order_group"
        )

        request.update({
            "symbol": current.symbol,
            "side": current.side,
            "order_type": current.display_type,
            "classification": "entry_limit",
            "order_ids": expected_ids,
            "dry_run": False,
        })

        attempted_accounts += 1
        cancelled = 0
        result_available = False

        # Exactly one coordinator write per account.
        # An uncertain result must never trigger replay.
        try:
            response = desk.execute(request)
            result = response.cancel_group

            if result is not None:
                result_available = True
                cancelled = int(
                    result.cancelled_order_count or 0
                )
        except Exception:
            pass

        reported_cancelled += cancelled

        def verified_snapshot(snapshot):
            ids = complete_account_order_ids(
                snapshot, account
            )

            return (
                ids is not None
                and not target_ids.intersection(ids)
                and protected_ids.issubset(ids)
            )

        post = cancellation_read_retry(
            desk, exchange, account, verified_snapshot
        )

        post_ids = (
            complete_account_order_ids(post, account)
            if post is not None
            else None
        )

        verified = (
            post is not None
            and verified_snapshot(post)
        )

        absent = (
            len(target_ids - post_ids)
            if post_ids is not None
            else None
        )

        if absent is not None:
            verified_absent += absent

        if verified:
            verified_accounts += 1

        lines.extend([
            f"{'✅' if verified else '⚠️'} "
            f"{account_name(account)}",
            f"Targeted: {len(target_ids)} | "
            f"Reported cancelled: "
            f"{cancelled if result_available else 'Unknown'}",
            f"Verified absent: "
            f"{absent if absent is not None else 'Unknown'}",
            "Verification: "
            + ("Passed" if verified else "Not confirmed"),
        ])

        if not result_available:
            lines.append(
                "Cancellation response unavailable; "
                "read-only reconciliation performed."
            )

        if post_ids is not None:
            if not protected_ids.issubset(post_ids):
                lines.append(
                    "⚠️ Non-target order preservation "
                    "could not be confirmed."
                )

        lines.append("")

    lines.extend([
        f"Verified accounts: "
        f"{verified_accounts}/{len(current.accounts)}",
        f"Reported cancelled orders: "
        f"{reported_cancelled}/{current.count}",
        f"Verified absent orders: "
        f"{verified_absent}/{current.count}",
        f"Accounts attempted: {attempted_accounts}",
    ])

    if verified_accounts != len(current.accounts):
        lines.extend([
            "",
            "⚠️ Some accounts remain unverified. "
            "Refresh before retrying.",
        ])

    return "\n".join(lines)


def execute_group_cancellation(
    desk, exchange, accounts, selected, confirmation
):
    from plugins.trade.runtime import get_runtime

    with get_runtime().operation():
        if "cancel_order_group" not in desk.capabilities(exchange):
            return "Cancellation unavailable for this exchange."

        current_accounts = discover_accounts(desk, exchange)

        if current_accounts != accounts:
            return "⚠️ Account selection changed. Refresh and confirm again."

        fresh = collect_positions_orders(
            desk, exchange, current_accounts
        )

        matches = [
            group for group in fresh.orders
            if group_identity(group) == group_identity(selected)
        ]

        if len(matches) != 1:
            return "⚠️ Order group changed. Refresh and confirm again."

        current = matches[0]

        if cancellation_fingerprint(current) != confirmation:
            return "⚠️ Orders changed. Refresh and confirm again."

        if not cancellation_scope_safe(fresh, current):
            return (
                "⚠️ Cancellation scope is incomplete or ambiguous. "
                "No cancellation submitted."
            )

        if exchange.lower() in EXPLICIT_ID_CANCEL_EXCHANGES:
            return execute_hyperliquid_cancellation(
                desk, exchange, current
            )

        lines = [
            "Cancellation Result",
            "",
            f"Exchange: {exchange}",
            f"{direction_emoji(current.side)} "
            f"{current.symbol} {current.side}",
            "",
        ]

        verified_accounts = 0
        verified_orders = 0
        attempted_accounts = 0
        stopped = False

        for account in current.accounts:
            # Recheck each account immediately before its write.
            latest = collect_positions_orders(
                desk, exchange, [account]
            )

            candidates = [
                group for group in latest.orders
                if group_identity(group) == group_identity(current)
            ]

            expected = OrderGroup(
                *group_identity(current),
                [
                    (owner, row)
                    for owner, row in current.members
                    if owner == account
                ],
            )

            if (
                len(candidates) != 1
                or not cancellation_scope_safe(
                    latest, candidates[0]
                )
                or cancellation_fingerprint(candidates[0])
                != cancellation_fingerprint(expected)
            ):
                lines.append(
                    f"⚠️ {account_name(account)}: "
                    "orders changed or unavailable; stopped."
                )
                stopped = True
                break

            request = account.request(
                exchange, "cancel_order_group"
            )

            request.update({
                "symbol": current.symbol,
                "side": current.side,
                "order_type": current.display_type,
                "dry_run": False,
            })

            attempted_accounts += 1

            try:
                response = desk.execute(request)
                result = response.cancel_group
            except Exception:
                lines.append(
                    f"⚠️ {account_name(account)}: "
                    "execution outcome unknown; stopped."
                )
                stopped = True
                break

            if result is None:
                lines.append(
                    f"⚠️ {account_name(account)}: "
                    "no cancellation result; stopped."
                )
                stopped = True
                break

            targeted = int(
                result.requested_cancel_count
                if result.requested_cancel_count is not None
                else result.targeted_order_count or 0
            )

            cancelled = int(
                result.cancelled_order_count or 0
            )

            remaining = result.remaining_target_count

            verified = (
                response.success
                and result.verified is True
                and remaining == 0
                and targeted == expected.count
                and cancelled == expected.count
            )

            if verified:
                verified_accounts += 1
                verified_orders += cancelled

            lines.append(
                f"{'✅' if verified else '⚠️'} "
                f"{account_name(account)}"
            )

            lines.append(
                f"Targeted: {targeted} | "
                f"Reported cancelled: {cancelled}"
            )

            lines.append(
                "Verification: "
                + ("Passed" if verified else "Not confirmed")
            )

            lines.append("")

            if not verified:
                stopped = True
                break

        lines.extend([
            f"Verified accounts: "
            f"{verified_accounts}/{len(current.accounts)}",
            f"Verified cancelled orders: "
            f"{verified_orders}/{current.count}",
            f"Accounts attempted: {attempted_accounts}",
        ])

        if stopped:
            lines.extend([
                "",
                "⚠️ Execution stopped. Refresh before retrying.",
            ])

        return "\n".join(lines)


def position_group_label(group, total_accounts, failures=()):
    side = "LONG" if group.side == "buy" else "SHORT"

    return (
        f"{direction_emoji(group.side)} "
        f"{group.symbol} {side} | "
        f"{position_pnl_text(group, failures)} | "
        f"{len(group.accounts)}/{total_accounts} accounts"
    )


def position_fingerprint(group):
    members = []

    for account, row in group.members:
        members.append((
            account.alias,
            account.chain,
            str(field_value(row, "size", "")),
            str(field_value(row, "entry_price", "")),
            str(field_value(row, "tp", "")),
            str(field_value(row, "sl", "")),
            str(field_value(row, "tp_count", "")),
            str(field_value(row, "sl_count", "")),
            str(field_value(row, "count", "")),
            tuple(sorted(
                str(t) for t in
                (field_value(row, "tickets") or [])
            )),
        ))

    return (
        group.symbol,
        group.instrument,
        group.side,
        tuple(sorted(members)),
    )


def render_position_detail(snapshot, group):
    size, entry = group.statistics

    side = "LONG" if group.side == "buy" else "SHORT"

    lines = [
        "Position Management",
        "",
        f"Exchange: {snapshot.exchange}",
        "Account: " + ", ".join(
            account_name(a) for a in group.accounts
        ),
        "",
        f"{direction_emoji(group.side)} "
        f"{group.symbol} {side}",
        "",
        f"Total size: {display_number(size)}",
        f"Average entry: {display_price(entry)}",
        "Aggregated PnL: " + position_pnl_text(
            group, snapshot.position_failures
        ),
        f"Accounts: {len(group.accounts)}"
        f"/{len(snapshot.accounts)}",
        "",
        "PnL by account:",
    ]

    for account in group.accounts:
        lines.append(
            f"{account_name(account)}: "
            + position_pnl_text(
                group, snapshot.position_failures, account
            )
        )

    lines.extend(["", "Current protection:"])

    for account, row in group.members:
        tp = field_value(row, "tp")
        sl = field_value(row, "sl")

        lines.append(
            f"{account_name(account)}: "
            f"TP {tp if tp is not None else '—'} | "
            f"SL {sl if sl is not None else '—'}"
        )

    if snapshot.position_failures:
        lines.extend([
            "",
            "⚠️ Position data incomplete.",
        ])

    return "\n".join(lines)
