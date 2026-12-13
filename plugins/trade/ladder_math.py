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

    if sum(lower) > total_units:
        raise ValueError("INSUFFICIENT_LADDER_VOLUME")

    if sum(upper) < minimum_units:
        raise ValueError("LADDER_MAXIMUM_VOLUME_EXCEEDED")

    # Use the largest permissible allocation when
    # exchange maximums prevent the exact requested total.
    total_units = min(total_units, sum(upper))

    def candidate(scale):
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


def build_ladder_prices_linear(
    start_price: Decimal,
    end_price: Decimal,
    order_count: int,
    price_increment: Decimal,
) -> List[Decimal]:
    """Linear price grid quantized to price_increment (exchange-agnostic)."""
    if order_count <= 0:
        return []
    if order_count == 1:
        mid = (start_price + end_price) / Decimal("2")
        return [quantize_to_increment(mid, price_increment) if price_increment > 0 else mid]
    step = (end_price - start_price) / Decimal(order_count - 1)
    prices: List[Decimal] = []
    for index in range(order_count):
        raw = start_price + (step * Decimal(index))
        px = quantize_to_increment(raw, price_increment) if price_increment > 0 else raw
        prices.append(px)
    if start_price <= end_price:
        for index in range(1, len(prices)):
            if prices[index] < prices[index - 1]:
                prices[index] = prices[index - 1]
    else:
        for index in range(1, len(prices)):
            if prices[index] > prices[index - 1]:
                prices[index] = prices[index - 1]
    return prices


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

_VALID_DISTRIBUTIONS = ("uniform", "half_gaussian")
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


def _quantize_down(value: Decimal, increment: Decimal) -> Decimal:
    if increment <= 0:
        return value
    steps = (value / increment).to_integral_value(rounding=ROUND_DOWN)
    return steps * increment


def _quantize_up(value: Decimal, increment: Decimal) -> Decimal:
    if increment <= 0:
        return value
    steps = (value / increment).to_integral_value(rounding=ROUND_HALF_UP)
    if (steps * increment) < value:
        steps += 1
    return steps * increment


def _ladder_distribution_weights(order_count: int, distribution: str) -> List[Decimal]:
    """Use shared distribution mathematics while preserving spot validation."""

    if order_count <= 0:
        return []
    key = str(distribution or "").strip().lower()
    if key not in _VALID_DISTRIBUTIONS:
        raise ValueError(f"INVALID_DISTRIBUTION:{distribution}")

    return ladder_distribution_weights(order_count, key)


def _price_grid(
    start_price: Decimal,
    end_price: Decimal,
    order_count: int,
    price_tick: Decimal,
) -> List[Decimal]:
    """Generate N inclusive prices quantized to price_tick with monotonicity."""
    if order_count <= 0:
        return []
    lower_bound = min(start_price, end_price)
    upper_bound = max(start_price, end_price)
    if order_count == 1:
        raw = [start_price]
    else:
        step = (end_price - start_price) / Decimal(order_count - 1)
        raw = [start_price + step * Decimal(i) for i in range(order_count)]
    prices: List[Decimal] = []
    for value in raw:
        if price_tick > 0:
            price = _quantize_down(value, price_tick)
            # Flooring may place the final price just below a non-tick-aligned
            # requested boundary. Clamp to the first tick inside the range.
            if price < lower_bound:
                price = _quantize_up(lower_bound, price_tick)
            if price > upper_bound:
                price = _quantize_down(upper_bound, price_tick)
        else:
            price = value
        if price < lower_bound or price > upper_bound:
            raise ValueError("PRICE_TICK_HAS_NO_LEVEL_INSIDE_RANGE")
        prices.append(price)
    if start_price <= end_price:
        for i in range(1, len(prices)):
            if prices[i] < prices[i - 1]:
                prices[i] = prices[i - 1]
    else:
        for i in range(1, len(prices)):
            if prices[i] > prices[i - 1]:
                prices[i] = prices[i - 1]
    return prices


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


def _max_valid_children(
    *,
    size_step: Decimal,
    total_volume: Decimal,
    min_qty: Decimal,
    max_qty: Decimal,
    prices: List[Decimal],
) -> int:
    """Compute the maximum number of valid children that can be constructed.

    Considers size_step, min_qty, and max_qty. Per-child min-notional is
    enforced by redistribution after the children are sized; if it can't be
    satisfied, the planner raises separately. This function only bounds the
    lattice (size_step × total_volume) and per-pair quantity caps.
    """
    if size_step <= 0 or not prices:
        return 0
    total_units = int((total_volume / size_step).to_integral_value(rounding=ROUND_DOWN))
    if total_units <= 0:
        return 0
    max_units_per_child = None
    if max_qty > 0:
        max_units_per_child = int((max_qty / size_step).to_integral_value(rounding=ROUND_DOWN))
        if max_units_per_child <= 0:
            return 0
    min_units_per_child = 0
    if min_qty > 0:
        min_units_per_child = int((min_qty / size_step).to_integral_value(rounding=ROUND_HALF_UP))
        if min_units_per_child < 1:
            min_units_per_child = 1
    if min_units_per_child > 0 and max_units_per_child is not None and min_units_per_child > max_units_per_child:
        return 0
    if min_units_per_child > total_units:
        return 0
    return min(len(prices), total_units)


def _enforce_min_notional(
    children: List[LadderChild],
    size_step: Decimal,
    min_notional: Decimal,
    min_qty: Decimal,
    max_qty: Decimal,
) -> List[LadderChild]:
    """Deterministic per-child min-notional correction.

    For each child whose notional is below ``min_notional``, compute the
    required size and pull the deficit from siblings ranked by largest
    notional surplus, ties toward the END. Children that still fail are
    dropped.
    """
    if size_step <= 0:
        return children
    out: List[LadderChild] = [child for child in children]
    for i, child in enumerate(out):
        deficit = min_notional - child.notional
        if deficit <= 0:
            continue
        required_size = min_notional / child.price if child.price > 0 else Decimal("0")
        required_size = _quantize_up(required_size, size_step)
        if min_qty > 0 and required_size < min_qty:
            required_size = _quantize_up(min_qty, size_step)
        if max_qty > 0 and required_size > max_qty:
            required_size = max_qty
        bump = required_size - child.size
        if bump <= 0:
            continue
        sibling_order = sorted(
            range(len(out)),
            key=lambda j: (out[j].notional - min_notional, j),
            reverse=True,
        )
        for j in sibling_order:
            if j == i:
                continue
            surplus = out[j].notional - min_notional
            if surplus <= 0:
                continue
            max_take_size = _quantize_down(surplus / out[j].price, size_step)
            take = min(bump, max_take_size)
            if take <= 0:
                continue
            new_j = LadderChild(
                price=out[j].price,
                size=out[j].size - take,
                notional=(out[j].size - take) * out[j].price,
            )
            new_i = LadderChild(
                price=child.price,
                size=child.size + take,
                notional=(child.size + take) * child.price,
            )
            out[j] = new_j
            out[i] = new_i
            bump -= take
            child = out[i]
            if bump <= 0:
                break
    final = [c for c in out if c.notional >= min_notional and c.size > 0]
    return final


def _redistribute_quote_surplus(
    children: List[LadderChild],
    *,
    size_step: Decimal,
    min_notional: Decimal,
    excess_quote: Decimal,
) -> List[LadderChild]:
    """Remove ``excess_quote`` of quote value from children that hold surplus.

    ``_enforce_min_notional`` moves BASE SIZE between children priced at
    different levels, so quote value is not conserved: pulling ``0.050``
    base from a 33.10-priced sibling into a 60.00-priced child adds
    3.00 USDC of quote while removing only 1.655 USDC. The plan's total
    notional can therefore end up above the user's quote budget.

    This function takes the excess back out, deterministically, by
    shrinking children that still hold quote above ``min_notional``.
    Removal is ordered by the largest surplus first, ties toward the END
    (the largest children), and each removal is bounded so that

    * the child keeps ``size_step`` granularity,
    * the child stays at or above ``min_notional``,
    * the child stays at or above the size of its predecessor (so the
      Half-Gaussian monotonic invariant survives), and
    * the child's own size never drops below ``min_qty``.

    Children whose price is the smallest keep more base value per quote
    unit, so removing base from them releases the most quote per step.
    """
    if excess_quote <= 0 or size_step <= 0 or not children:
        return children

    out: List[LadderChild] = [child for child in children]
    remaining = excess_quote

    for _ in range(len(out) * 4):
        if remaining <= 0:
            break
        # Candidate: children that can still give up base while keeping
        # their notional at or above the minimum.
        candidates: List[tuple] = []
        for index, child in enumerate(out):
            if child.price <= 0 or child.size <= 0:
                continue
            surplus = child.notional - min_notional
            if surplus <= 0:
                continue
            # Never shrink below the predecessor: monotonicity.
            floor = Decimal("0")
            if index > 0:
                floor = out[index - 1].size
            # Never shrink below min_qty or one size step.
            floor = max(floor, min_notional / child.price if child.price > 0 else Decimal("0"))
            floor = _quantize_up(floor, size_step)
            removable_units = int(
                ((child.size - floor) / size_step).to_integral_value(rounding=ROUND_DOWN)
            )
            if removable_units <= 0:
                continue
            candidates.append((surplus, index, removable_units, child.price))

        if not candidates:
            break

        # Largest surplus first; ties toward the END (higher index) and
        # then the richer per-step quote release.
        candidates.sort(key=lambda item: (item[0], item[1], item[3]), reverse=True)
        surplus, index, removable_units, price = candidates[0]
        child = out[index]

        # Quote released by removing one size step from this child.
        quote_per_step = price * size_step
        if quote_per_step <= 0:
            break
        steps_needed = int(
            (remaining / quote_per_step).to_integral_value(rounding=ROUND_HALF_UP)
        )
        if steps_needed <= 0:
            steps_needed = 1
        steps = min(steps_needed, removable_units)

        new_size = child.size - Decimal(steps) * size_step
        if new_size <= 0:
            break
        out[index] = LadderChild(price=child.price, size=new_size)
        remaining -= Decimal(steps) * quote_per_step

    return out


def _min_notional_floors(
    prices: List[Decimal],
    size_step: Decimal,
    min_notional: Decimal,
) -> List[Decimal]:
    """Smallest on-step size at each price that clears ``min_notional``."""
    if size_step <= 0:
        return [Decimal("0") for _ in prices]
    return [_quantize_up(min_notional / price, size_step) for price in prices if price > 0]


def _repair_monotonic_sizes(
    children: List[LadderChild],
    *,
    prices: List[Decimal],
    original_sizes: List[Decimal],
    size_step: Decimal,
    min_notional: Decimal,
) -> List[LadderChild]:
    """Rebuild a monotone ladder when the min-notional correction inverted it.

    The per-child minimum-notional correction moves base size between
    children priced at DIFFERENT levels, so it can invert the ordering
    that the distribution asked for: a child that should be small gets
    lifted above a later, larger child.

    A monotone ladder honouring the minimum notional still exists when
    the per-price FLOORS are themselves monotone in the required
    direction: ``floor_i = ceil(min_notional / price_i)``. Each price
    then has a floor, and the smallest monotone sequence that dominates
    every floor is the running maximum of the floors.

    The repair takes the larger of (a) the size the distribution
    originally asked for and (b) the floor, then applies that running
    maximum. The result is monotone, every child still clears the
    minimum notional, and the distribution's shape survives because the
    original sizes are preserved wherever they were already valid.

    When the floors are NOT monotone in the required direction, the
    minimum-notional requirement directly contradicts the distribution
    and no monotone ladder can honour both. That case must be REJECTED
    by the caller rather than silently reshaped.
    """
    if not children:
        return children
    floors = _min_notional_floors(prices, size_step, min_notional)
    if not floors:
        return children

    # Sizes the distribution originally asked for, keyed by price.
    original_by_price = {price: size for price, size in zip(prices, original_sizes)}

    repaired: List[LadderChild] = []
    running = Decimal("0")
    for price, floor in zip(prices, floors):
        target = original_by_price.get(price, Decimal("0"))
        if target < floor:
            target = floor
        if target < running:
            target = running
        running = target
        repaired.append(LadderChild(price=price, size=target))
    return repaired


def _uniform_variance_ok(children: List[LadderChild], size_step: Decimal) -> bool:
    if not children or size_step <= 0:
        return True
    sizes = [c.size for c in children]
    return (max(sizes) - min(sizes)) <= size_step


def _monotonic_non_decreasing(children: List[LadderChild]) -> bool:
    sizes = [c.size for c in children]
    return all(prev <= cur for prev, cur in zip(sizes, sizes[1:]))


def _instrument_pair(instrument: Mapping[str, Any]) -> str:
    display = str(instrument.get("display_name") or "").strip()
    if display:
        return display
    base = str(instrument.get("base") or instrument.get("baseAsset") or "").strip().upper()
    quote = str(instrument.get("quote") or instrument.get("quoteAsset") or "").strip().upper()
    if base and quote:
        return f"{base}/{quote}"
    return str(instrument.get("symbol") or "spot pair" or "spot pair").strip().upper()


def _too_few_children_error(
    requested: int,
    max_valid: int,
    *,
    instrument: Mapping[str, Any] | None = None,
    context: str = "",
) -> ValueError:
    pair = _instrument_pair(instrument or {})
    msg = (
        f"Cannot create {requested} valid {pair} orders with the requested "
        f"quantity, price range, and current MEXC constraints.\n"
        f"Maximum valid orders: {max_valid}\n"
        f"Reasons may include:\n"
        f"- minimum 1 USDC/USDT notional per child\n"
        f"- size_step\n"
        f"- min_qty\n"
        f"- max_qty\n"
        f"- available unique price levels at price_tick"
    )
    if context:
        msg += f"\n{context}"
    return ValueError(msg)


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

    raw_prices = _price_grid(start_price, end_price, order_count, price_tick)
    seen: Dict[Decimal, int] = {}
    prices: List[Decimal] = []
    for price in raw_prices:
        if price in seen:
            continue
        seen[price] = 1
        prices.append(price)
    if not prices:
        raise ValueError("INVALID_PRICE_LADDER")
    if len(prices) < order_count:
        raise _too_few_children_error(order_count, len(prices), instrument=instrument)

    weights = _ladder_distribution_weights(len(prices), distribution)
    total_weight = sum(weights, Decimal("0"))
    if total_weight <= 0:
        raise ValueError("INVALID_DISTRIBUTION_WEIGHTS")

    if total_volume is not None:
        total_units = int((total_volume / size_step).to_integral_value(rounding=ROUND_DOWN))
        if total_units <= 0:
            raise ValueError(
                f"INSUFFICIENT_VOLUME_FOR_SIZE_STEP: {total_volume} at {size_step} yields 0 size_steps."
            )
        capacity_volume = total_volume
    else:
        assert total_quote_budget is not None
        capacity_volume = total_quote_budget / min(prices)
        total_units = int((capacity_volume / size_step).to_integral_value(rounding=ROUND_DOWN))
        if total_units <= 0:
            raise ValueError(
                f"INSUFFICIENT_QUOTE_BUDGET_FOR_SIZE_STEP: {total_quote_budget} at {size_step} yields 0 size_steps."
            )

    max_valid = _max_valid_children(
        size_step=size_step,
        total_volume=capacity_volume,
        min_qty=min_qty,
        max_qty=max_qty,
        prices=prices,
    )
    if max_valid < order_count:
        raise _too_few_children_error(order_count, max_valid, instrument=instrument)

    if total_quote_budget is not None:
        quote_weight_total = sum((price * weight for price, weight in zip(prices, weights)), Decimal("0"))
        raw_units = [
            (total_quote_budget * weight / quote_weight_total) / size_step
            for weight in weights
        ]
    else:
        raw_units = [Decimal(total_units) * w / total_weight for w in weights]
    base_units = [int(u.to_integral_value(rounding=ROUND_DOWN)) for u in raw_units]
    remainders = [raw_units[i] - Decimal(base_units[i]) for i in range(len(raw_units))]
    residual = total_units - sum(base_units) if total_quote_budget is None else 0
    if residual > 0:
        order_indices = sorted(
            range(len(prices)),
            key=lambda i: (remainders[i], i),
            reverse=True,
        )
        for idx in order_indices[:residual]:
            base_units[idx] += 1
    sizes = [Decimal(units) * size_step for units in base_units]

    if max_qty > 0:
        for i in range(len(sizes)):
            if sizes[i] > max_qty:
                sizes[i] = _quantize_down(max_qty, size_step)

    children: List[LadderChild] = []
    for price, size in zip(prices, sizes):
        if size <= 0:
            continue
        children.append(LadderChild(price=price, size=size))

    children = _enforce_min_notional(
        children,
        size_step=size_step,
        min_notional=min_notional,
        min_qty=min_qty,
        max_qty=max_qty,
    )
    if len(children) != order_count:
        raise _too_few_children_error(
            order_count,
            len(children),
            instrument=instrument,
            context="per-child minimum-notional correction reduced the count",
        )

    if distribution == "half_gaussian":
        if not _monotonic_non_decreasing(children):
            # The min-notional correction can invert the ordering the
            # distribution asked for. A monotone ladder honouring the
            # minimum notional still exists when the per-price floors are
            # themselves monotone; in that case repair the ladder instead
            # of rejecting it. When the floors contradict the
            # distribution, no monotone ladder can honour both and the
            # planner must REJECT (the MEXC SUI contract).
            floors = _min_notional_floors(prices, size_step, min_notional)
            floors_monotone = _monotonic_non_decreasing(
                [LadderChild(price=p, size=f) for p, f in zip(prices, floors)]
            )
            if floors_monotone:
                children = _repair_monotonic_sizes(
                    children,
                    prices=prices,
                    original_sizes=sizes,
                    size_step=size_step,
                    min_notional=min_notional,
                )
            if not _monotonic_non_decreasing(children):
                raise ValueError(
                    "Half-Gaussian correction violated the monotonic sizing "
                    "invariant (smallest at START, largest at END): the "
                    "per-child minimum-notional floor requires a larger size "
                    "at a lower price than the Half-Gaussian shape allows, so "
                    "no ladder can honour both the minimum notional and the "
                    "requested distribution."
                )
    else:
        if not _uniform_variance_ok(children, size_step):
            raise ValueError(
                f"Uniform correction violated the equal-sizing invariant "
                f"(max variance > size_step {size_step})."
            )

    if not children:
        raise ValueError(
            f"No valid children could be constructed: every price level yields a notional "
            f"below the {min_notional} {instrument.get('quote','USDC')} minimum."
        )

    total_size = sum((c.size for c in children), Decimal("0"))
    if total_volume is not None and total_size > total_volume:
        raise ValueError(
            "LADDER_VOLUME_EXCEEDED: "
            f"allocated {total_size}, requested {total_volume}"
        )
    total_notional = sum((c.notional for c in children), Decimal("0"))

    if total_quote_budget is not None and total_notional > total_quote_budget:
        # The min-notional correction moves BASE SIZE between children at
        # different prices, so quote value is not conserved and the plan can
        # land above the user's budget. Take the excess back out of the
        # children that still hold quote surplus instead of raising the
        # budget or dropping orders.
        excess = total_notional - total_quote_budget
        children = _redistribute_quote_surplus(
            children,
            size_step=size_step,
            min_notional=min_notional,
            excess_quote=excess,
        )
        total_size = sum((c.size for c in children), Decimal("0"))
        total_notional = sum((c.notional for c in children), Decimal("0"))
        if total_notional > total_quote_budget:
            raise ValueError(
                "BUY_QUOTE_BUDGET_EXCEEDED_AFTER_MIN_NOTIONAL_CORRECTION: "
                f"required {total_notional} exceeds budget {total_quote_budget} "
                "and the remaining children cannot give up enough quote while "
                "keeping every child at or above the minimum notional."
            )
        # Redistribution changed the sizes; re-check the distribution shape.
        if distribution == "half_gaussian":
            if not _monotonic_non_decreasing(children):
                raise ValueError(
                    "Half-Gaussian correction violated the monotonic sizing "
                    "invariant (smallest at START, largest at END)."
                )
        else:
            if not _uniform_variance_ok(children, size_step):
                raise ValueError(
                    f"Uniform correction violated the equal-sizing invariant "
                    f"(max variance > size_step {size_step})."
                )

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
