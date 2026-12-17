"""Shared presentation of authoritative futures ladder plans."""

from decimal import Decimal

from .ladder_math import ladder_preview_indices


def exact_number(value):
    """Thousands separators without rounding or float conversion."""
    if value is None or value == "":
        return "—"

    number = Decimal(str(value))

    if not number.is_finite():
        raise ValueError("Invalid presentation number")

    return format(number, ",f")



def ladder_order_rows(children):
    """Sample exact prepared children."""
    rows = []
    previous = -1

    for index in ladder_preview_indices(len(children)):
        if previous >= 0 and index > previous + 1:
            rows.append({"gap": True})

        child = children[index]

        rows.append({
            "order": index + 1,
            "price": exact_number(child["price"]),
            "size": exact_number(child["size"]),
        })

        previous = index

    return rows


def ladder_presentation(
    plan,
    request,
    instrument_info=None,
    exchange_label=None,
    distribution_label=None,
):
    """Build display-only data from the exact confirmed plan."""
    info = instrument_info or {}
    instrument = plan["instrument"]
    children = plan["children"]

    base = str(
        instrument.get("volume_unit")
        or info.get("base_asset")
        or info.get("base_currency")
        or info.get("base")
        or info.get("currency_base")
        or instrument.get("base_asset")
        or instrument.get("base_currency")
        or instrument.get("base")
        or ""
    )

    quote = str(
        instrument.get("quote_asset")
        or instrument.get("quote_currency")
        or info.get("quote_asset")
        or info.get("quote_currency")
        or info.get("quote")
        or info.get("currency_quote")
        or instrument.get("quote")
        or ""
    )

    def with_unit(value, unit):
        return f"{exact_number(value)} {unit}".rstrip()

    distribution = distribution_label or {
        "uniform": "Uniform",
        "half_gaussian": "Half Gaussian",
        "gaussian": "Gaussian",
    }.get(plan["distribution"], plan["distribution"])

    side = plan["side"]
    direction = "🔵" if side == "buy" else "🔴"

    symbol = plan["symbol"]

    if base and symbol.upper() in {
        base.upper() + "-PERP",
        base.upper() + "-USD",
        base.upper() + "-USDC",
        base.upper() + "-USDT",
    }:
        symbol = base

    fields = [
        ("Orders", str(plan["order_count"])),
        (
            "Requested volume",
            with_unit(plan["requested_volume"], base),
        ),
        (
            "Allocated volume",
            with_unit(plan["allocated_volume"], base),
        ),
    ]

    if Decimal(str(plan["unallocated_volume"])) > 0:
        fields.append((
            "Unallocated volume",
            with_unit(plan["unallocated_volume"], base),
        ))

    fields.extend([
        (
            "Minimum notional",
            with_unit(instrument.get("minimum_notional"), quote),
        ),
        (
            "Size increment",
            exact_number(instrument.get("size_increment")),
        ),
        (
            "Price increment",
            exact_number(instrument.get("price_increment")),
        ),
    ])

    rows = ladder_order_rows(children)

    return {
        "exchange": str(
            exchange_label or request.get("exchange") or ""
        ),
        "account": str(request.get("account") or ""),
        "symbol": symbol,
        "side": side,
        "direction": direction,
        "distribution": distribution,
        "price_range": (
            exact_number(request["start_price"])
            + " → "
            + exact_number(request["end_price"])
        ),
        "volume_unit": base,
        "quote_unit": quote,
        "fields": fields,
        "rows": rows,
    }


def ladder_confirmation_text(summary):
    """Render the shared presentation for Telegram."""
    lines = [
        "⚠️ Confirm Ladder",
        "",
        (
            f"Exchange/Account: {summary['exchange']}"
            f" / {summary['account']}"
        ),
        (
            f"{summary['direction']} {summary['symbol']}"
            f" {summary['distribution']}"
        ),
        f"Price range: {summary['price_range']}",
        "",
    ]

    lines.extend(
        f"{label}: {value}"
        for label, value in summary["fields"]
    )

    lines.extend(["", "Order | Price | Size"])

    for row in summary["rows"]:
        if row.get("gap"):
            lines.append("...")
        else:
            lines.append(
                f"{row['order']} | "
                f"{row['price']} | "
                f"{row['size']}"
            )

    lines.extend(["", "✓ Centralized ladder validated"])

    return "\n".join(lines)


def spot_ladder_presentation(
    plan, request, instrument_info=None
):
    """Display prepared spot children without recalculation."""
    from .ladder_math import ladder_distribution_label

    info = instrument_info or {}
    side = str(request["side"]).lower()

    base = str(
        info.get("display_base")
        or info.get("base")
        or info.get("baseAsset")
        or plan.get("base")
        or "BASE"
    ).upper()

    quote = str(
        info.get("display_quote")
        or info.get("quote")
        or info.get("quoteAsset")
        or plan.get("quote")
        or "QUOTE"
    ).upper()

    unit = quote if side == "buy" else base

    def amount(value, currency):
        return f"{exact_number(value)} {currency}"

    allocated = (
        plan["total_notional"]
        if side == "buy"
        else plan["total_size"]
    )

    fields = [
        ("Orders", str(len(plan["children"]))),
        ("Requested volume",
         amount(request["total_amount"], unit)),
        ("Allocated volume",
         amount(allocated, unit)),
    ]

    if side == "buy":
        fields.append((
            "Total quantity",
            amount(plan["total_size"], base),
        ))

    for label, keys, currency in (
        ("Minimum notional",
         ("minimum_notional", "min_notional"), quote),
        ("Size increment",
         ("size_increment", "size_step", "lot_size"), base),
        ("Price increment",
         ("price_increment", "price_tick", "tick_size"), quote),
    ):
        value = next(
            (
                info[key] for key in keys
                if info.get(key) not in (None, "")
            ),
            None,
        )

        fields.append((
            label,
            amount(value, currency)
            if value is not None else "—",
        ))

    for key, label, currency in (
        ("available", "Available", unit),
        ("unused_amount", "Unused amount", unit),
        ("vwap", "VWAP", quote),
    ):
        if plan.get(key) is not None:
            fields.append((
                label, amount(plan[key], currency)
            ))

    return {
        "exchange": str(request.get("exchange") or ""),
        "account": str(request.get("account") or ""),
        "symbol": f"{base}/{quote}",
        "side": side,
        "direction": "🔵" if side == "buy" else "🔴",
        "distribution": ladder_distribution_label(
            request["distribution"]
        ),
        "price_range": (
            exact_number(request["start_price"])
            + " → "
            + exact_number(request["end_price"])
            + " " + quote
        ),
        "volume_unit": base,
        "quote_unit": quote,
        "fields": fields,
        "rows": ladder_order_rows(plan["children"]),
    }
