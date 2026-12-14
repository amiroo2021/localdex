"""Shared ladder mathematics for futures and spot trading."""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Sequence, Tuple


def ladder_distribution_weights(order_count: int, distribution: str) -> List[Decimal]:
    if order_count <= 0:
        return []
    distribution_key = str(distribution or "").strip().lower()
    if distribution_key == "uniform":
        return [Decimal("1")] * order_count
    if distribution_key not in {"half_gaussian", "gaussian"}:
        raise ValueError("UNSUPPORTED_DISTRIBUTION")
    if order_count == 1:
        return [Decimal("1")]
    weights: List[Decimal] = []
    span = Decimal(order_count - 1)
    for index in range(order_count):
        if distribution_key == "half_gaussian":
            # START = smallest; END = largest, for BUY and SELL.
            z = Decimal("3") * (span - Decimal(index)) / span
        else:
            # Symmetric full Gaussian, sigma=1, range [-3, +3].
            z = Decimal("3") * Decimal(2 * index - (order_count - 1)) / span
        weight = math.exp(-(float(z) ** 2) / 2.0)
        weights.append(Decimal(str(weight)))
    return weights


def quantize_to_increment(value: Decimal, increment: Decimal) -> Decimal:
    if increment <= 0:
        raise ValueError("INVALID_INCREMENT")
    units = (value / increment).to_integral_value(rounding=ROUND_HALF_UP)
    return units * increment


def allocate_ladder_sizes(
    total_volume: Decimal,
    order_count: int,
    increment: Decimal,
    distribution: str,
) -> Tuple[List[Decimal], Decimal]:
    if increment <= 0:
        raise ValueError("INVALID_INCREMENT")
    # Never allocate more underlying asset than requested.
    total_units = int((total_volume / increment).to_integral_value(rounding=ROUND_DOWN))
    if total_units < order_count:
        raise ValueError("INSUFFICIENT_VOLUME_FOR_ORDER_COUNT")
    weights = ladder_distribution_weights(order_count, distribution)
    if not weights:
        raise ValueError("INVALID_ORDER_COUNT")
    total_weight = sum(weights, Decimal("0"))
    if total_weight <= 0:
        raise ValueError("INVALID_DISTRIBUTION")
    raw_units = [Decimal(total_units) * weight / total_weight for weight in weights]
    base_units = [int(unit.to_integral_value(rounding=ROUND_DOWN)) for unit in raw_units]
    residual = total_units - sum(base_units)
    remainders = [raw_units[index] - Decimal(base_units[index]) for index in range(order_count)]
    allocation = list(base_units)
    if residual > 0:
        order_indices = sorted(range(order_count), key=lambda index: (remainders[index], -index), reverse=True)
        for index in order_indices[:residual]:
            allocation[index] += 1
    # Preserve every requested child when precision would otherwise
    # produce zero-volume orders.
    if any(units == 0 for units in allocation):
        remaining = total_units - order_count
        raw_units = [
            Decimal(remaining) * weight / total_weight
            for weight in weights
        ]
        floors = [
            int(unit.to_integral_value(rounding=ROUND_DOWN))
            for unit in raw_units
        ]
        allocation = [1 + units for units in floors]
        residual = total_units - sum(allocation)
        order_indices = sorted(
            range(order_count),
            key=lambda i: (raw_units[i] - Decimal(floors[i]), -i),
            reverse=True,
        )
        for index in order_indices[:residual]:
            allocation[index] += 1

    sizes = [Decimal(units) * increment for units in allocation]
    return sizes, Decimal(total_units) * increment


def ladder_quantity_bounds(
    prices: Sequence[Decimal],
    size_increment: Decimal,
    min_qty: Decimal = Decimal("0"),
    max_qty: Decimal = Decimal("0"),
    min_notional: Decimal = Decimal("0"),
) -> Tuple[List[int], List[int | None]]:
    """Return per-child minimum and maximum integer quantity units.

    A maximum quantity of zero means no supplied maximum.
    All quantities must use the same underlying asset units.
    """
    from fractions import Fraction
    from math import ceil, floor

    if not size_increment.is_finite() or size_increment <= 0:
        raise ValueError("INVALID_SIZE_INCREMENT")

    for value in (min_qty, max_qty, min_notional):
        if not value.is_finite() or value < 0:
            raise ValueError("INVALID_QUANTITY_CONSTRAINT")

    if not prices:
        raise ValueError("INVALID_PRICE_LADDER")

    step = Fraction(size_increment)

    maximum = None
    if max_qty > 0:
        maximum = floor(Fraction(max_qty) / step)

    lower = []
    upper = []

    for price in prices:
        if not price.is_finite() or price <= 0:
            raise ValueError("INVALID_CHILD_PRICE")

        # Exact arithmetic prevents division rounding
        # from hiding a minimum-notional deficit.
        minimum = max(
            1,
            ceil(Fraction(min_qty) / step),
            ceil(
                Fraction(min_notional)
                / (Fraction(price) * step)
            ),
        )

        if maximum is not None and minimum > maximum:
            raise ValueError("INCOMPATIBLE_QUANTITY_CONSTRAINTS")

        lower.append(minimum)
        upper.append(maximum)

    return lower, upper


def ladder_shape_valid(
    units: Sequence[int],
    distribution: str,
) -> bool:
    """Validate final distribution shape in integer quantity units."""
    distribution = str(distribution or "").strip().lower()

    if distribution not in {
        "uniform", "half_gaussian", "gaussian"
    }:
        raise ValueError("UNSUPPORTED_DISTRIBUTION")

    if not units or any(
        not isinstance(v, int) or v <= 0 for v in units
    ):
        return False

    if distribution == "uniform":
        return max(units) - min(units) <= 1

    if distribution == "half_gaussian":
        return all(
            a <= b for a, b in zip(units, units[1:])
        )

    n = len(units)
    left = (n - 1) // 2
    right = n // 2

    increasing = all(
        units[i] <= units[i + 1]
        for i in range(left)
    )

    decreasing = all(
        units[i] >= units[i + 1]
        for i in range(right, n - 1)
    )

    symmetric = all(
        abs(a - b) <= 1
        for a, b in zip(units, reversed(units))
    )

    return increasing and decreasing and symmetric


def _prepare_ladder_shape_bounds(lower, upper, distribution):
    """Propagate quantity bounds through distribution constraints."""
    n = len(lower)
    lower = list(lower)
    upper = list(upper)

    # Shape relationships: units[a] <= units[b] + tolerance.
    edges = []

    if distribution == "half_gaussian":
        edges.extend(
            (i, i + 1, 0)
            for i in range(n - 1)
        )

    elif distribution == "gaussian":
        left = (n - 1) // 2
        right = n // 2

        edges.extend(
            (i, i + 1, 0)
            for i in range(left)
        )

        edges.extend(
            (i + 1, i, 0)
            for i in range(right, n - 1)
        )

        for i in range(n // 2):
            j = n - 1 - i
            edges.extend([
                (i, j, 1),
                (j, i, 1),
            ])

    elif distribution == "uniform":
        # All quantities must differ by at most one unit.
        floor = max(lower) - 1
        ceiling = min(upper) + 1

        lower = [max(v, floor) for v in lower]
        upper = [min(v, ceiling) for v in upper]

    # Propagate exchange constraints through the shape.
    for _ in range(n):
        changed = False

        for a, b, tolerance in edges:
            required = lower[a] - tolerance
            allowed = upper[b] + tolerance

            if lower[b] < required:
                lower[b] = required
                changed = True

            if upper[a] > allowed:
                upper[a] = allowed
                changed = True

        if not changed:
            break

    if any(lo > hi for lo, hi in zip(lower, upper)):
        raise ValueError("INCOMPATIBLE_LADDER_CONSTRAINTS")

    return lower, upper, edges


def _ladder_weighted_candidate(scale, weights, lower, upper, edges):
    """Build a proportional candidate within propagated bounds."""
    n = len(weights)
    units = [
        max(lo, min(hi, int(scale * weight)))
        for lo, hi, weight in zip(lower, upper, weights)
    ]

    for _ in range(n):
        changed = False

        for a, b, tolerance in edges:
            required = units[a] - tolerance

            if units[b] < required:
                units[b] = required
                changed = True

        if not changed:
            break

    return units



def allocate_constrained_ladder_sizes(
    prices: Sequence[Decimal],
    total_volume: Decimal,
    size_increment: Decimal,
    distribution: str,
    min_qty: Decimal = Decimal("0"),
    max_qty: Decimal = Decimal("0"),
    min_notional: Decimal = Decimal("0"),
) -> List[Decimal]:
    """Allocate base quantity with exchange and shape constraints.

    Preserve the original allocation whenever it is valid.
    Otherwise redistribute using the original distribution weights.
    """
    from fractions import Fraction
    from math import ceil, floor

    distribution = str(distribution or "").strip().lower()

    if not total_volume.is_finite() or total_volume <= 0:
        raise ValueError("INVALID_TOTAL_VOLUME")

    lower, upper = ladder_quantity_bounds(
        prices, size_increment,
        min_qty, max_qty, min_notional,
    )

    n = len(prices)

    weights = ladder_distribution_weights(n, distribution)

    requested_units = (
        Fraction(total_volume) / Fraction(size_increment)
    )

    total_units = floor(requested_units)

    # Allow unavoidable exchange precision rounding.
    # Apply the 0.1% tolerance to the rounded quantity.
    minimum_units = ceil(
        total_units * Fraction(999, 1000)
    )

    if total_units < sum(lower):
        raise ValueError("INSUFFICIENT_LADDER_VOLUME")

    upper = [
        total_units if value is None else min(value, total_units)
        for value in upper
    ]

    def valid(units):
        return (
            len(units) == n
            and minimum_units <= sum(units) <= total_units
            and all(
                lo <= u <= hi
                for u, lo, hi in zip(units, lower, upper)
            )
            and ladder_shape_valid(units, distribution)
        )

    # Fast path: do not alter an already valid allocation.
    original, _ = allocate_ladder_sizes(
        total_volume, n, size_increment, distribution
    )

    original_units = [
        int(value / size_increment)
        for value in original
    ]

    if valid(original_units):
        return original

    lower, upper, edges = _prepare_ladder_shape_bounds(
        lower, upper, distribution
    )

    if sum(lower) > total_units:
        raise ValueError("INSUFFICIENT_LADDER_VOLUME")

    if sum(upper) < minimum_units:
        raise ValueError("LADDER_MAXIMUM_VOLUME_EXCEEDED")

    # Use the largest permissible allocation when
    # exchange maximums prevent the exact requested total.
    total_units = min(total_units, sum(upper))

    def candidate(scale):
        return _ladder_weighted_candidate(
            scale, weights, lower, upper, edges
        )

    # Find a proportional allocation within the quantity budget.
    low = Decimal("0")
    high = Decimal(total_units + 1) / min(weights)

    units = list(lower)

    for _ in range(100):
        middle = (low + high) / 2
        proposed = candidate(middle)

        if sum(proposed) <= total_units:
            units = proposed
            low = middle
        else:
            high = middle

        if middle == low == high:
            break

    # Allocate residual integer units without breaking the shape.
    remaining = total_units - sum(units)

    while remaining > 0:
        eligible = []

        for i in range(n):
            if units[i] >= upper[i]:
                continue

            trial = list(units)
            trial[i] += 1

            if not ladder_shape_valid(trial, distribution):
                continue

            eligible.append(i)

        if not eligible:
            if valid(units):
                break

            raise ValueError("LADDER_REDISTRIBUTION_FAILED")

        i = max(
            eligible,
            key=lambda j: (
                low * weights[j] - units[j],
                weights[j],
                j,
            ),
        )

        units[i] += 1
        remaining -= 1

    if not valid(units):
        raise ValueError("INVALID_FINAL_LADDER_ALLOCATION")

    return [
        Decimal(value) * size_increment
        for value in units
    ]



def allocate_constrained_quote_sizes(
    prices: Sequence[Decimal],
    total_quote_budget: Decimal,
    size_increment: Decimal,
    distribution: str,
    min_qty: Decimal = Decimal("0"),
    max_qty: Decimal = Decimal("0"),
    min_notional: Decimal = Decimal("0"),
) -> List[Decimal]:
    """Allocate base quantities within a fixed quote-currency budget."""
    from fractions import Fraction

    distribution = str(distribution or "").strip().lower()

    if (
        not total_quote_budget.is_finite()
        or total_quote_budget <= 0
    ):
        raise ValueError("INVALID_QUOTE_BUDGET")

    lower, upper = ladder_quantity_bounds(
        prices,
        size_increment,
        min_qty,
        max_qty,
        min_notional,
    )

    n = len(prices)
    weights = ladder_distribution_weights(n, distribution)

    budget = Fraction(total_quote_budget)

    costs = [
        Fraction(price) * Fraction(size_increment)
        for price in prices
    ]

    def cost(units):
        return sum(
            (u * c for u, c in zip(units, costs)),
            Fraction(0),
        )

    upper = [
        int(budget // c)
        if hi is None
        else min(hi, int(budget // c))
        for hi, c in zip(upper, costs)
    ]

    if cost(lower) > budget:
        raise ValueError("INSUFFICIENT_LADDER_QUOTE_BUDGET")

    lower, upper, edges = _prepare_ladder_shape_bounds(
        lower, upper, distribution
    )

    if cost(lower) > budget:
        raise ValueError("INSUFFICIENT_LADDER_QUOTE_BUDGET")

    def valid(units):
        return (
            len(units) == n
            and cost(units) <= budget
            and all(
                lo <= u <= hi
                for u, lo, hi in zip(units, lower, upper)
            )
            and ladder_shape_valid(units, distribution)
        )

    # Find the largest affordable proportional allocation.
    low = Decimal("0")
    high = Decimal(max(upper) + 1) / min(weights)
    units = list(lower)

    for _ in range(100):
        middle = (low + high) / 2

        proposed = _ladder_weighted_candidate(
            middle, weights, lower, upper, edges
        )

        if cost(proposed) <= budget:
            units = proposed
            low = middle
        else:
            high = middle

        if middle == low == high:
            break

    # Spend affordable residual quote without breaking the shape.
    remaining = budget - cost(units)

    while remaining >= min(costs):
        eligible = []

        for i in range(n):
            if units[i] >= upper[i]:
                continue

            if costs[i] > remaining:
                continue

            trial = list(units)
            trial[i] += 1

            if ladder_shape_valid(trial, distribution):
                eligible.append(i)

        if not eligible:
            break

        i = max(
            eligible,
            key=lambda j: (
                low * weights[j] - units[j],
                weights[j],
                j,
            ),
        )

        units[i] += 1
        remaining -= costs[i]

    if not valid(units):
        raise ValueError("INVALID_FINAL_QUOTE_ALLOCATION")

    # Permit 0.1% underallocation plus one unavoidable
    # quote-cost increment.
    tolerance = budget / 1000 + max(costs)

    if remaining > tolerance:
        raise ValueError("LADDER_QUOTE_UNDERALLOCATION")

    return [
        Decimal(value) * size_increment
        for value in units
    ]



def build_ladder_prices(
    start_price: Decimal,
    end_price: Decimal,
    order_count: int,
    price_increment: Decimal = Decimal("0"),
    *,
    max_significant_figures: int | None = None,
    max_decimal_places: int | None = None,
    allow_integer_prices: bool = True,
    allow_duplicate_prices: bool = True,
    rounding: str = "nearest",
    single_order: str = "midpoint",
    price_tick_tiers=None,
) -> List[Decimal]:
    """Generate linear prices within the requested range.

    Duplicate prices are allowed by default.
    Exchange precision is applied before quantity allocation.
    """
    from fractions import Fraction
    from math import ceil, floor, lcm

    if (
        not start_price.is_finite()
        or not end_price.is_finite()
        or start_price <= 0
        or end_price <= 0
    ):
        raise ValueError("INVALID_PRICE_RANGE")

    if order_count <= 0:
        raise ValueError("INVALID_ORDER_COUNT")

    if (
        not price_increment.is_finite()
        or price_increment < 0
    ):
        raise ValueError("INVALID_PRICE_INCREMENT")

    if max_significant_figures is not None:
        if max_significant_figures <= 0:
            raise ValueError("INVALID_SIGNIFICANT_FIGURES")

    if max_decimal_places is not None:
        if max_decimal_places < 0:
            raise ValueError("INVALID_DECIMAL_PLACES")

    if rounding not in {"nearest", "down"}:
        raise ValueError("INVALID_PRICE_ROUNDING")

    if single_order not in {"start", "midpoint"}:
        raise ValueError("INVALID_SINGLE_ORDER_MODE")

    lower = min(start_price, end_price)
    upper = max(start_price, end_price)

    def common_increment(a, b):
        if a == 0:
            return b
        if b == 0:
            return a

        a, b = Fraction(a), Fraction(b)
        denominator = lcm(a.denominator, b.denominator)

        ai = int(a * denominator)
        bi = int(b * denominator)

        return Decimal(lcm(ai, bi)) / Decimal(denominator)

    tiers = normalize_price_tick_tiers(price_tick_tiers)

    base_tick = price_increment

    if max_decimal_places is not None:
        base_tick = common_increment(
            base_tick,
            Decimal("1").scaleb(-max_decimal_places),
        )

    def valid(price):
        if price <= 0 or not lower <= price <= upper:
            return False

        if base_tick > 0:
            if Fraction(price) % Fraction(base_tick):
                return False

        if tiers:
            tier_tick = price_tick_for_value(
                price, tiers, base_tick
            )
            if Fraction(price) % Fraction(tier_tick):
                return False

        if max_significant_figures is None:
            return True

        if (
            allow_integer_prices
            and price == price.to_integral_value()
        ):
            return True

        return (
            len(price.normalize().as_tuple().digits)
            <= max_significant_figures
        )

    def normalize(raw):
        if valid(raw):
            return raw

        ticks = {base_tick}

        if max_significant_figures is not None:
            for exponent in (
                raw.adjusted() - 1,
                raw.adjusted(),
                raw.adjusted() + 1,
            ):
                quantum = Decimal("1").scaleb(
                    exponent - max_significant_figures + 1
                )
                ticks.add(
                    common_increment(base_tick, quantum)
                )

            if allow_integer_prices:
                ticks.add(
                    common_increment(base_tick, Decimal("1"))
                )

        candidates = set()

        if tiers:
            band_lower = Decimal("0")

            for band_upper, tier_tick in tiers:
                band_tick = common_increment(
                    base_tick, tier_tick
                )

                band_ticks = {
                    common_increment(tick, band_tick)
                    for tick in ticks
                }

                for tick in band_ticks:
                    if tick <= 0:
                        continue

                    low = max(lower, band_lower)
                    high = upper

                    if band_upper is not None:
                        high = min(high, band_upper)

                    if low > high:
                        continue

                    target = min(max(raw, low), high)

                    ratio = Fraction(target) / Fraction(tick)

                    units = {
                        floor(ratio),
                        ceil(ratio),
                        ceil(Fraction(low) / Fraction(tick)),
                        floor(Fraction(high) / Fraction(tick)),
                    }

                    if band_upper is not None:
                        units.add(
                            ceil(
                                Fraction(band_upper)
                                / Fraction(tick)
                            ) - 1
                        )

                    for unit in units:
                        candidate = Decimal(unit) * tick

                        if candidate < band_lower:
                            continue

                        if (
                            band_upper is not None
                            and candidate >= band_upper
                        ):
                            continue

                        if valid(candidate):
                            candidates.add(candidate)

                if band_upper is not None:
                    band_lower = band_upper

        for tick in ticks:
            if tick <= 0:
                continue

            ratio = Fraction(raw) / Fraction(tick)

            for units in (floor(ratio), ceil(ratio)):
                candidate = Decimal(units) * tick

                if valid(candidate):
                    candidates.add(candidate)

        if not candidates:
            raise ValueError(
                "NO_VALID_PRICE_LEVEL_INSIDE_RANGE"
            )

        if rounding == "down":
            below = [p for p in candidates if p <= raw]

            if below:
                return max(below)

            return min(candidates)

        return min(
            candidates,
            key=lambda p: (abs(p - raw), -p),
        )

    if order_count == 1:
        raw_prices = [
            start_price
            if single_order == "start"
            else (start_price + end_price) / 2
        ]
    else:
        raw_prices = [
            start_price
            + (end_price - start_price)
            * Decimal(i) / Decimal(order_count - 1)
            for i in range(order_count)
        ]

        raw_prices[0] = start_price
        raw_prices[-1] = end_price

    prices = [normalize(raw) for raw in raw_prices]

    if start_price <= end_price:
        prices.sort()
    else:
        prices.sort(reverse=True)

    if not allow_duplicate_prices:
        if len(set(prices)) != order_count:
            raise ValueError("DUPLICATE_LADDER_PRICES")

    return prices


def build_ladder_prices_linear(
    start_price: Decimal,
    end_price: Decimal,
    order_count: int,
    price_increment: Decimal,
) -> List[Decimal]:
    """Compatibility interface for futures price grids."""
    if order_count <= 0:
        return []

    return build_ladder_prices(
        start_price,
        end_price,
        order_count,
        price_increment,
        rounding="nearest",
        single_order="midpoint",
        allow_duplicate_prices=True,
    )


def ladder_vwap(children: Sequence[dict]) -> Decimal:
    """VWAP from FINAL child price × size."""
    notional = Decimal("0")
    total = Decimal("0")
    for child in children:
        px = Decimal(str(child["price"]))
        sz = Decimal(str(child["size"]))
        notional += px * sz
        total += sz
    if total == 0:
        return Decimal("0")
    return notional / total


def build_ladder_children(
    *,
    side: str,
    distribution: str,
    order_count: int,
    total_volume: Decimal,
    start_price: Decimal,
    end_price: Decimal,
    size_increment: Decimal,
    price_increment: Decimal,
) -> Tuple[List[dict], Decimal, Decimal]:
    """Return (children[{price,size}], total_size, vwap)."""
    side_n = str(side or "").strip().lower()
    if side_n == "buy" and end_price >= start_price:
        raise ValueError("INVALID_LADDER_DIRECTION")
    if side_n == "sell" and end_price <= start_price:
        raise ValueError("INVALID_LADDER_DIRECTION")
    prices = build_ladder_prices_linear(start_price, end_price, order_count, price_increment)
    sizes, submitted = allocate_ladder_sizes(total_volume, order_count, size_increment, distribution)
    children: List[dict] = []
    for price, size in zip(prices, sizes):
        if size <= 0:
            raise ValueError("INVALID_ZERO_VOLUME_CHILD")
        children.append(
            {
                "price": format(price.normalize(), "f"),
                "size": format(size.normalize(), "f"),
            }
        )
    if not children:
        raise ValueError("INVALID_LADDER_REQUEST")
    vwap = ladder_vwap(children)
    return children, submitted, vwap


# === Constraint-aware spot ladder planning ===

_VALID_DISTRIBUTIONS = {"uniform", "half_gaussian", "gaussian"}
_VALID_SIDES = ("BUY", "SELL")


@dataclass
class LadderChild:
    price: Decimal
    size: Decimal
    notional: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        self.notional = self.price * self.size


@dataclass
class LadderPlan:
    side: str
    distribution: str
    children: List[LadderChild] = field(default_factory=list)
    total_size: Decimal = Decimal("0")
    total_notional: Decimal = Decimal("0")
    vwap: Decimal = Decimal("0")
    requested_quote_budget: Decimal | None = None
    notes: List[str] = field(default_factory=list)


def _decimal_step(value: Any) -> Decimal:
    text = str(value or "").strip()
    if not text:
        return Decimal("0")
    try:
        inc = Decimal(text)
    except Exception:  # noqa: BLE001
        return Decimal("0")
    return inc if inc > 0 else Decimal("0")


def _places_increment(value: Any) -> Decimal:
    text = str(value or "").strip()
    if not text:
        return Decimal("0")
    try:
        places = int(text)
    except Exception:  # noqa: BLE001
        return Decimal("0")
    if places < 0:
        return Decimal("0")
    return Decimal("1").scaleb(-places)


def _format_decimal(value: Decimal) -> str:
    if value <= 0:
        return ""
    text = format(value.normalize(), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _price_grid(
    start_price: Decimal,
    end_price: Decimal,
    order_count: int,
    price_tick: Decimal,
) -> List[Decimal]:
    """Compatibility interface for spot price grids."""
    if order_count <= 0:
        return []

    return build_ladder_prices(
        start_price,
        end_price,
        order_count,
        price_tick,
        rounding="down",
        single_order="start",
        allow_duplicate_prices=True,
    )


def _resolve_steps(instrument: Mapping[str, Any]) -> tuple[Decimal, Decimal]:
    size_step = _decimal_step(instrument.get("size_step") or instrument.get("size_increment"))
    if size_step <= 0:
        size_step = _decimal_step(instrument.get("step_size") or instrument.get("baseSizePrecision"))
    if size_step <= 0:
        size_step = _places_increment(instrument.get("baseAssetPrecision"))
    if size_step <= 0:
        raise ValueError("INSTRUMENT_MISSING_SIZE_STEP")
    price_tick = _decimal_step(instrument.get("price_tick") or instrument.get("price_increment"))
    if price_tick <= 0:
        price_tick = _decimal_step(instrument.get("tick_size"))
    if price_tick <= 0:
        price_tick = _places_increment(instrument.get("quotePrecision"))
    if price_tick <= 0:
        price_tick = _places_increment(instrument.get("quoteAssetPrecision"))
    if price_tick <= 0:
        raise ValueError("INSTRUMENT_MISSING_PRICE_TICK")
    return size_step, price_tick


def compute_ladder_with_min_notional(
    *,
    side: str,
    distribution: str,
    start_price: Decimal,
    end_price: Decimal,
    order_count: int,
    instrument: Mapping[str, Any],
    min_notional: Decimal,
    total_volume: Decimal | None = None,
    total_quote_budget: Decimal | None = None,
) -> LadderPlan:
    """Build a deterministic ladder plan. Produces exactly ``order_count``
    children or raises ValueError with a max-valid-child-count message.
    """
    side = str(side or "").strip().upper()
    distribution = str(distribution or "").strip().lower()
    if side not in _VALID_SIDES:
        raise ValueError(f"INVALID_SIDE:{side}")
    if distribution not in _VALID_DISTRIBUTIONS:
        raise ValueError(f"INVALID_DISTRIBUTION:{distribution}")
    if order_count <= 0:
        raise ValueError("INVALID_ORDER_COUNT")
    if total_volume is not None and total_volume <= 0:
        raise ValueError("INVALID_TOTAL_VOLUME")
    if total_quote_budget is not None:
        if side != "BUY":
            raise ValueError("QUOTE_BUDGET_ONLY_FOR_BUY")
        if total_quote_budget <= 0:
            raise ValueError("INVALID_QUOTE_BUDGET")
        if total_volume is not None:
            raise ValueError("CHOOSE_VOLUME_OR_QUOTE_BUDGET")
    if total_volume is None and total_quote_budget is None:
        raise ValueError("MISSING_TOTAL_VOLUME_OR_QUOTE_BUDGET")

    size_step, price_tick = _resolve_steps(instrument)

    if min_notional is None or min_notional <= 0:
        raise ValueError(
            "MISSING_MIN_NOTIONAL: caller must supply min_notional in the "
            "QUOTE asset (exchange-specific; e.g. MEXC spot = 1 USDC/USDT)."
        )

    min_qty = _decimal_step(instrument.get("min_qty"))
    max_qty = _decimal_step(instrument.get("max_qty"))

    prices = build_ladder_prices(
        start_price=start_price,
        end_price=end_price,
        order_count=order_count,
        price_increment=price_tick,
        max_significant_figures=instrument.get(
            "max_significant_figures"
        ),
        max_decimal_places=instrument.get(
            "max_decimal_places"
        ),
        allow_integer_prices=instrument.get(
            "allow_integer_prices", True
        ),
        allow_duplicate_prices=instrument.get(
            "allow_duplicate_prices", True
        ),
        rounding=instrument.get(
            "price_rounding", "down"
        ),
        single_order="start",
    )

    if total_volume is not None:
        sizes = allocate_constrained_ladder_sizes(
            prices=prices,
            total_volume=total_volume,
            size_increment=size_step,
            distribution=distribution,
            min_qty=min_qty,
            max_qty=max_qty,
            min_notional=min_notional,
        )
    else:
        sizes = allocate_constrained_quote_sizes(
            prices=prices,
            total_quote_budget=total_quote_budget,
            size_increment=size_step,
            distribution=distribution,
            min_qty=min_qty,
            max_qty=max_qty,
            min_notional=min_notional,
        )

    children = [
        LadderChild(price=price, size=size)
        for price, size in zip(prices, sizes)
    ]

    # Validate the actual final children, never adjusted summaries.
    if len(children) != order_count:
        raise ValueError("LADDER_ORDER_COUNT_MISMATCH")

    for child in children:
        if child.price <= 0:
            raise ValueError("INVALID_CHILD_PRICE")

        if child.size <= 0:
            raise ValueError("INVALID_CHILD_SIZE")

        if child.size % size_step != 0:
            raise ValueError("INVALID_CHILD_SIZE_INCREMENT")

        if child.price % price_tick != 0:
            raise ValueError("INVALID_CHILD_PRICE_INCREMENT")

        if min_qty > 0 and child.size < min_qty:
            raise ValueError("CHILD_BELOW_MIN_QTY")

        if max_qty > 0 and child.size > max_qty:
            raise ValueError("CHILD_ABOVE_MAX_QTY")

        if child.notional < min_notional:
            raise ValueError("CHILD_BELOW_MIN_NOTIONAL")

    total_size = sum(
        (c.size for c in children), Decimal("0")
    )
    total_notional = sum(
        (c.price * c.size for c in children), Decimal("0")
    )

    if total_volume is not None and total_size > total_volume:
        raise ValueError("LADDER_VOLUME_EXCEEDED")

    if (
        total_quote_budget is not None
        and total_notional > total_quote_budget
    ):
        raise ValueError("LADDER_QUOTE_BUDGET_EXCEEDED")

    vwap = total_notional / total_size

    return LadderPlan(
        side=side,
        distribution=distribution,
        children=children,
        total_size=total_size,
        total_notional=total_notional,
        vwap=vwap,
        requested_quote_budget=total_quote_budget,
        notes=[],
    )


def compute_ladder(
    *,
    side: str,
    distribution: str,
    start_price: Decimal,
    end_price: Decimal,
    order_count: int,
    instrument: Mapping[str, Any],
    total_volume: Decimal | None = None,
    total_quote_budget: Decimal | None = None,
) -> LadderPlan:
    """Backwards-compatible wrapper. Reads ``min_notional`` from the
    resolved instrument dict and forwards to
    :func:`compute_ladder_with_min_notional`. Raises if the instrument
    does not carry ``min_notional``.
    """
    mn = _decimal_step(instrument.get("min_notional"))
    if mn <= 0:
        raise ValueError(
            "MISSING_MIN_NOTIONAL: instrument must carry min_notional in "
            "the QUOTE asset (exchange-specific; e.g. MEXC spot = 1 USDC/USDT)."
        )
    return compute_ladder_with_min_notional(
        side=side,
        distribution=distribution,
        total_volume=total_volume,
        start_price=start_price,
        end_price=end_price,
        order_count=order_count,
        instrument=instrument,
        min_notional=mn,
        total_quote_budget=total_quote_budget,
    )


def plan_as_dict(plan: LadderPlan) -> Dict[str, Any]:
    """JSON-friendly shape used by the wizard preview."""
    return {
        "side": plan.side,
        "distribution": plan.distribution,
        "total_size": _format_decimal(plan.total_size),
        "total_notional": _format_decimal(plan.total_notional),
        "vwap": _format_decimal(plan.vwap),
        "requested_quote_budget": (
            _format_decimal(plan.requested_quote_budget)
            if plan.requested_quote_budget is not None
            else None
        ),
        "notes": list(plan.notes),
        "children": [
            {
                "price": _format_decimal(c.price),
                "size": _format_decimal(c.size),
                "notional": _format_decimal(c.notional),
            }
            for c in plan.children
        ],
    }


def validate_ladder_child_math(
    price,
    quantity,
    *,
    price_increment=0,
    size_increment=0,
    min_qty=0,
    max_qty=0,
    min_notional=0,
    max_significant_figures=None,
    max_decimal_places=None,
    allow_integer_prices=True,
):
    """Validate final ladder values without rounding or modifying them."""
    from decimal import Decimal, InvalidOperation
    from fractions import Fraction

    try:
        price = Decimal(str(price))
        quantity = Decimal(str(quantity))
    except (InvalidOperation, ValueError, TypeError):
        return "INVALID_NUMERIC_VALUE"

    if (
        not price.is_finite()
        or not quantity.is_finite()
        or price <= 0
        or quantity <= 0
    ):
        return "NON_POSITIVE_NUMERIC_VALUE"

    try:
        tick, step, minimum, maximum, notional = [
            Decimal(str(value))
            for value in (
                price_increment,
                size_increment,
                min_qty,
                max_qty,
                min_notional,
            )
        ]

        if any(
            not value.is_finite() or value < 0
            for value in (
                tick, step, minimum, maximum, notional
            )
        ):
            return "INVALID_INSTRUMENT_CONSTRAINTS"

        if maximum > 0 and maximum < minimum:
            return "INVALID_INSTRUMENT_CONSTRAINTS"

        if max_significant_figures is not None:
            max_significant_figures = int(
                max_significant_figures
            )
            if max_significant_figures < 1:
                return "INVALID_INSTRUMENT_CONSTRAINTS"

        if max_decimal_places is not None:
            max_decimal_places = int(max_decimal_places)
            if max_decimal_places < 0:
                return "INVALID_INSTRUMENT_CONSTRAINTS"

    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return "INVALID_INSTRUMENT_CONSTRAINTS"

    p = Fraction(price)
    q = Fraction(quantity)

    if step > 0 and (q / Fraction(step)).denominator != 1:
        return "QUANTITY_PRECISION_INVALID"

    if tick > 0 and (p / Fraction(tick)).denominator != 1:
        return "PRICE_PRECISION_INVALID"

    normalized = price.normalize()
    exponent = normalized.as_tuple().exponent

    if max_decimal_places is not None:
        if max(0, -exponent) > max_decimal_places:
            return "PRICE_PRECISION_INVALID"

    integer_exception = (
        allow_integer_prices
        and p.denominator == 1
    )

    if (
        max_significant_figures is not None
        and not integer_exception
        and len(normalized.as_tuple().digits)
            > max_significant_figures
    ):
        return "PRICE_SIGNIFICANT_FIGURES_INVALID"

    if minimum > 0 and quantity < minimum:
        return "QUANTITY_BELOW_MINIMUM"

    if maximum > 0 and quantity > maximum:
        return "QUANTITY_ABOVE_MAXIMUM"

    if notional > 0 and p * q < Fraction(notional):
        return "NOTIONAL_BELOW_MINIMUM"

    return None


def normalize_price_tick_tiers(tiers):
    """Normalize ascending, exclusive price bands.

    Each tier is (exclusive_upper_bound, tick).
    None denotes the final unbounded tier.
    """
    from decimal import Decimal

    if not tiers:
        return ()

    normalized = []
    previous = Decimal("0")

    for index, (upper, tick) in enumerate(tiers):
        tick = Decimal(str(tick))

        if not tick.is_finite() or tick <= 0:
            raise ValueError("INVALID_PRICE_TIER_TICK")

        if upper is None:
            if index != len(tiers) - 1:
                raise ValueError("UNBOUNDED_TIER_NOT_LAST")
        else:
            upper = Decimal(str(upper))

            if not upper.is_finite() or upper <= previous:
                raise ValueError("INVALID_PRICE_TIER_BOUND")

            previous = upper

        normalized.append((upper, tick))

    if normalized[-1][0] is not None:
        raise ValueError("MISSING_UNBOUNDED_PRICE_TIER")

    return tuple(normalized)


def price_tick_for_value(price, tiers, default_tick):
    """Return the applicable tick using exclusive upper bounds."""
    from decimal import Decimal

    price = Decimal(str(price))

    if not price.is_finite() or price <= 0:
        raise ValueError("INVALID_PRICE")

    for upper, tick in tiers:
        if upper is None or price < upper:
            return tick

    return Decimal(str(default_tick))

# Shared distribution metadata for all LocalDex frontends.

LADDER_DISTRIBUTION_IDS = frozenset(_VALID_DISTRIBUTIONS)

LADDER_DISTRIBUTION_LABELS = {
    "uniform": "Uniform",
    "half_gaussian": "Half Gaussian",
    "gaussian": "Full Gaussian",
}

if set(LADDER_DISTRIBUTION_LABELS) != LADDER_DISTRIBUTION_IDS:
    raise RuntimeError("Ladder distribution registry mismatch")

LADDER_DISTRIBUTIONS = tuple(
    LADDER_DISTRIBUTION_LABELS.items()
)


def ladder_distribution_label(distribution):
    """Display a canonical label without silently relabeling unknowns."""
    identifier = str(distribution or "").strip().lower()

    return LADDER_DISTRIBUTION_LABELS.get(
        identifier,
        identifier or "Not selected",
    )

def ladder_distribution_description(distribution):
    """Describe the target allocation, before venue constraints."""
    identifier = str(distribution or "").strip().lower()

    descriptions = {
        "uniform": (
            "Equal target size across all orders",
        ),
        "half_gaussian": (
            "Smallest size near Start",
            "Largest size near End",
            "Fixed sigma = 1",
        ),
        "gaussian": (
            "Smallest sizes near Start and End",
            "Largest sizes near the middle",
            "Fixed sigma = 1",
        ),
    }

    return descriptions.get(identifier, ())
