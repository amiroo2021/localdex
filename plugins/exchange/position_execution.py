from contextlib import nullcontext
"""Confirmed exchange-scoped position management."""

import uuid

from decimal import Decimal

from plugins.exchange.service import (
    account_name,
    collect_positions_orders,
    decimal_value,
    discover_accounts,
    field_value,
    normalized_side,
    position_fingerprint,
)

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
        or price <= 0
    ):
        raise ValueError("Enter a positive, finite price.")

    return price


def validate_group(snapshot, group):
    if snapshot.position_failures:
        raise ValueError("Position coverage is incomplete.")

    if group is None or not group.members:
        raise ValueError("Position group no longer exists.")

    if group.side not in {"buy", "sell"}:
        raise ValueError("Unknown position direction.")

    seen = set()

    for account, row in group.members:
        if account.chain:
            raise ValueError(
                "Chain-specific position management "
                "requires the account-level wizard."
            )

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
    desk, exchange, group, operation, price
):
    plan = prepare_protection_plan(
        desk, exchange, group, operation, price
    )

    result = run_protection_job(
        desk,
        plan,
        job_id=uuid.uuid4().hex,
        max_concurrency=1,
    )

    lines = [
        OPERATIONS[operation] + " Result",
        "",
        f"Exchange: {exchange}",
        f"Instrument: {group.symbol}",
        f"Price: {price}",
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


def execute_full_close(desk, exchange, group):
    lines = [
        "Close Positions Result",
        "",
        f"Exchange: {exchange}",
        f"Instrument: {group.symbol}",
        "",
    ]

    verified = 0

    for account, row in group.members:
        fresh = collect_positions_orders(
            desk, exchange, [account]
        )

        current = matching_group(fresh, group)

        expected = type(group)(
            group.symbol,
            group.instrument,
            group.side,
            [(account, row)],
        )

        if (
            fresh.position_failures
            or current is None
            or position_fingerprint(current)
            != position_fingerprint(expected)
        ):
            lines.append(
                f"⚠️ {account_name(account)}: "
                "position changed; execution stopped."
            )
            break

        request = account.request(
            exchange, "close_position"
        )

        request.update({
            "symbol": group.symbol,
            "side": group.side,
            "dry_run": False,
        })

        tickets = list(
            field_value(row, "tickets") or []
        )

        ticket = field_value(row, "ticket")

        if ticket:
            request["ticket"] = ticket

        if tickets:
            request["tickets"] = tickets

        try:
            response = desk.execute(request)
        except Exception:
            lines.append(
                f"⚠️ {account_name(account)}: "
                "execution outcome unknown; stopped."
            )
            break

        after = collect_positions_orders(
            desk, exchange, [account]
        )

        remaining = matching_group(after, group)

        if (
            response.success
            and not after.position_failures
            and remaining is None
        ):
            verified += 1

            lines.append(
                f"✅ {account_name(account)}: "
                "position closed and verified."
            )
        else:
            lines.append(
                f"⚠️ {account_name(account)}: "
                "closure not verified; execution stopped."
            )
            break

    lines.extend([
        "",
        f"Verified closed accounts: "
        f"{verified}/{len(group.accounts)}",
    ])

    return "\n".join(lines)


def execute_position_operation(
    desk, exchange, accounts, selected,
    confirmation, operation, price=None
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

            snapshot = collect_positions_orders(
                desk, exchange, accounts
            )

            current = matching_group(snapshot, selected)

            validate_group(snapshot, current)

            if position_fingerprint(current) != confirmation:
                raise ValueError(
                    "Positions changed. Refresh and confirm again."
                )

            if operation == "close_position":
                return execute_full_close(
                    desk, exchange, current
                )

            return execute_protection(
                desk, exchange, current,
                operation, price,
            )

        except ValueError as exc:
            return f"⚠️ {exc}"

        except Exception:
            return (
                "⚠️ Operation outcome uncertain. "
                "Refresh positions before retrying."
            )
