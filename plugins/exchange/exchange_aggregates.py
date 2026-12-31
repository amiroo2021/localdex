"""Shared exchange-scoped multi-account aggregation and management engine."""

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from contextlib import nullcontext
import uuid
from plugins.trade.runtime import get_runtime
from plugins.trade.summative_protection import (
    ProtectionTarget,
    build_plan,
    normalize_native_symbol,
    normalize_identity_side,
)
from plugins.trade.summative_protection_exec import (
    fetch_ticks_for_plan,
    run_protection_job,
)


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


def position_pnl_value(row):
    """Read adapter-supplied nominal USD-equivalent PnL."""
    raw = field_value(row, "pnl_usd")

    if isinstance(raw, str):
        raw = raw.strip().replace(",", "")

    return decimal_value(raw)


@dataclass
class PnlSummary:
    usd: Decimal = field(default_factory=Decimal)
    usd_count: int = 0
    missing_count: int = 0
    failed_coverage: bool = False

    @property
    def partial(self):
        return bool(
            self.missing_count
            or self.failed_coverage
        )

    def merge(self, other):
        self.usd += other.usd
        self.usd_count += other.usd_count
        self.missing_count += other.missing_count

        self.failed_coverage = (
            self.failed_coverage
            or other.failed_coverage
        )

        return self


def position_pnl_summary(group, failures=(), account=None):
    """Aggregate standardized PnL without currency inference."""
    result = PnlSummary(
        failed_coverage=(
            bool(failures)
            if account is None
            else account in failures
        )
    )

    for owner, row in group.members:
        if account is not None and owner != account:
            continue

        value = position_pnl_value(row)

        if value is None:
            result.missing_count += 1
            continue

        result.usd += value
        result.usd_count += 1

    return result


def exchange_pnl_summary(snapshot):
    """Aggregate all reported positions in the snapshot."""
    result = PnlSummary(
        failed_coverage=bool(snapshot.position_failures)
    )

    for group in snapshot.positions:
        result.merge(position_pnl_summary(group))

    if not snapshot.positions and not result.partial:
        # A complete, empty position snapshot has zero PnL.
        result.usd_count = 1

    return result


def format_pnl_summary(result):
    text = (
        f"{result.usd:+,.2f} USD"
        if result.usd_count
        else "Unavailable"
    )

    if result.partial:
        text += " [partial]"

    return text


def position_pnl_text(group, failures=(), account=None):
    return format_pnl_summary(
        position_pnl_summary(group, failures, account)
    )


@dataclass
class ExchangeSnapshot:
    exchange: str
    accounts: list
    positions: list
    orders: list
    position_failures: list
    order_failures: list
    reported_open_order_count: int = 0
    order_count_complete: bool = False


def response_coverage(response):
    """Interpret canonical and legacy partial-coverage indicators."""
    if response is None or not response.success:
        return False, False

    data = response.data or {}
    if not isinstance(data, dict):
        return False, False

    legacy_partial = bool(data.get("partial_coverage"))

    positions_complete = (
        response.positions is not None
        and not data.get("positions_partial", legacy_partial)
    )

    orders_complete = (
        response.order_groups is not None
        and not data.get("orders_partial", legacy_partial)
        and str(data.get("pending_orders", "")).upper()
        not in {"NOT_IMPLEMENTED", "UNSUPPORTED"}
    )

    return positions_complete, orders_complete


def read_account_snapshot(desk, exchange, account, coverage=None):
    """Retry incomplete reads only. Never retry a write operation."""
    import logging
    import time

    logger = logging.getLogger(__name__)
    delays = (0, 1, 2) if coverage else (0,)
    response = None
    reason = "UNKNOWN"

    for delay in delays:
        if delay:
            time.sleep(delay)

        try:
            response = desk.execute(
                account.request(exchange, "positions_orders")
            )

            positions_ok, orders_ok = response_coverage(response)

            coverage_data = getattr(response, "data", None)

            if (
                isinstance(coverage_data, dict)
                and coverage_data.get("rate_limited") is True
            ):
                return response

            if coverage == "positions" and positions_ok:
                return response

            if coverage == "orders" and orders_ok:
                return response

            if coverage is None:
                return response

            error = getattr(response, "error", None)
            reason = field_value(error, "code") or "PARTIAL_COVERAGE"

            code = str(reason).strip().upper()

            if (
                code in {
                    "ACCOUNT_NOT_FOUND",
                    "ACCOUNT_NOT_CONFIGURED",
                    "MISSING_ACCOUNT",
                    "INVALID_API_KEY",
                    "API_KEY_INVALID",
                    "API_KEY_MISSING",
                    "INVALID_API_CREDENTIALS",
                    "INVALID_CREDENTIALS",
                    "AUTHENTICATION_FAILED",
                    "AUTH_FAILED",
                    "INVALID_SIGNATURE",
                    "UNAUTHORIZED",
                    "HTTP_401",
                    "HTTP_403",
                    "401",
                    "403",
                    "ARCUS_KEY_MISSING",
                    "429",
                    "HTTP_429",
                }
                or "RATE_LIMIT" in code
                or "TOO_MANY_REQUESTS" in code
            ):
                break

        except Exception as exc:
            response = None
            reason = type(exc).__name__

    logger.warning(
        "Exchange snapshot incomplete: exchange=%s account=%s "
        "coverage=%s reason=%s",
        exchange, account.alias, coverage, reason,
    )

    return response


def _emit_management_progress(progress, account, phase):
    """Progress reporting must never affect trading execution."""
    if callable(progress):
        try:
            progress(account, phase)
        except Exception:
            pass


def collect_positions_orders(
    desk, exchange, accounts, *,
    retry_coverage=None, progress=None
):
    positions = {}
    orders = {}
    position_failures = []
    order_failures = []
    reported_open_order_count = 0
    order_count_complete = True

    for account in accounts:
        _emit_management_progress(progress, account, "checking")

        response = read_account_snapshot(
            desk, exchange, account, retry_coverage
        )

        if response is None or not response.success:
            position_failures.append(account)
            order_failures.append(account)
            order_count_complete = False
            _emit_management_progress(
                progress, account, "check_failed"
            )
            continue

        data = response.data or {}
        if not isinstance(data, dict):
            data = {}

        positions_ok, orders_ok = response_coverage(response)

        if not positions_ok:
            position_failures.append(account)

        if not orders_ok:
            order_failures.append(account)

        reported = getattr(response, 'open_order_count', None)
        if type(reported) is int and reported >= 0:
            reported_open_order_count += reported
        else:
            order_count_complete = False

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

        failures = (
            position_failures
            if retry_coverage == "positions"
            else order_failures
            if retry_coverage == "orders"
            else position_failures + order_failures
        )

        _emit_management_progress(
            progress,
            account,
            "check_failed" if account in failures else "ready",
        )

    return ExchangeSnapshot(
        exchange=exchange,
        accounts=list(accounts),
        positions=[positions[k] for k in sorted(positions)],
        orders=[orders[k] for k in sorted(orders)],
        position_failures=position_failures,
        order_failures=order_failures,
        reported_open_order_count=reported_open_order_count,
        order_count_complete=order_count_complete and not order_failures,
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
        "Total unrealized PnL: " + format_pnl_summary(
            exchange_pnl_summary(snapshot)
        ),
        "",
    ])

    grouped_count = sum(g.count for g in snapshot.orders)
    reported_count = snapshot.reported_open_order_count
    count_complete = (
        snapshot.order_count_complete
        and not snapshot.order_failures
        and reported_count >= grouped_count
    )
    if count_complete:
        lines.append(f"Open orders: {reported_count}")
        if reported_count != grouped_count:
            lines.append(f"Grouped orders: {grouped_count}")
            lines.append(
                f"Other active orders: "
                f"{reported_count - grouped_count}"
            )
    else:
        lines.append("Open orders: unavailable (partial)")
        lines.append(f"Reported grouped orders: {grouped_count}")
    lines.append("")

    if not snapshot.orders:
        lines.append(
            "No reported order groups."
            if not count_complete or reported_count > 0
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
    ] + (
        [
            "",
            "⚠️ Other accounts with incomplete order data: "
            + str(len({
                a for a in snapshot.order_failures
                if a not in group.accounts
            })),
            "Only the listed confirmed accounts are targeted.",
        ]
        if any(
            a not in group.accounts
            for a in snapshot.order_failures
        )
        else []
    ))


def fingerprint_number(value):
    """Normalize equivalent numeric representations without rounding."""
    number = decimal_value(value)

    if number is None:
        return str(value)

    if number == 0:
        return "0"

    result = format(number, "f")

    if "." in result:
        result = result.rstrip("0").rstrip(".")

    return result


def cancellation_fingerprint(group):
    members = []

    for account, row in group.members:
        ids = field_value(row, "order_ids")

        members.append((
            account.alias,
            account.chain,
            int(field_value(row, "order_count", 0) or 0),
            fingerprint_number(field_value(row, "total_size", "")),
            fingerprint_number(field_value(row, "vwap", "")),
            fingerprint_number(field_value(row, "min_price", "")),
            fingerprint_number(field_value(row, "max_price", "")),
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
    "pacifica",
})


def confirmed_accounts(all_accounts, selected):
    """Select only accounts included in the original confirmation."""
    if selected is None or not selected.accounts:
        raise ValueError("No confirmed accounts.")

    owners = list(selected.accounts)

    if any(account not in all_accounts for account in owners):
        raise ValueError("Confirmed account identity changed.")

    return [
        account for account in all_accounts
        if account in owners
    ]


def cancellation_scope_safe(snapshot, selected):
    try:
        targets = confirmed_accounts(
            snapshot.accounts, selected
        )
    except ValueError:
        return False

    if any(
        account in snapshot.order_failures
        for account in targets
    ):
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

    display = selected.display_type.strip().upper()

    # Some agents, including Raydium, report BUY LIMIT or
    # SELL LIMIT instead of the generic LIMIT label.
    if display != "LIMIT":
        if (
            selected.classification != "entry_limit"
            or selected.side not in {"buy", "sell"}
            or display != f"{selected.side.upper()} LIMIT"
        ):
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


def _scoped_management_available(desk, exchange, operation):
    capability = getattr(
        desk, "supports_confirmed_management_scope", None
    )

    if not callable(capability):
        return False

    try:
        return capability(exchange, operation) is True
    except Exception:
        return False


def _execute_scoped_id_cancellation(
    desk, exchange, current, *, progress=None
):
    """Delegate exact confirmed IDs without coordinator API reads."""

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
    attempted = 0
    skipped = 0
    stopped = False

    for account in current.accounts:
        ids = hyperliquid_entry_order_ids(
            current, account
        )

        rows = [
            row for owner, row in current.members
            if owner == account
        ]

        route = current.instrument

        if (
            not ids
            or not route
            or route != current.symbol
            or len(rows) != 1
            or field_value(rows[0], "symbol") != route
        ):
            skipped += 1

            _emit_management_progress(
                progress, account, "skipped"
            )

            lines.append(
                f"⚠️ {account_name(account)}: "
                "Confirmed route or order IDs incomplete; skipped."
            )
            continue

        request = account.request(
            exchange, "cancel_order_group"
        )

        request.update({
            "symbol": route,
            "side": current.side,
            "order_type": current.display_type,
            "classification": "entry_limit",
            "order_ids": ids,
            "confirmed_route_scope": True,
            "dry_run": False,
        })

        _emit_management_progress(
            progress, account, "cancelling"
        )

        response = None

        try:
            # One request to the agent. Its own target-specific
            # preflight and verification are authoritative.
            response = desk.execute(request)
        except Exception:
            pass

        data = field_value(response, "data") or {}

        if not isinstance(data, dict):
            data = {}

        scoped_response = (
            data.get("confirmed_route_scope") is True
            and data.get("route") == route
            and field_value(response, "operation")
            == "cancel_order_group"
            and str(field_value(response, "exchange") or "").casefold()
            == exchange.casefold()
            and str(field_value(response, "account") or "").casefold()
            == account.alias.casefold()
        )

        no_write = (
            scoped_response
            and data.get("write_attempted") is False
        )

        error = field_value(response, "error")
        code = str(field_value(error, "code") or "")

        failures = [
            item for item in (data.get("dex_failures") or [])
            if isinstance(item, dict)
        ]

        categories = sorted({
            str(item.get("category") or "")
            for item in failures
            if item.get("category")
        })

        if no_write:
            skipped += 1
        else:
            attempted += 1

        result = field_value(response, "cancel_group")

        cancelled = (
            data.get("reported_cancelled")
            if scoped_response else None
        )

        if (
            type(cancelled) is not int
            or not 0 <= cancelled <= len(ids)
        ):
            cancelled = None

        if cancelled is not None:
            reported_cancelled += cancelled

        complete_result = (
            scoped_response
            and data.get("verification_complete") is True
            and field_value(result, "symbol") == route
            and field_value(result, "side") == current.side
            and field_value(result, "targeted_order_count") == len(ids)
        )

        absent = (
            field_value(result, "confirmed_absent_count")
            if complete_result else None
        )

        if (
            type(absent) is not int
            or not 0 <= absent <= len(ids)
        ):
            absent = None

        if absent is not None:
            verified_absent += absent

        verified = (
            complete_result
            and getattr(response, "success", False)
            and field_value(result, "verified") is True
            and field_value(result, "status") == "success"
            and field_value(result, "remaining_target_count") == 0
            and absent == len(ids)
        )

        if verified:
            verified_accounts += 1

        _emit_management_progress(
            progress,
            account,
            (
                "done" if verified
                else "skipped" if no_write
                else "unverified"
            ),
        )

        lines.extend([
            f"{'✅' if verified else '⚠️'} "
            f"{account_name(account)}",
            f"Targeted: {len(ids)} | "
            f"Reported cancelled: "
            f"{cancelled if cancelled is not None else 'Unknown'}",
            f"Verified absent: "
            f"{absent if absent is not None else 'Unknown'}",
            "Verification: "
            + (
                "Passed" if verified
                else "Skipped before submission" if no_write
                else "Not confirmed"
            ),
        ])

        if code:
            lines.append(f"Exchange result: {code}")

        if categories:
            lines.append(
                "Target route error: " + ", ".join(categories)
            )

        if not verified and not no_write:
            lines.append("No automatic cancellation retry.")

        lines.append("")

        error_flags = [
            code.upper()
        ] + [c.upper() for c in categories]

        if not verified and any(
            "RATE_LIMIT" in flag
            or "RATE-LIMIT" in flag
            or "TOO_MANY_REQUESTS" in flag
            or flag in {"429", "HTTP_429"}
            for flag in error_flags
        ):
            stopped = True

            for pending in current.accounts[
                current.accounts.index(account) + 1:
            ]:
                _emit_management_progress(
                    progress, pending, "not_attempted"
                )

            break

    lines.extend([
        f"Verified accounts: "
        f"{verified_accounts}/{len(current.accounts)}",
        f"Reported cancelled orders: "
        f"{reported_cancelled}/{current.count}",
        f"Verified absent orders: "
        f"{verified_absent}/{current.count}",
        f"Accounts attempted: {attempted}",
        f"Accounts skipped: {skipped}",
    ])

    if stopped:
        lines.append(
            "⚠️ Rate limit reported. Remaining accounts not attempted."
        )

    if verified_accounts != len(current.accounts):
        lines.append(
            "⚠️ Refresh before retrying incomplete accounts."
        )

    return "\n".join(lines)


def execute_hyperliquid_cancellation(
    desk, exchange, current, *, progress=None,
):
    if (
        exchange.lower() in EXPLICIT_ID_CANCEL_EXCHANGES
        and _scoped_management_available(
            desk, exchange, "cancel_order_group"
        )
    ):
        return _execute_scoped_id_cancellation(
            desk, exchange, current, progress=progress
        )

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
        _emit_management_progress(
            progress, account, "revalidating"
        )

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
            _emit_management_progress(
                progress, account, "skipped"
            )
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

        try:
            latest = collect_positions_orders(
                desk, exchange, [account],
                retry_coverage="orders",
            )
        except Exception:
            latest = None

        if latest is None or not valid_preflight(latest):
            _emit_management_progress(
                progress, account, "skipped"
            )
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
        _emit_management_progress(
            progress, account, "cancelling"
        )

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

        _emit_management_progress(
            progress, account, "verifying"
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

        _emit_management_progress(
            progress, account,
            "done" if verified else "unverified",
        )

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
    desk, exchange, accounts, selected, confirmation,
    *, progress=None
):
    from plugins.trade.runtime import get_runtime

    _emit_management_progress(
        progress, None, "waiting_lock"
    )

    with get_runtime().operation():
        if "cancel_order_group" not in desk.capabilities(exchange):
            return "Cancellation unavailable for this exchange."

        current_accounts = discover_accounts(desk, exchange)

        if current_accounts != accounts:
            return "⚠️ Account selection changed. Refresh and confirm again."

        try:
            targets = confirmed_accounts(
                current_accounts, selected
            )
        except ValueError as exc:
            return f"⚠️ {exc}"

        # Reuse the original confirmed snapshot.
        # Each account retains its own scope check before writing.
        if not targets:
            return "No confirmed accounts."

        if cancellation_fingerprint(selected) != confirmation:
            return "⚠️ Confirmation changed. Refresh and confirm again."

        current = selected

        if exchange.lower() in EXPLICIT_ID_CANCEL_EXCHANGES:
            return execute_hyperliquid_cancellation(
                desk, exchange, current,
                **({"progress": progress} if progress is not None else {}),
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
            _emit_management_progress(
                progress, account, "revalidating"
            )

            # Recheck each account immediately before its write.
            try:
                latest = collect_positions_orders(
                    desk, exchange, [account],
                    retry_coverage="orders",
                )
            except Exception as exc:
                lines.append(
                    f"⚠️ {account_name(account)}: "
                    f"account read failed ({type(exc).__name__}); skipped."
                )
                _emit_management_progress(
                    progress, account, "skipped"
                )
                continue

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
                    "Orders changed or unavailable; skipped."
                )
                _emit_management_progress(
                    progress, account, "skipped"
                )
                continue

            request = account.request(
                exchange, "cancel_order_group"
            )

            request.update({
                "symbol": current.symbol,
                "side": current.side,
                "order_type": current.display_type,
                "dry_run": False,
            })

            if str(exchange).lower() == "ondoperps":
                rows = [
                    row for owner, row in expected.members
                    if owner == account
                ]

                ids = (
                    field_value(rows[0], "order_ids")
                    if len(rows) == 1 else None
                )

                instrument = (
                    field_value(rows[0], "exchange_instrument")
                    if len(rows) == 1 else None
                )

                valid = (
                    isinstance(ids, (list, tuple))
                    and bool(ids)
                    and len(ids) == expected.count
                    and all(
                        isinstance(oid, str)
                        and bool(oid.strip())
                        and oid == oid.strip()
                        for oid in ids
                    )
                    and len(set(ids)) == len(ids)
                    and isinstance(instrument, str)
                    and bool(instrument.strip())
                )

                if not valid:
                    lines.append(
                        f"⚠️ {account_name(account)}: "
                        "Incomplete confirmed order identities; skipped."
                    )
                    _emit_management_progress(
                        progress, account, "skipped"
                    )
                    continue

                request["order_ids"] = list(ids)
                request["symbol"] = instrument

            attempted_accounts += 1

            _emit_management_progress(
                progress, account, "cancelling"
            )

            try:
                response = desk.execute(request)
                result = response.cancel_group
            except Exception as exc:
                lines.append(
                    f"⚠️ {account_name(account)}: "
                    f"execution outcome unknown ({type(exc).__name__})."
                )
                lines.append("No automatic cancellation retry.")
                _emit_management_progress(
                    progress, account, "unverified"
                )
                continue

            _emit_management_progress(
                progress, account, "verifying"
            )

            error = getattr(response, "error", None)
            code = str(field_value(error, "code") or "")
            upper_code = code.upper()

            rate_limited = (
                "RATE_LIMIT" in upper_code
                or "TOO_MANY_REQUESTS" in upper_code
                or upper_code in {"429", "HTTP_429"}
            )

            if result is None:
                _emit_management_progress(
                    progress, account, "unverified"
                )
                lines.append(
                    f"⚠️ {account_name(account)}: "
                    "no cancellation result."
                )

                if code:
                    lines.append(f"Exchange result: {code}")

                lines.append("No automatic cancellation retry.")

                if rate_limited:
                    stopped = True
                    break

                continue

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

            _emit_management_progress(
                progress, account,
                "done" if verified else "unverified",
            )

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

            if not verified and code:
                lines.append(f"Exchange result: {code}")

            lines.append("")

            # An isolated unverified result does not invalidate
            # independent confirmed accounts.
            if not verified and rate_limited:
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
            for pending in current.accounts[
                current.accounts.index(account) + 1:
            ]:
                _emit_management_progress(
                    progress, pending, "not_attempted"
                )

            lines.extend([
                "",
                "⚠️ Execution stopped. Refresh before retrying.",
            ])

        elif verified_accounts != len(current.accounts):
            lines.extend([
                "",
                "⚠️ Some accounts remain unverified or skipped.",
                "Refresh before retrying.",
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
            fingerprint_number(field_value(row, "size", "")),
            fingerprint_number(field_value(row, "entry_price", "")),
            fingerprint_number(field_value(row, "tp", "")),
            fingerprint_number(field_value(row, "sl", "")),
            fingerprint_number(field_value(row, "tp_count", "")),
            fingerprint_number(field_value(row, "sl_count", "")),
            fingerprint_number(field_value(row, "count", "")),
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
        f"Position reads: "
        f"{len(snapshot.accounts) - len(set(snapshot.position_failures))}"
        f"/{len(snapshot.accounts)} complete",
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


# =========================================
# Confirmed position management
# =========================================

OPERATIONS = {
    "set_tp": "Set TP",
    "set_sl": "Set SL",
    "close_position": "Close Positions",
}


def position_key(group):
    return group.symbol, group.instrument, group.side


def matching_group(snapshot, selected):
    matches = [
        group for group in snapshot.positions
        if position_key(group) == position_key(selected)
    ]

    return matches[0] if len(matches) == 1 else None


def parse_position_price(value):
    price = decimal_value(value)

    if (
        price is None
        or not price.is_finite()
        or price < 0
    ):
        raise ValueError(
            "Enter a positive, finite price or 0 to remove protection."
        )

    return price


def validate_group(snapshot, group):
    if group is None or not group.members:
        raise ValueError("Position group no longer exists.")

    targets = confirmed_accounts(
        snapshot.accounts, group
    )

    failures = [
        account for account in targets
        if account in snapshot.position_failures
    ]

    if failures:
        names = ", ".join(
            account_name(a) for a in failures
        )
        raise ValueError(
            "Position coverage is incomplete. "
            "Failed accounts: " + names
        )

    _validate_confirmed_position_group(
        snapshot.accounts, group
    )


def _validate_confirmed_position_group(accounts, group):
    """Validate confirmed data without requesting live positions."""

    if group is None or not group.members:
        raise ValueError("Position group no longer exists.")

    confirmed_accounts(accounts, group)

    if group.side not in {"buy", "sell"}:
        raise ValueError("Unknown position direction.")

    seen = set()

    for account, row in group.members:
        aliases = [a for a in accounts if a.alias.casefold() == account.alias.casefold()]
        if len(aliases) != 1 or aliases[0] != account:
            raise ValueError("Ambiguous account identity.")

        if account in seen:
            raise ValueError(
                "Multiple position records in one account. "
                "Use the account-level wizard."
            )

        seen.add(account)

        size = decimal_value(field_value(row, "size"))

        if (
            size is None
            or not size.is_finite()
            or abs(size) <= 0
        ):
            raise ValueError("Position size is unavailable.")

        if normalized_side(
            field_value(row, "side")
        ) != group.side:
            raise ValueError("Position direction mismatch.")

        if not field_value(row, "symbol"):
            raise ValueError("Missing position symbol.")


def build_protection_targets(exchange, group):
    targets = []

    for account, row in group.members:
        tickets = [
            str(t) for t in
            (field_value(row, "tickets") or [])
        ]

        ticket = field_value(row, "ticket")

        if not ticket and len(tickets) == 1:
            ticket = tickets[0]

        mark = decimal_value(field_value(row, "mark"))
        entry = decimal_value(
            field_value(row, "entry_price")
        )

        targets.append(
            ProtectionTarget(
                exchange=exchange,
                account=account.alias,
                chain=account.chain,
                account_label=account_name(account),
                native_symbol=normalize_native_symbol(
                    field_value(row, "exchange_instrument"),
                    field_value(row, "symbol"),
                ),
                write_symbol=str(
                    field_value(row, "symbol")
                ),
                instrument_key=group.symbol,
                side=normalize_identity_side(
                    field_value(row, "side")
                ),
                ticket=str(ticket) if ticket else None,
                tickets=tickets or None,
                size=abs(decimal_value(
                    field_value(row, "size")
                )),
                entry_price=entry,
                mark=mark,
                reference_price=mark or entry,
                existing_tp=decimal_value(
                    field_value(row, "tp")
                ),
                existing_sl=decimal_value(
                    field_value(row, "sl")
                ),
                existing_tp_count=field_value(
                    row, "tp_count"
                ),
                existing_sl_count=field_value(
                    row, "sl_count"
                ),
            )
        )

    return targets


def prepare_protection_plan(
    desk, exchange, group, operation, price
):
    price = parse_position_price(price)

    if price == 0:
        operation = {
            "set_tp": "remove_tp",
            "set_sl": "remove_sl",
        }.get(operation, operation)

    targets = build_protection_targets(exchange, group)

    arguments = {
        "operation": operation,
        "instrument_key": group.symbol,
        "direction": (
            "long" if group.side == "buy" else "short"
        ),
        "price": price,
        "candidates": targets,
    }

    preliminary = build_plan(**arguments)

    if (
        preliminary.exclusions
        or len(preliminary.targets) != len(targets)
    ):
        reasons = [
            str(item.reason)
            for item in preliminary.exclusions
        ]

        raise ValueError(
            "Protection plan rejected. "
            + "; ".join(reasons)
        )

    if operation in {"remove_tp", "remove_sl"}:
        return preliminary

    ticks = fetch_ticks_for_plan(desk, preliminary)

    validated_ticks = {}

    for target in preliminary.targets:
        key = (
            f"{target.exchange}/{target.account}/"
            f"{target.native_symbol}"
        )

        tick = decimal_value(ticks.get(key))

        if tick is None or tick <= 0:
            raise ValueError(
                f"{target.account}: "
                "price precision unavailable."
            )

        if price % tick != 0:
            raise ValueError(
                f"{target.account}: price must be "
                f"a multiple of {tick}."
            )

        validated_ticks[key] = tick

    # Every account has independently accepted the
    # exact requested price. Use a real validated tick
    # when constructing the final shared plan.

    plan = build_plan(
        **arguments,
        tick=next(iter(validated_ticks.values())),
    )

    if (
        plan.exclusions
        or plan.warnings
        or len(plan.targets) != len(targets)
        or plan.rounded_price != price
    ):
        reasons = [
            str(item.reason)
            for item in plan.exclusions
        ]

        raise ValueError(
            "Protection plan rejected. "
            + "; ".join(reasons + list(plan.warnings))
        )

    for target in plan.targets:
        key = (
            f"{target.exchange}/{target.account}/"
            f"{target.native_symbol}"
        )

        target.tick = validated_ticks[key]
        target.rounded_price = price

    return plan


def execute_protection(
    desk, exchange, group, operation, price, *, progress=None
):
    _emit_management_progress(
        progress, None, "protection_preparation"
    )

    plan = prepare_protection_plan(
        desk, exchange, group, operation, price
    )

    owners = {
        (exchange, account.alias): account
        for account in group.accounts
    }

    def observe(venue, alias, phase):
        account = owners.get((venue, alias))

        if account is not None:
            _emit_management_progress(
                progress, account, phase
            )

    _emit_management_progress(
        progress, None, "protection_execution"
    )

    result = run_protection_job(
        desk,
        plan,
        job_id=uuid.uuid4().hex,
        max_concurrency=1,
        **(
            {"account_progress": observe}
            if callable(progress) else {}
        ),
    )

    # Only authoritative reconciled outcomes can mark an account done.
    if callable(progress):
        try:
            confirmed = {id(o) for o in result.confirmed()}
            failed = {id(o) for o in result.failed()}
            skipped = {
                id(o) for o in (
                    result.skipped() + result.unsupported()
                )
            }

            for account in group.accounts:
                expected = [
                    t for t in plan.targets
                    if t.exchange == exchange
                    and t.account == account.alias
                ]

                observed = [
                    o for o in result.outcomes
                    if o.exchange == exchange
                    and o.account == account.alias
                ]

                complete = (
                    bool(expected)
                    and len(observed) == len(expected)
                )

                if complete and all(
                    id(o) in confirmed and o.verified is True
                    for o in observed
                ):
                    phase = "done"

                elif (
                    not expected and not observed
                ) or (
                    complete and all(
                        id(o) in skipped for o in observed
                    )
                ):
                    phase = "skipped"

                elif complete and all(
                    id(o) in failed for o in observed
                ):
                    phase = "failed"

                else:
                    phase = "unverified"

                _emit_management_progress(
                    progress, account, phase
                )

        except Exception:
            # Progress is observational. Keep the actual job result.
            pass

    removal = plan.operation in {"remove_tp", "remove_sl"}
    action = (
        "Remove TP" if plan.operation == "remove_tp"
        else "Remove SL" if plan.operation == "remove_sl"
        else OPERATIONS[operation]
    )

    lines = [
        action + " Result",
        "",
        f"Exchange: {exchange}",
        f"Instrument: {group.symbol}",
        "New protection: -" if removal else f"Price: {price}",
        "",
    ]

    for outcome in result.outcomes:
        lines.append(
            f"{outcome.account}: "
            f"{outcome.outcome}"
        )

        if outcome.message:
            lines.append(str(outcome.message))

    for error in result.errors:
        lines.append(f"⚠️ {error}")

    lines.extend([
        "",
        f"Confirmed positions: "
        f"{len(result.confirmed())}/{len(plan.targets)}",
    ])

    return "\n".join(lines)


def close_read_retry(
    desk, exchange, account, predicate,
    *, retry_on_mismatch=True
):
    """Retry reads only. Never replay a close submission."""
    import time

    if not retry_on_mismatch:
        try:
            return collect_positions_orders(
                desk, exchange, [account],
                retry_coverage="positions",
            )
        except Exception:
            return None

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


def close_instrument_groups(snapshot, selected):
    """Include both directions to detect reversals."""
    return [
        candidate
        for candidate in snapshot.positions
        if (
            candidate.instrument == selected.instrument
            or candidate.symbol == selected.symbol
        )
    ]


def _agent_verified_full_close(
    response, exchange, account, expected
):
    """Accept an audited agent's authoritative close verification."""

    # Do not assume every agent uses identical verification semantics.
    if exchange.lower() != "hyperliquid":
        return False

    if not getattr(response, "success", False):
        return False

    action = getattr(response, "position_action", None)

    if action is None:
        return False

    return (
        str(field_value(response, "exchange") or "").casefold()
        == exchange.casefold()
        and str(field_value(response, "account") or "").casefold()
        == account.alias.casefold()
        and field_value(response, "operation") == "close_position"
        and field_value(action, "operation") == "close_position"
        and field_value(action, "verified") is True
        and field_value(action, "status") == "success"
        and normalized_symbol(field_value(action, "symbol"))
        == normalized_symbol(expected.symbol)
        and normalized_side(field_value(action, "current_side"))
        == expected.side
    )


def _execute_scoped_full_close(
    desk, exchange, group, *, progress=None
):
    """Delegate confirmed closure without coordinator reads."""

    lines = [
        "Close Positions Result",
        "",
        f"Exchange: {exchange}",
        f"Instrument: {group.symbol}",
        "",
    ]

    verified = attempted = skipped = unverified = 0

    for account, row in group.members:
        route = group.instrument

        size = decimal_value(field_value(row, "size"))
        entry = decimal_value(field_value(row, "entry_price"))

        if (
            not route
            or route != group.symbol
            or field_value(row, "symbol") != route
            or size is None
            or not size.is_finite()
            or abs(size) <= 0
            or entry is None
            or not entry.is_finite()
            or entry <= 0
            or group.side not in {"buy", "sell"}
        ):
            skipped += 1

            _emit_management_progress(
                progress, account, "skipped"
            )

            lines.append(
                f"⚠️ {account_name(account)}: "
                "Confirmed position scope incomplete; skipped."
            )
            continue

        expected = type(group)(
            group.symbol,
            group.instrument,
            group.side,
            [(account, row)],
        )

        request = account.request(
            exchange, "close_position"
        )

        request.update({
            "symbol": route,
            "side": group.side,
            "expected_close_side": group.side,
            "expected_close_size": str(abs(size)),
            "expected_close_entry_price": str(entry),
            "confirmed_route_scope": True,
            "dry_run": False,
        })

        _emit_management_progress(
            progress, account, "closing"
        )

        response = None

        try:
            response = desk.execute(request)
        except Exception:
            pass

        data = field_value(response, "data") or {}

        if not isinstance(data, dict):
            data = {}

        scoped_response = (
            data.get("confirmed_route_scope") is True
            and data.get("route") == route
            and field_value(response, "operation") == "close_position"
            and str(field_value(response, "exchange") or "").casefold()
            == exchange.casefold()
            and str(field_value(response, "account") or "").casefold()
            == account.alias.casefold()
        )

        no_write = (
            scoped_response
            and data.get("write_attempted") is False
        )

        if no_write:
            skipped += 1
        else:
            attempted += 1

        action = field_value(response, "position_action")

        done = (
            scoped_response
            and data.get("verification_complete") is True
            and field_value(action, "symbol") == route
            and _agent_verified_full_close(
                response, exchange, account, expected
            )
        )

        if done:
            verified += 1

            _emit_management_progress(
                progress, account, "done"
            )

            lines.append(
                f"✅ {account_name(account)}: "
                "position closed and verified."
            )
            continue

        if not no_write:
            unverified += 1

        _emit_management_progress(
            progress, account,
            "skipped" if no_write else "unverified",
        )

        lines.append(
            f"⚠️ {account_name(account)}: "
            + (
                "position skipped before submission."
                if no_write else "closure not verified."
            )
        )

        code = str(
            field_value(field_value(response, "error"), "code")
            or ""
        )

        if code:
            lines.append(f"Exchange result: {code}")

        failures = [
            item for item in (data.get("dex_failures") or [])
            if isinstance(item, dict)
        ]

        categories = sorted({
            str(item.get("category"))
            for item in failures if item.get("category")
        })

        if categories:
            lines.append(
                "Target route error: " + ", ".join(categories)
            )

        if not no_write:
            remaining = (
                field_value(action, "current_size")
                if scoped_response else None
            )

            if remaining is None:
                lines.append("Remaining position unavailable.")
            else:
                direction = str(
                    field_value(action, "current_side") or ""
                ).upper()

                lines.append(
                    f"Remaining: {remaining} {direction}"
                )

            lines.append("No automatic close retry.")

        flags = [code.upper()] + [
            c.upper() for c in categories
        ]

        if any(
            "RATE_LIMIT" in flag
            or "RATE-LIMIT" in flag
            or "TOO_MANY_REQUESTS" in flag
            or flag in {"429", "HTTP_429"}
            for flag in flags
        ):
            for pending in group.accounts[
                group.accounts.index(account) + 1:
            ]:
                _emit_management_progress(
                    progress, pending, "not_attempted"
                )

            lines.append(
                "⚠️ Rate limit reported. Remaining accounts not attempted."
            )
            break

    lines.extend([
        "",
        f"Verified closed accounts: {verified}/{len(group.accounts)}",
        f"Accounts attempted: {attempted}",
        f"Accounts skipped: {skipped}",
        f"Accounts unverified: {unverified}",
    ])

    if verified != len(group.accounts):
        lines.append("⚠️ Refresh positions before retrying.")

    return "\n".join(lines)


def execute_full_close(desk, exchange, group, *, progress=None):
    if (
        exchange.lower() == "hyperliquid"
        and _scoped_management_available(
            desk, exchange, "close_position"
        )
    ):
        return _execute_scoped_full_close(
            desk, exchange, group, progress=progress
        )

    lines = [
        "Close Positions Result",
        "",
        f"Exchange: {exchange}",
        f"Instrument: {group.symbol}",
        "",
    ]

    verified = 0
    attempted = 0
    skipped = 0
    unverified = 0

    for account, row in group.members:
        _emit_management_progress(
            progress, account, "revalidating"
        )

        expected = type(group)(
            group.symbol,
            group.instrument,
            group.side,
            [(account, row)],
        )

        def valid_preflight(snapshot):
            if snapshot.position_failures:
                return False

            candidates = close_instrument_groups(
                snapshot, expected
            )

            if len(candidates) != 1:
                return False

            current = candidates[0]

            if position_key(current) != position_key(expected):
                return False

            try:
                validate_group(snapshot, current)
            except ValueError:
                return False

            return (
                position_fingerprint(current)
                == position_fingerprint(expected)
            )

        fresh = close_read_retry(
            desk, exchange, account, valid_preflight,
            retry_on_mismatch=False,
        )

        if fresh is None or not valid_preflight(fresh):
            skipped += 1
            _emit_management_progress(
                progress, account, "skipped"
            )

            lines.append(
                f"⚠️ {account_name(account)}: "
                "position changed or unavailable; skipped."
            )

            if fresh is None or fresh.position_failures:
                lines.append(
                    "Position coverage is incomplete."
                )

            continue

        request = account.request(
            exchange, "close_position"
        )

        request.update({
            "symbol": group.symbol,
            "side": group.side,
            "dry_run": False,
        })

        if exchange.lower() == "hyperliquid":
            request.update({
                "expected_close_size": str(
                    abs(decimal_value(
                        field_value(row, "size")
                    ))
                ),
                "expected_close_side": group.side,
            })

        if exchange.lower() == "blinktest":
            request["expected_position_size"] = str(
                abs(decimal_value(field_value(row, "size")))
            )

        tickets = list(
            field_value(row, "tickets") or []
        )

        ticket = field_value(row, "ticket")

        if ticket:
            request["ticket"] = ticket

        if tickets:
            request["tickets"] = tickets

        attempted += 1
        response = None
        response_unknown = False

        # Exactly one close request per account.
        _emit_management_progress(
            progress, account, "closing"
        )

        try:
            response = desk.execute(request)
        except Exception:
            response_unknown = True

        def flat_snapshot(snapshot):
            return (
                not snapshot.position_failures
                and not close_instrument_groups(
                    snapshot, expected
                )
            )

        _emit_management_progress(
            progress, account, "verifying"
        )

        if _agent_verified_full_close(
            response, exchange, account, expected
        ):
            verified += 1

            _emit_management_progress(
                progress, account, "done"
            )

            lines.append(
                f"✅ {account_name(account)}: "
                "position closed and verified."
            )
            continue

        # Only reconcile when authoritative agent verification
        # is unavailable or the exchange is not yet qualified.
        after = close_read_retry(
            desk, exchange, account, flat_snapshot
        )

        if after is not None and flat_snapshot(after):
            verified += 1
            _emit_management_progress(
                progress, account, "done"
            )

            lines.append(
                f"✅ {account_name(account)}: "
                "position closed and verified."
            )

            if (
                response_unknown
                or not getattr(response, "success", False)
            ):
                lines.append(
                    "Flat position independently verified "
                    "despite uncertain submission response."
                )

            continue

        unverified += 1
        _emit_management_progress(
            progress, account, "unverified"
        )

        lines.append(
            f"⚠️ {account_name(account)}: "
            "closure not verified."
        )

        if response_unknown:
            lines.append("Submission response unavailable.")

        error = getattr(response, "error", None)
        code = field_value(error, "code")

        if code:
            lines.append(f"Exchange result: {code}")

        if code == "AGENT_EXCEPTION":
            detail = field_value(error, "message")
            if detail:
                lines.append(
                    "Agent detail: " + str(detail)[:250]
                )

        if after is None or after.position_failures:
            lines.append(
                "Remaining position unavailable."
            )
        else:
            remaining = close_instrument_groups(
                after, expected
            )

            for candidate in remaining:
                for owner, remaining_row in candidate.members:
                    if owner != account:
                        continue

                    size = field_value(
                        remaining_row, "size", "Unknown"
                    )

                    direction = (
                        "LONG" if candidate.side == "buy"
                        else "SHORT"
                    )

                    lines.append(
                        f"Remaining: {size} {direction}"
                    )

        lines.append(
            "No automatic close retry."
        )

    lines.extend([
        "",
        f"Verified closed accounts: "
        f"{verified}/{len(group.accounts)}",
        f"Accounts attempted: {attempted}",
        f"Accounts skipped: {skipped}",
        f"Accounts unverified: {unverified}",
    ])

    if skipped or unverified:
        lines.append(
            "⚠️ Refresh positions before retrying."
        )

    return "\n".join(lines)


def execute_position_operation(
    desk, exchange, accounts, selected,
    confirmation, operation, price=None, *, progress=None
):
    if operation not in OPERATIONS:
        return "Unsupported position operation."

    # Protection jobs use worker threads whose desk requests
    # acquire runtime coordination independently. Holding the
    # execution lock here would deadlock those workers.
    ownership = (
        get_runtime().operation()
        if operation == "close_position"
        else nullcontext()
    )

    _emit_management_progress(
        progress, None, "waiting_lock"
    )

    with ownership:
        try:
            if operation not in desk.capabilities(exchange):
                raise ValueError(
                    "Operation unavailable for this exchange."
                )

            if discover_accounts(desk, exchange) != accounts:
                raise ValueError(
                    "Account selection changed."
                )

            targets = confirmed_accounts(
                accounts, selected
            )

            # Preserve the original account-identity safeguard
            # even though we are reading only confirmed accounts.
            for target in targets:
                aliases = [
                    account for account in accounts
                    if account.alias.casefold()
                    == target.alias.casefold()
                ]

                if len(aliases) != 1 or aliases[0] != target:
                    raise ValueError("Ambiguous account identity.")

            # Reuse the confirmed aggregate.
            # The close/protection engine performs its own
            # targeted execution-time safety checks.
            current = selected

            _validate_confirmed_position_group(
                accounts, current
            )

            if position_fingerprint(current) != confirmation:
                raise ValueError(
                    "Confirmation changed. Refresh and confirm again."
                )

            if operation == "close_position":
                return execute_full_close(
                    desk, exchange, current,
                    **({"progress": progress} if progress is not None else {}),
                )

            _emit_management_progress(
                progress, None, "protection_execution"
            )

            return execute_protection(
                desk, exchange, current,
                operation, price,
                **({"progress": progress} if progress is not None else {}),
            )

        except ValueError as exc:
            return f"⚠️ {exc}"

        except Exception:
            return (
                "⚠️ Operation outcome uncertain. "
                "Refresh positions before retrying."
            )
