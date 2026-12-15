"""Public historical instrument discovery.

No authenticated exchange clients, trading accounts,
credentials or live order operations are used.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

from decimal import Decimal, InvalidOperation


class InstrumentResolutionError(RuntimeError):
    """Public instrument resolution failed."""


_ENDPOINTS = {
    "spot": (
        "https://api.binance.com",
        "/api/v3/exchangeInfo",
        "/api/v3/ticker/price",
    ),
    "futures": (
        "https://fapi.binance.com",
        "/fapi/v1/exchangeInfo",
        "/fapi/v1/ticker/price",
    ),
}

_TIMEOUT = 10.0
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_MAX_PRICE_RESPONSE_BYTES = 64 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req, fp, code, msg, headers, newurl
    ):
        raise InstrumentResolutionError(
            "Unexpected public API redirect"
        )


def _get_json(
    base,
    endpoint,
    params=None,
    *,
    opener=None,
    max_bytes=_MAX_RESPONSE_BYTES,
):
    url = base + endpoint

    if params:
        url += "?" + urllib.parse.urlencode(params)

    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "WebTradeBacktest/1.0",
        },
        method="GET",
    )

    if opener is None:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirect(),
        ).open

    try:
        with opener(request, timeout=_TIMEOUT) as response:
            payload = response.read(max_bytes + 1)

        if len(payload) > max_bytes:
            raise InstrumentResolutionError(
                "Public API response exceeds size limit"
            )

        result = json.loads(payload)

    except InstrumentResolutionError:
        raise
    except Exception as exc:
        raise InstrumentResolutionError(
            "Public Binance API unavailable"
        ) from exc

    if not isinstance(result, dict):
        raise InstrumentResolutionError(
            "Unexpected public API response"
        )

    if "code" in result:
        raise InstrumentResolutionError(
            "Public Binance API rejected request"
        )

    return result


def _normalize_requested(requested):
    if not isinstance(requested, str):
        raise InstrumentResolutionError(
            "Invalid instrument"
        )

    requested = requested.strip().upper()

    if not re.fullmatch(
        r"[A-Z0-9]{1,40}(?:/[A-Z0-9]{1,20})?",
        requested,
    ):
        raise InstrumentResolutionError(
            "Invalid instrument"
        )

    normalized = requested.replace("/", "")

    if len(normalized) > 40:
        raise InstrumentResolutionError(
            "Instrument symbol too long"
        )

    return requested, normalized


def _select_instrument(rows, requested, normalized):
    if not isinstance(rows, list):
        raise InstrumentResolutionError(
            "Invalid instrument directory"
        )

    valid = {}

    for row in rows:
        if not isinstance(row, dict):
            continue

        symbol = row.get("symbol")

        if not isinstance(symbol, str):
            continue

        if not re.fullmatch(r"[A-Z0-9]{1,40}", symbol):
            continue

        if symbol in valid:
            raise InstrumentResolutionError(
                "Duplicate instrument directory entry"
            )

        valid[symbol] = row

    if "/" in requested:
        candidates = [normalized]
    else:
        candidates = [
            normalized,
            normalized + "USDT",
        ]

    for candidate in candidates:
        row = valid.get(candidate)

        if row is None:
            continue

        base = row.get("baseAsset")
        quote = row.get("quoteAsset")

        if not isinstance(base, str):
            continue

        if not isinstance(quote, str):
            continue

        if not re.fullmatch(r"[A-Z0-9]{1,40}", base):
            continue

        if not re.fullmatch(r"[A-Z0-9]{1,20}", quote):
            continue

        if "/" in requested:
            if requested != f"{base}/{quote}":
                continue

        elif candidate != normalized:
            if base != normalized or quote != "USDT":
                continue

        return row

    raise InstrumentResolutionError(
        "Instrument not found in public directory"
    )


def resolve_binance_instrument(
    market,
    requested,
    *,
    opener=None,
):
    """Return canonical symbol, display name and price.

    Price is informational and is never used as the
    historical replay starting price.
    """
    if market not in _ENDPOINTS:
        raise InstrumentResolutionError(
            "Unsupported Binance market"
        )

    requested, normalized = _normalize_requested(
        requested
    )

    base, directory_endpoint, price_endpoint = (
        _ENDPOINTS[market]
    )

    directory = _get_json(
        base,
        directory_endpoint,
        opener=opener,
    )

    row = _select_instrument(
        directory.get("symbols"),
        requested,
        normalized,
    )

    symbol = row["symbol"]
    display = (
        f"{row['baseAsset']}/{row['quoteAsset']}"
    )

    # Historical replay does not require the instrument
    # to be currently tradable.
    price = "?"

    try:
        ticker = _get_json(
            base,
            price_endpoint,
            {"symbol": symbol},
            opener=opener,
            max_bytes=_MAX_PRICE_RESPONSE_BYTES,
        )

        if ticker.get("symbol") != symbol:
            raise InstrumentResolutionError(
                "Ticker symbol mismatch"
            )

        value = Decimal(str(ticker["price"]))

        if value.is_finite() and value > 0:
            price = str(value)

    except (
        InstrumentResolutionError,
        InvalidOperation,
        KeyError,
        TypeError,
        ValueError,
    ):
        # Current price is optional for historical replay.
        pass

    return symbol, display, price
