"""Bullet perpetuals exchange adapter."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import struct
import time

from decimal import Decimal
from pathlib import Path

import base58
import requests

from dotenv import dotenv_values
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
)

from paths import env_file
from ..ladder_math import confirmed_futures_children

name = "bullet"

API_BASE = "https://tradingapi.mainnet.bullet.xyz"
WS_URL = "wss://tradingapi.mainnet.bullet.xyz/ws"

TIMEOUT = (5, 20)

# Official SDK transaction fee defaults.
MAX_FEE = 10_000_000
PRIORITY_FEE_BIPS = 0

# Pin the audited transaction serialization layout,
# not the current network chain hash.
WIRE_SCHEMA_SHA256 = "0047581cee0a9cc08edd8f5c7658cbd59d18d43575db1c5b663778630d6a5a9a"

WIRE_INDICES = (
    0, 1, 2, 3, 10, 19, 20, 30,
    51, 52, 53, 54, 57, 58, 70,
    87, 88, 89, 90, 91, 92, 93, 94,
    95, 96, 97, 98, 99,
    103, 104, 105, 106, 107,
    113, 114, 115, 116, 117,
    361, 362,
    423, 424, 425, 426, 427, 428,
    434, 435, 436,
)

_CREDENTIAL_PATTERN = re.compile(
    r"^BULLET_([A-Z][A-Z0-9_]*)_(ADDRESS|PRIVATEKEY)$"
)


# ----------------------------------------------------
# Installation-local credential discovery
# ----------------------------------------------------

def _combined_bullet_env():
    values = {}

    path = Path(env_file())

    if path.is_file():
        for key, value in dotenv_values(
            path, interpolate=False
        ).items():
            if key.startswith("BULLET_") and value is not None:
                values[key] = value

    for key, value in os.environ.items():
        if key.startswith("BULLET_"):
            values[key] = value

    return values


def _discover_credential_map():
    accounts = {}

    for key, value in _combined_bullet_env().items():
        match = _CREDENTIAL_PATTERN.fullmatch(key)

        if not match or not str(value).strip():
            continue

        alias, field = match.groups()

        accounts.setdefault(
            alias.lower(), {}
        )[field.lower()] = str(value).strip()

    return {
        alias: fields
        for alias, fields in accounts.items()
        if fields.get("address")
        and fields.get("privatekey")
    }


def list_accounts():
    return sorted(_discover_credential_map())


def _address_bytes(address):
    try:
        raw = base58.b58decode(str(address).strip())

        if len(raw) != 32:
            raise ValueError

        return raw

    except Exception:
        raise ValueError("INVALID_BULLET_ADDRESS") from None


def _decode_private_key(value):
    try:
        value = str(value).strip()

        if value.startswith("["):
            array = json.loads(value)

            if not isinstance(array, list):
                raise ValueError

            if not all(
                type(item) is int and 0 <= item <= 255
                for item in array
            ):
                raise ValueError

            raw = bytes(array)

        elif re.fullmatch(
            r"(?:0x)?(?:[0-9a-fA-F]{64}|[0-9a-fA-F]{128})",
            value,
        ):
            raw = bytes.fromhex(
                value.removeprefix("0x")
            )

        else:
            raw = base58.b58decode(value)

        if len(raw) not in (32, 64):
            raise ValueError

        signer = Ed25519PrivateKey.from_private_bytes(
            raw[:32]
        )

        public_key = signer.public_key().public_bytes(
            Encoding.Raw, PublicFormat.Raw
        )

        if len(raw) == 64 and raw[32:] != public_key:
            raise ValueError

        return signer, public_key

    except Exception:
        raise ValueError(
            "INVALID_BULLET_PRIVATE_KEY"
        ) from None


def _lookup_credentials(account):
    alias = str(account or "").strip().lower()

    fields = _discover_credential_map().get(alias)

    if fields is None:
        return None

    address = fields["address"]
    address_raw = _address_bytes(address)

    signer, public_key = _decode_private_key(
        fields["privatekey"]
    )

    return {
        "account": alias,
        "address": address,
        "address_raw": address_raw,
        "signer": signer,
        "public_key": public_key,
        "delegate_address": base58.b58encode(
            public_key
        ).decode(),
    }


def _require_credentials(account):
    credentials = _lookup_credentials(account)

    if credentials is None:
        raise ValueError("MISSING_CREDENTIALS")

    return credentials


# ----------------------------------------------------
# Public REST reads
# ----------------------------------------------------

def _get_json(session, path, params=None):
    response = session.get(
        API_BASE + path,
        params=params,
        timeout=TIMEOUT,
        allow_redirects=False,
    )

    if response.status_code != 200:
        raise RuntimeError(
            f"BULLET_HTTP_{response.status_code}"
        )

    return response.json()


# ----------------------------------------------------
# Current transaction schema qualification
# ----------------------------------------------------

def _wire_schema_digest(document):
    try:
        types = document["schema"]["types"]

        selected = [
            types[index] for index in WIRE_INDICES
        ]

        payload = json.dumps(
            selected,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()

        return hashlib.sha256(payload).hexdigest()

    except Exception:
        raise ValueError(
            "INVALID_BULLET_TRANSACTION_SCHEMA"
        ) from None


def _verified_chain_hash(document):
    if _wire_schema_digest(document) != WIRE_SCHEMA_SHA256:
        raise ValueError(
            "BULLET_TRANSACTION_SCHEMA_CHANGED"
        )

    try:
        raw = bytes.fromhex(
            str(document["chain_hash"]).removeprefix("0x")
        )

        if len(raw) != 32:
            raise ValueError

        return raw

    except Exception:
        raise ValueError(
            "INVALID_BULLET_CHAIN_HASH"
        ) from None


# ----------------------------------------------------
# Exact Borsh serialization
# ----------------------------------------------------

def _uint(value, byte_count):
    if isinstance(value, bool):
        raise ValueError("INVALID_BULLET_INTEGER")

    if not isinstance(value, (str, int)):
        raise ValueError("INVALID_BULLET_INTEGER")

    number = int(value)

    return number.to_bytes(
        byte_count, "little", signed=False
    )


def _decimal_wire(value):
    """Encode an existing Decimal exactly; never round."""

    if isinstance(value, float):
        raise ValueError("INEXACT_BULLET_DECIMAL")

    number = Decimal(str(value))

    if not number.is_finite() or number <= 0:
        raise ValueError("INVALID_BULLET_DECIMAL")

    _, digits, exponent = number.as_tuple()
    digits = list(digits)

    # Strip insignificant trailing zeroes without using
    # Decimal.normalize(), which can apply context rounding.
    while exponent < 0 and digits[-1] == 0:
        digits.pop()
        exponent += 1

    if exponent >= 0:
        if len(digits) + exponent > 29:
            raise ValueError("BULLET_DECIMAL_OVERFLOW")

        coefficient = int("".join(map(str, digits)))
        coefficient *= 10 ** exponent
        scale = 0

    else:
        scale = -exponent

        if scale > 28 or len(digits) > 29:
            raise ValueError("BULLET_DECIMAL_OVERFLOW")

        coefficient = int("".join(map(str, digits)))

    if coefficient >= 2 ** 96:
        raise ValueError("BULLET_DECIMAL_OVERFLOW")

    mask = 0xffffffff

    return struct.pack(
        "<IIII",
        scale << 16,
        (coefficient >> 64) & mask,
        coefficient & mask,
        (coefficient >> 32) & mask,
    )


def _option_u64(value):
    if value is None:
        return b"\x00"

    return b"\x01" + _uint(value, 8)


def _wire_order(child, side, order_type="limit",
                reduce_only=False):
    side_byte = {
        "buy": b"\x00",
        "sell": b"\x01",
    }[side]

    type_byte = {
        "limit": b"\x00",
        "post_only": b"\x01",
        "ioc": b"\x03",
    }[order_type]

    return (
        _decimal_wire(child["price"])
        + _decimal_wire(child["size"])
        + side_byte
        + type_byte
        + bytes([int(bool(reduce_only))])
        + _option_u64(child.get("client_order_id"))
        + b"\x00"  # No pending position TP/SL pair
    )


def _place_call(market_id, children, side,
                order_type="limit", reduce_only=False):
    if not children:
        raise ValueError("EMPTY_BULLET_BATCH")

    return (
        b"\x07\x00\x14"
        + _uint(market_id, 2)
        + _uint(len(children), 4)
        + b"".join(
            _wire_order(
                child, side, order_type, reduce_only
            )
            for child in children
        )
        + b"\x00"  # replace = false
        + b"\x00"  # main account
    )


def _cancel_call(market_id, orders):
    if not orders:
        raise ValueError("EMPTY_BULLET_CANCEL_BATCH")

    encoded = []

    for row in orders:
        order_id = row.get("order_id")
        client_id = row.get("client_order_id")

        if order_id is None and client_id is None:
            raise ValueError("MISSING_BULLET_ORDER_ID")

        encoded.append(
            _option_u64(order_id)
            + _option_u64(client_id)
        )

    return (
        b"\x07\x00\x16"
        + _uint(market_id, 2)
        + _uint(len(encoded), 4)
        + b"".join(encoded)
        + b"\x00"
    )


def _signed_transaction(credentials, call, chain_hash,
                        window=None):
    """Version-zero, chain-bound Ed25519 transaction."""

    if len(chain_hash) != 32:
        raise ValueError("INVALID_BULLET_CHAIN_HASH")

    if window is None:
        window = time.time_ns() // 1_000_000

    details = (
        _uint(PRIORITY_FEE_BIPS, 8)
        + _uint(MAX_FEE, 16)
        + b"\x00"  # gas_limit = None
        + chain_hash[:8]
    )

    # Exchange delegates resolve their trading account
    # through Bullet's native delegation mechanism.
    # Rollup address override is a different authorization.
    address_override = b"\x00"

    unsigned = (
        call
        + b"\x02"  # Window uniqueness
        + _uint(window, 8)
        + details
        + address_override
    )

    signable = (
        b"\x00" + unsigned + chain_hash
    )

    signature = credentials["signer"].sign(signable)

    envelope = (
        b"\x00"
        + signature
        + credentials["public_key"]
        + unsigned
    )

    return base64.b64encode(envelope).decode("ascii")


# ----------------------------------------------------
# Exchange metadata for the central LadderMath engine
# ----------------------------------------------------

def _resolve_market(exchange_info, requested_symbol):
    requested = str(
        requested_symbol or ""
    ).strip().upper()

    rows = [
        row for row in exchange_info["symbols"]
        if row.get("status") == "TRADING"
    ]

    exact = [
        row for row in rows
        if str(row["symbol"]).upper() == requested
    ]

    if len(exact) == 1:
        return exact[0]

    matches = [
        row for row in rows
        if str(row.get("baseAsset", "")).upper()
        == requested
    ]

    if len(matches) == 1:
        return matches[0]

    if matches:
        raise ValueError("AMBIGUOUS_BULLET_INSTRUMENT")

    raise ValueError("BULLET_INSTRUMENT_NOT_FOUND")


def _constraint_snapshot(row, account):
    filters = {
        item["filterType"]: item
        for item in row.get("filters", [])
    }

    price = filters["PRICE_FILTER"]
    lot = filters["LOT_SIZE"]

    tick = Decimal(str(price["tickSize"]))
    step = Decimal(str(lot["stepSize"]))

    if (
        not tick.is_finite()
        or not step.is_finite()
        or tick <= 0
        or step <= 0
    ):
        raise ValueError("INVALID_BULLET_INCREMENT")

    snapshot = {
        "symbol": str(row["symbol"]),
        "market_id": int(row["marketId"]),
        "account": str(account).lower(),
        "price_increment": str(tick),
        "size_increment": str(step),
        "minimum_size": str(lot["minQty"]),
        "maximum_size": str(lot.get("maxQty") or "0"),
        "minimum_notional": "0",
        "price_rounding": "nearest",
        "single_order": "midpoint",
        "allow_duplicate_prices": True,
    }

    for filter_name in ("MIN_NOTIONAL", "NOTIONAL"):
        entry = filters.get(filter_name, {})

        value = (
            entry.get("minNotional")
            or entry.get("notional")
        )

        if value is not None:
            snapshot["minimum_notional"] = str(value)
            break

    for field, key in (
        ("minPrice", "minimum_limit_price"),
        ("maxPrice", "maximum_limit_price"),
    ):
        value = Decimal(str(price.get(field) or "0"))

        if value.is_finite() and value > 0:
            snapshot[key] = str(value)

    limit = filters.get(
        "MAX_NUM_ORDERS", {}
    ).get("limit")

    if limit is not None and int(limit) > 0:
        snapshot["maximum_orders"] = int(limit)

    return snapshot


def ladder_constraints(request):
    credentials = _require_credentials(
        request.get("account")
    )

    requested = (
        request.get("native_symbol")
        or request.get("exchange_instrument")
        or request.get("symbol")
    )

    with requests.Session() as session:
        metadata = _get_json(
            session, "/fapi/v1/exchangeInfo"
        )

    row = _resolve_market(metadata, requested)

    return _constraint_snapshot(
        row, credentials["account"]
    )


# ----------------------------------------------------
# Consume the confirmed central plan unchanged.
# No ladder mathematics or exchange metadata reload.
# ----------------------------------------------------

def _confirmed_orders(request):
    routed = dict(request, exchange=name)

    plan = routed.get("confirmed_plan")

    if not isinstance(plan, dict):
        raise ValueError(
            "CONFIRMED_LADDER_PLAN_REQUIRED"
        )

    snapshot = plan.get("instrument")

    if not isinstance(snapshot, dict):
        raise ValueError(
            "BULLET_CONFIRMED_INSTRUMENT_MISSING"
        )

    account = str(routed.get("account") or "").lower()

    if str(snapshot.get("account") or "").lower() != account:
        raise ValueError(
            "BULLET_CONFIRMED_ACCOUNT_MISMATCH"
        )

    native = str(snapshot["symbol"]).upper()

    explicit_native = (
        routed.get("native_symbol")
        or routed.get("exchange_instrument")
    )

    if explicit_native and (
        str(explicit_native).upper() != native
    ):
        raise ValueError(
            "BULLET_CONFIRMED_INSTRUMENT_CHANGED"
        )

    prices, sizes = confirmed_futures_children(
        plan, routed, snapshot
    )

    side = str(routed["side"]).lower()

    if side not in {"buy", "sell"}:
        raise ValueError("INVALID_SIDE")

    digest = plan["_confirmation_digest"]

    children = []

    for index, (price, size) in enumerate(
        zip(prices, sizes)
    ):
        # Stable client IDs make exact-child verification
        # possible without account execution locks.
        identifier = hashlib.sha256(
            f"{digest}:{index}".encode()
        ).digest()

        client_id = (
            int.from_bytes(identifier[:8], "little")
            & ((1 << 63) - 1)
        ) or 1

        children.append({
            "price": str(price),
            "size": str(size),
            "client_order_id": client_id,
        })

    return (
        native,
        int(snapshot["market_id"]),
        side,
        children,
    )


# ----------------------------------------------------
# Native signed transaction submission
# ----------------------------------------------------

from ..canonical import (
    CanonicalLadderResult,
    make_success,
    make_failure,
)

from ..ladder_progress import emit_progress

import websocket

# Provisional transaction batch size, separate from
# the exchange's maximum number of open orders.
NATIVE_BATCH_SIZE = 10

# Initial transport pending live batch qualification.
DEFAULT_TRANSPORT = "http"


def _submit_http(session, signed):
    try:
        response = session.post(
            API_BASE + "/tx/submit",
            json={"body": signed},
            timeout=TIMEOUT,
            allow_redirects=False,
        )

    except requests.RequestException:
        return {
            "state": "unknown",
            "reason": "BULLET_TRANSPORT_UNCERTAIN",
        }

    if response.status_code in {403, 418, 429}:
        return {
            "state": "unknown",
            "reason": f"BULLET_HTTP_{response.status_code}",
        }

    try:
        body = response.json()
    except Exception:
        return {
            "state": "unknown",
            "reason": "BULLET_INVALID_TRANSACTION_RESPONSE",
        }

    if not isinstance(body, dict):
        return {
            "state": "unknown",
            "reason": "BULLET_INVALID_TRANSACTION_RESPONSE",
        }

    if response.status_code != 200:
        # The documented 400 and 401 responses are
        # validation or authentication rejections.
        definite = (
            response.status_code in {400, 401}
            and body.get("status") == response.status_code
            and isinstance(body.get("message"), str)
        )

        return {
            "state": "rejected" if definite else "unknown",
            "reason": f"BULLET_HTTP_{response.status_code}",
        }

    status = str(body.get("status") or "").lower()

    receipt = body.get("receipt") or {}

    result = str(
        receipt.get("result") or ""
    ).lower() if isinstance(receipt, dict) else ""

    tx_id = body.get("id")

    if status == "dropped" or (
        status in {"processed", "finalized"}
        and result in {"reverted", "skipped"}
    ):
        return {
            "state": "rejected",
            "tx_id": tx_id,
            "reason": "BULLET_TRANSACTION_REJECTED",
        }

    if (
        status in {"processed", "finalized"}
        and result == "successful"
        and tx_id
    ):
        return {
            "state": "processed",
            "tx_id": tx_id,
        }

    if (
        status in {"submitted", "published"}
        and result == "successful"
        and tx_id
    ):
        return {
            "state": "acknowledged",
            "tx_id": tx_id,
            "tx_status": status,
            "execution_result": result,
        }

    return {
        "state": "unknown",
        "tx_id": tx_id,
        "reason": "BULLET_TRANSACTION_NOT_CONFIRMED",
    }


def _submit_ws(socket, signed, method, request_id):
    message = {
        "method": method,
        "id": request_id,
        "params": {"tx": signed},
    }

    try:
        socket.send(
            json.dumps(message, separators=(",", ":"))
        )

        deadline = time.monotonic() + 20

        while time.monotonic() < deadline:
            socket.settimeout(
                max(0.1, deadline - time.monotonic())
            )

            response = json.loads(socket.recv())

            if not isinstance(response, dict):
                continue

            if str(response.get("id")) != str(request_id):
                continue

            result = response.get("results")

            if not isinstance(result, dict):
                return {
                    "state": "unknown",
                    "reason": "BULLET_WS_UNCERTAIN_RESPONSE",
                }

            status = str(
                result.get("status") or ""
            ).lower()

            tx_id = result.get("tx_id")

            if status == "dropped":
                return {
                    "state": "rejected",
                    "tx_id": tx_id,
                    "reason": "BULLET_TRANSACTION_REJECTED",
                }

            if (
                status not in {"processed", "finalized"}
                or not tx_id
            ):
                return {
                    "state": "unknown",
                    "tx_id": tx_id,
                    "reason": "BULLET_WS_TRANSACTION_PENDING",
                }

            return {
                "state": "processed",
                "tx_id": tx_id,
                "order_ids": result.get("order_ids"),
                "client_order_ids": result.get(
                    "client_order_ids"
                ),
            }

    except Exception:
        pass

    # Never resend an uncertain WebSocket transaction
    # through HTTP, or vice versa.
    return {
        "state": "unknown",
        "reason": "BULLET_WS_TRANSPORT_UNCERTAIN",
    }


class _NativeTransport:
    """One connection and one local nonce sequence per operation."""

    def __init__(self, credentials, transport):
        if transport not in {"http", "websocket"}:
            raise ValueError("INVALID_BULLET_TRANSPORT")

        self.credentials = credentials
        self.transport = transport
        self.http = None
        self.socket = None
        self.chain_hash = None
        self.window = 0
        self.request_id = 0

    def __enter__(self):
        try:
            self.http = requests.Session()

            schema = _get_json(
                self.http, "/rollup/schema"
            )

            self.chain_hash = _verified_chain_hash(schema)

            if self.transport == "websocket":
                self.socket = websocket.create_connection(
                    WS_URL,
                    timeout=10,
                )

            return self

        except Exception:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *args):
        if self.socket is not None:
            try:
                self.socket.close()
            except Exception:
                pass

        if self.http is not None:
            self.http.close()

    def submit(self, call, method):
        self.window = max(
            self.window + 1,
            time.time_ns() // 1_000_000,
        )

        self.request_id += 1

        signed = _signed_transaction(
            self.credentials,
            call,
            self.chain_hash,
            window=self.window,
        )

        if self.transport == "websocket":
            return _submit_ws(
                self.socket,
                signed,
                method,
                self.request_id,
            )

        return _submit_http(self.http, signed)


# ----------------------------------------------------
# Authoritative open-order verification
# ----------------------------------------------------

def _open_orders(session, credentials, symbol=None):
    params = {"address": credentials["address"]}

    if symbol:
        params["symbol"] = symbol

    rows = _get_json(
        session, "/fapi/v1/openOrders", params
    )

    if not isinstance(rows, list):
        raise RuntimeError("INVALID_BULLET_OPEN_ORDERS")

    if not all(isinstance(row, dict) for row in rows):
        raise RuntimeError("INVALID_BULLET_OPEN_ORDERS")

    return rows


def _receipt_order_map(receipt):
    order_ids = receipt.get("order_ids")
    client_ids = receipt.get("client_order_ids")

    if not isinstance(order_ids, list):
        return {}

    if not isinstance(client_ids, list):
        return {}

    if len(order_ids) != len(client_ids):
        return {}

    try:
        orders = list(map(int, order_ids))
        clients = list(map(int, client_ids))

        if (
            len(set(orders)) != len(orders)
            or len(set(clients)) != len(clients)
            or not all(i > 0 for i in orders)
            or not all(i > 0 for i in clients)
        ):
            return {}

        return dict(zip(clients, orders))

    except Exception:
        return {}


def _match_open_orders(
    rows, children, native, side, *, reduce_only=False
):
    expected = {
        int(child["client_order_id"]): child
        for child in children
    }

    matched = {}

    for row in rows:
        try:
            if row.get("symbol") != native:
                continue

            reported_side = {
                "bid": "buy",
                "ask": "sell",
                "buy": "buy",
                "sell": "sell",
            }.get(str(row.get("side")).strip().lower())

            if reported_side != side:
                continue

            if row.get("isTrigger") is not False:
                continue

            if row.get("reduceOnly") is not reduce_only:
                continue

            if row.get("orderType") != "LIMIT":
                continue

            if row.get("status") not in {
                "NEW", "PARTIALLY_FILLED"
            }:
                continue

            cid = int(row["clientOrderId"])

            if cid not in expected:
                continue

            child = expected[cid]

            if (
                Decimal(str(row["price"]))
                != Decimal(child["price"])
                or Decimal(str(row["origQty"]))
                != Decimal(child["size"])
            ):
                continue

            matched[cid] = int(row["orderId"])

        except (ValueError, KeyError, TypeError, ArithmeticError):
            continue

    return matched


def _reconcile_batch(
    transport, credentials, children, native, side,
    receipt, *, read_cache=None,
):
    """Reconcile transmitted children after submission."""

    if receipt["state"] == "rejected":
        return [
            {
                "client_order_id": child["client_order_id"],
                "status": "rejected",
                "error": receipt.get("reason"),
                "tx_id": receipt.get("tx_id"),
            }
            for child in children
        ]

    if read_cache is None:
        read_cache = {}

    expected_ids = {
        child["client_order_id"] for child in children
    }

    matched = {}
    fill_evidence = {}

    if receipt["state"] == "processed":
        matched.update({
            cid: oid
            for cid, oid in _receipt_order_map(
                receipt
            ).items()
            if cid in expected_ids
        })

    def cached_rows(kind, attempt, loader):
        key = (kind, attempt)

        if key not in read_cache:
            try:
                read_cache[key] = loader()
            except Exception:
                read_cache[key] = []

        return read_cache[key]

    def history_rows(path):
        params = {
            "address": credentials["address"],
            "symbol": native,
            "limit": 1000,
        }

        if path.endswith("userTrades"):
            params["isDegen"] = "false"

        result = _get_json(
            transport.http, path, params
        )

        if not isinstance(result, dict):
            return []

        rows = result.get("data")

        return rows if isinstance(rows, list) else []

    for attempt in range(3):

        if len(matched) == len(children):
            break

        rows = cached_rows(
            "open", attempt,
            lambda: _open_orders(
                transport.http,
                credentials,
                native,
            ),
        )

        matched.update(
            _match_open_orders(
                rows, children, native, side
            )
        )

        if len(matched) == len(children):
            break

        trades = cached_rows(
            "trades", attempt,
            lambda: history_rows("/fapi/v1/userTrades"),
        )

        for child in children:

            cid = child["client_order_id"]

            if cid in matched:
                continue

            try:
                fill = _match_user_trade_fills(
                    trades,
                    credentials,
                    native,
                    side,
                    child,
                    receipt.get("tx_id"),
                )

                # A resting order may fill in a later
                # transaction, after its placement.
                if fill is None:
                    fill = _match_user_trade_fills(
                        trades,
                        credentials,
                        native,
                        side,
                        child,
                        None,
                    )

                if fill is not None:

                    if fill["order_id"] in matched.values():
                        continue

                    matched[cid] = fill["order_id"]

                    fill_evidence[cid] = {
                        "executed_size": fill["executed"],
                        "average_fill_price":
                            fill["average_price"],
                        "fill_status": (
                            "filled"
                            if _amount(fill["executed"])
                            == _amount(child["size"])
                            else "partially_filled"
                        ),
                    }

            except (ValueError, KeyError, TypeError, ArithmeticError):
                continue

        if len(matched) == len(children):
            break

        history = cached_rows(
            "history", attempt,
            lambda: history_rows("/fapi/v1/orderHistory"),
        )

        for child in children:

            cid = child["client_order_id"]

            if cid in matched:
                continue

            # Do not infer identity from price and size
            # when duplicate children exist in this batch.
            same_shape = sum(
                _amount(other["price"]) == _amount(child["price"])
                and _amount(other["size"]) == _amount(child["size"])
                for other in children
            )

            if same_shape != 1:
                continue

            try:
                row = _history_match(
                    history,
                    receipt.get("tx_id"),
                    native,
                    side,
                    child,
                    "limit",
                )

                if row is None:
                    continue

                if row.get("kind") != "LIMIT":
                    continue

                status = str(row.get("status") or "").upper()

                if status not in {
                    "NEW", "PARTIALLY_FILLED", "FILLED"
                }:
                    continue

                oid = int(row["id"])

                if oid <= 0 or oid in matched.values():
                    continue

                executed = _amount(
                    row.get("executedQty") or "0"
                )

                if not 0 <= executed <= _amount(child["size"]):
                    continue

                if (
                    status == "FILLED"
                    and executed != _amount(child["size"])
                ):
                    continue

                matched[cid] = oid

                if executed > 0:
                    fill_evidence[cid] = {
                        "executed_size": str(executed),
                        "fill_status": (
                            "filled"
                            if executed == _amount(child["size"])
                            else "partially_filled"
                        ),
                    }

            except (ValueError, KeyError, TypeError, ArithmeticError):
                continue

        if len(matched) == len(children):
            break

        if attempt < 2:
            time.sleep(0.25)

    reports = []

    for child in children:

        cid = child["client_order_id"]

        if cid in matched:
            reports.append({
                "client_order_id": cid,
                "order_id": matched[cid],
                "status": "accepted",
                "tx_id": receipt.get("tx_id"),
                **fill_evidence.get(cid, {}),
            })

        else:
            reports.append({
                "client_order_id": cid,
                "status": "unknown",
                "tx_id": receipt.get("tx_id"),
                "error": (
                    receipt.get("reason")
                    or "BULLET_CHILD_STATUS_UNCONFIRMED"
                ),
            })

    return reports


# ----------------------------------------------------
# Centralized progress reporting and native batching
# ----------------------------------------------------

def _emit_batch_progress(callback, placed, total):
    try:
        emit_progress(
            callback,
            status="submitting",
            placed=placed,
            total=total,
        )
    except Exception:
        pass


def _run_native_batches(
    credentials, native, market_id, side, children,
    *,
    transport=DEFAULT_TRANSPORT,
    batch_size=NATIVE_BATCH_SIZE,
    on_progress=None,
):
    if not children or batch_size < 1:
        raise ValueError("INVALID_BULLET_BATCH")

    identifiers = [
        child["client_order_id"] for child in children
    ]

    if len(set(identifiers)) != len(identifiers):
        raise ValueError("DUPLICATE_BULLET_CLIENT_IDS")

    # Exact serialization only. Prepare every wire call
    # before submitting the first native transaction.
    prepared = [
        (
            children[i:i + batch_size],
            _place_call(
                market_id,
                children[i:i + batch_size],
                side,
            ),
        )
        for i in range(0, len(children), batch_size)
    ]

    reports = []
    submitted = []
    batch_count = 0
    attempted = 0
    venue_blocked = False

    _emit_batch_progress(
        on_progress, 0, len(children)
    )

    with _NativeTransport(
        credentials, transport
    ) as connection:
        for chunk, call in prepared:
            batch_count += 1
            start = time.perf_counter()

            receipt = connection.submit(
                call, "ORDER.PLACE"
            )

            elapsed_ms = round(
                (time.perf_counter() - start) * 1000, 2
            )

            submitted.append(
                (chunk, receipt, elapsed_ms)
            )

            attempted += len(chunk)

            _emit_batch_progress(
                on_progress, attempted, len(children)
            )

            # Respect explicit venue access/rate restrictions.
            # Ordinary child rejection or uncertainty does
            # not interrupt subsequent independent batches.
            if receipt.get("reason") in {
                "BULLET_HTTP_401",
                "BULLET_HTTP_403",
                "BULLET_HTTP_418",
                "BULLET_HTTP_429",
            }:
                venue_blocked = True
                break

        # No exchange order-status reads occur until
        # the submission loop has finished.
        read_cache = {}

        if venue_blocked:
            read_cache = {
                (kind, attempt): []
                for kind in ("open", "trades", "history")
                for attempt in range(3)
            }

        accepted_ids = set()

        for batch, (chunk, receipt, elapsed_ms) in enumerate(
            submitted, 1
        ):
            outcomes = _reconcile_batch(
                connection,
                credentials,
                chunk,
                native,
                side,
                receipt,
                read_cache=read_cache,
            )

            for row in outcomes:

                if row["status"] == "accepted":
                    oid = row["order_id"]

                    if oid in accepted_ids:
                        row.pop("order_id", None)
                        row["status"] = "unknown"
                        row["error"] = "DUPLICATE_EXCHANGE_ORDER_ID"
                    else:
                        accepted_ids.add(oid)

                row["batch"] = batch
                row["ack_ms"] = elapsed_ms

            reports.extend(outcomes)

    for child in children[len(reports):]:
        reports.append({
            "client_order_id": child["client_order_id"],
            "status": "unsubmitted",
        })

    return reports, batch_count


# ----------------------------------------------------
# Exact native group cancellation
# ----------------------------------------------------

def _cancel_native_batch(
    credentials, native, market_id, order_ids,
    *, transport=DEFAULT_TRANSPORT,
):
    wanted = {int(value) for value in order_ids}

    if not wanted or 0 in wanted:
        raise ValueError("INVALID_BULLET_ORDER_IDS")

    with _NativeTransport(
        credentials, transport
    ) as connection:
        before = _open_orders(
            connection.http, credentials, native
        )

        existing = {
            int(row["orderId"])
            for row in before
            if row.get("symbol") == native
            and row.get("isTrigger") is False
            and int(row["marketId"]) == market_id
        }

        targeted = sorted(wanted & existing)

        if targeted:
            call = _cancel_call(
                market_id,
                [
                    {"order_id": oid}
                    for oid in targeted
                ],
            )

            receipt = connection.submit(
                call, "ORDER.CANCEL"
            )
        else:
            receipt = {"state": "already_absent"}

        remaining = None

        for attempt in range(4):
            try:
                after = _open_orders(
                    connection.http,
                    credentials,
                    native,
                )

                remaining = wanted & {
                    int(row["orderId"])
                    for row in after
                    if row.get("symbol") == native
                    and row.get("isTrigger") is False
                }

                if not remaining:
                    break

            except Exception:
                remaining = None

            if attempt < 3:
                time.sleep(0.2)

    return {
        "requested": len(wanted),
        "targeted": len(targeted),
        "confirmed_absent": (
            len(wanted - remaining)
            if remaining is not None else 0
        ),
        "remaining": (
            sorted(remaining)
            if remaining is not None else None
        ),
        "verified": remaining == set(),
        "transaction_state": receipt["state"],
        "tx_id": receipt.get("tx_id"),
    }


# ----------------------------------------------------
# Canonical LocalDex ladder execution result
# ----------------------------------------------------

def _handle_ladder_live(account, request):
    credentials = _require_credentials(account)

    native, market_id, side, children = (
        _confirmed_orders(request)
    )

    reports, batch_count = _run_native_batches(
        credentials,
        native,
        market_id,
        side,
        children,
        on_progress=request.get("on_progress"),
    )

    accepted = sum(
        row["status"] == "accepted"
        for row in reports
    )

    rejected = sum(
        row["status"] == "rejected"
        for row in reports
    )

    unknown = sum(
        row["status"] == "unknown"
        for row in reports
    )

    unsubmitted = sum(
        row["status"] == "unsubmitted"
        for row in reports
    )

    accepted_volume = sum(
        (
            Decimal(child["size"])
            for child, report in zip(children, reports)
            if report["status"] == "accepted"
        ),
        Decimal("0"),
    )

    verified = accepted == len(children)

    result = CanonicalLadderResult(
        symbol=native,
        side=side,
        distribution=request["distribution"],
        requested_order_count=len(children),
        submitted_order_count=accepted,
        requested_volume=str(request["total_volume"]),
        submitted_volume=str(accepted_volume),
        batch_count=batch_count,
        verified=verified,
        partial=bool(
            unknown or (accepted and not verified)
        ),
        status=(
            "success" if verified
            else "unknown" if unknown
            else "partial" if accepted
            else "failed"
        ),
        accepted_child_count=accepted,
        rejected_child_count=rejected,
        uncertain_child_count=unknown,
        not_attempted_child_count=unsubmitted,
        child_order_ids=[
            str(row["order_id"])
            for row in reports
            if row["status"] == "accepted"
        ],
        batches=reports,
        exchange_reason=next(
            (
                row["error"] for row in reports
                if row.get("error")
            ),
            None,
        ),
    )

    data = {
        "execution": "batch",
        "transport": DEFAULT_TRANSPORT,
        "native_batch_size": NATIVE_BATCH_SIZE,
        "requested": len(children),
        "accepted": accepted,
        "rejected": rejected,
        "unknown": unknown,
        "unsubmitted": unsubmitted,
    }

    if verified:
        return make_success(
            "ladder", name, account,
            ladder=result, data=data,
        )

    return make_failure(
        "ladder", name, account,
        (
            "BULLET_ORDER_STATUS_UNKNOWN"
            if unknown
            else "BULLET_LADDER_INCOMPLETE"
        ),
        "Bullet ladder incomplete. Review child outcomes.",
        ladder=result,
        data=data,
    )


# ----------------------------------------------------
# Canonical account and instrument operations
# ----------------------------------------------------

from ..canonical import (
    CanonicalInstrument,
    CanonicalMarketPrice,
    CanonicalPortfolioSummary,
    CanonicalPosition,
    CanonicalOrderGroup,
    normalize_balance,
)


def capabilities():
    return [
        "balance",
        "positions_orders",
        "list_instruments",
        "resolve_instrument",
        "market_price",
        "ladder",
        "new_order",
        "cancel_orders",
        "cancel_order_group",
        "positions_management",
        "close_position",
        "set_tp",
        "set_sl",
    ]


def _amount(value):
    number = Decimal(str(value))

    if not number.is_finite():
        raise ValueError("INVALID_BULLET_AMOUNT")

    return number


def _amount_text(value):
    return format(_amount(value), "f")


def _bullet_side(value):
    return {
        "bid": "buy",
        "ask": "sell",
        "buy": "buy",
        "sell": "sell",
    }.get(str(value).strip().lower())


def _display_symbol(native):
    symbol = str(native)

    if symbol.endswith("-USD"):
        return symbol[:-4]

    return symbol


def _account_payload(session, credentials):
    payload = _get_json(
        session,
        "/fapi/v3/account",
        {"address": credentials["address"]},
    )

    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("positions"), list)
    ):
        raise RuntimeError("INVALID_BULLET_ACCOUNT")

    return payload


def _requested_symbol(request):
    return str(
        request.get("native_symbol")
        or request.get("exchange_instrument")
        or request.get("symbol")
        or request.get("requested_symbol")
        or ""
    ).strip()


def _canonical_instrument(row, account, requested):
    snapshot = _constraint_snapshot(row, account)

    native = snapshot["symbol"]
    base = str(row["baseAsset"])
    quote = str(row["quoteAsset"])

    return CanonicalInstrument(
        requested_symbol=str(requested),
        symbol=native,
        display_name=native,
        native_symbol=native,
        display_symbol=native,
        base=base,
        quote=quote,
        market_type="perp",
        price_increment=snapshot["price_increment"],
        size_increment=snapshot["size_increment"],
        minimum_size=snapshot["minimum_size"],
        minimum_notional=snapshot["minimum_notional"],
    )


def _handle_instruments(account, request, operation):
    _require_credentials(account)

    requested = _requested_symbol(request)

    with requests.Session() as session:

        metadata = _get_json(
            session, "/fapi/v1/exchangeInfo"
        )

        if operation == "list_instruments":

            query = str(
                request.get("query") or requested
            ).strip().upper()

            rows = [
                row for row in metadata["symbols"]
                if row.get("status") == "TRADING"
                and (
                    not query
                    or query in str(row["symbol"]).upper()
                    or query in str(
                        row["baseAsset"]
                    ).upper()
                )
            ]

            instruments = [
                _canonical_instrument(
                    row, account, query
                ).to_dict()
                for row in sorted(
                    rows, key=lambda row: row["symbol"]
                )
            ]

            if request.get("include_liquidity") and instruments:
                from plugins.trade.canonical import market_liquidity_metadata

                def snapshot(endpoint):
                    try:
                        data = _get_json(session, endpoint)

                        if isinstance(data, dict):
                            data = [data]

                        if isinstance(data, list):
                            return {
                                str(row.get("symbol") or "").upper(): row
                                for row in data
                                if isinstance(row, dict)
                                and row.get("symbol")
                            }

                    except Exception:
                        pass

                    return {}

                tickers = snapshot("/fapi/v1/ticker/24hr")
                oi_rows = snapshot("/fapi/v1/openInterest")

                for instrument in instruments:
                    native = str(
                        instrument.get("native_symbol")
                        or instrument.get("symbol")
                        or ""
                    ).upper()

                    ticker = tickers.get(native, {})
                    oi = oi_rows.get(native, {})
                    quote = str(instrument.get("quote") or "").upper()

                    instrument.update(market_liquidity_metadata(
                        open_interest=oi.get("openInterest"),
                        volume_24h_usd=(
                            ticker.get("quoteVolume")
                            if quote in {"USD", "USDC", "USDT"}
                            else None
                        ),
                    ))

            return make_success(
                operation, name, account,
                data={"instruments": instruments},
            )

        row = _resolve_market(metadata, requested)

        instrument = _canonical_instrument(
            row, account, requested
        )

        if operation == "resolve_instrument":
            return make_success(
                operation, name, account,
                instrument=instrument,
            )

        prices = _get_json(
            session,
            "/fapi/v1/premiumIndex",
            {"symbol": instrument.native_symbol},
        )

    if isinstance(prices, dict):
        prices = [prices]

    matching = [
        item for item in prices
        if item.get("symbol") == instrument.native_symbol
    ]

    if len(matching) != 1:
        raise RuntimeError("BULLET_MARKET_PRICE_UNAVAILABLE")

    quote = matching[0]
    mark = _amount(quote["markPrice"])

    if mark <= 0:
        raise RuntimeError("BULLET_MARKET_PRICE_UNAVAILABLE")

    market_price = CanonicalMarketPrice(
        market=instrument.native_symbol,
        **instrument.to_dict(),
        mark_price=_amount_text(mark),
        price=_amount_text(mark),
        oracle_price=(
            _amount_text(quote["indexPrice"])
            if quote.get("indexPrice") is not None
            else None
        ),
        funding_rate=(
            _amount_text(quote["lastFundingRate"])
            if quote.get("lastFundingRate") is not None
            else None
        ),
        last_updated_time=(
            str(quote["time"])
            if quote.get("time") is not None
            else None
        ),
    )

    return make_success(
        operation, name, account,
        instrument=instrument,
        market_price=market_price,
    )


def _handle_balance(account):
    credentials = _require_credentials(account)

    with requests.Session() as session:
        payload = _account_payload(
            session, credentials
        )

    # Bullet's account equity and margin totals
    # are USD-valued, not raw USDC token amounts.

    balance = normalize_balance(
        payload["totalMarginBalance"], "USD"
    )

    total_position_value = sum(
        (
            abs(_amount(row["notional"]))
            for row in payload["positions"]
        ),
        Decimal("0"),
    )

    summary = CanonicalPortfolioSummary(
        account_value=balance.value,
        withdrawable=normalize_balance(
            payload["maxWithdrawAmount"], "USD"
        ).value,
        margin_used=normalize_balance(
            payload["totalInitialMargin"], "USD"
        ).value,
        total_position_value=normalize_balance(
            total_position_value, "USD"
        ).value,
        unit="USD",
    )

    return make_success(
        "balance", name, account,
        balance=balance,
        portfolio_summary=summary,
        data={
            "balance_scope": "cross_equity",
            "available_balance": _amount_text(
                payload["availableBalance"]
            ),
        },
    )


def _order_classification(row):

    order_type = str(
        row["orderType"]
    ).upper()

    trigger = row.get("isTrigger")

    if trigger is True:

        return {
            "STOP": "stop_loss",
            "TAKE_PROFIT": "take_profit",
        }.get(order_type, "trigger")

    if trigger is not False:
        raise ValueError("INVALID_BULLET_ORDER_NAMESPACE")

    if order_type == "LIMIT" and not row["reduceOnly"]:
        return "entry_limit"

    return "other"


def _position_protections(orders, native, closing_side):

    result = {
        "take_profit": [],
        "stop_loss": [],
    }

    for row in orders:

        if row.get("symbol") != native:
            continue

        if row.get("isTrigger") is not True:
            continue

        if row.get("reduceOnly") is not True:
            continue

        if _bullet_side(row["side"]) != closing_side:
            continue

        kind = _order_classification(row)

        if kind in result:
            result[kind].append(row)

    return result


def _single_trigger_price(rows):

    prices = {
        _amount(row["stopPrice"])
        for row in rows
        if row.get("stopPrice") is not None
    }

    if len(prices) == 1:
        return _amount_text(next(iter(prices)))

    return None



def _bullet_funding_key(row, size):
    if not isinstance(row, dict):
        return None

    market = row.get("marketId")
    symbol = str(row.get("symbol") or "").strip().upper()

    if market is None or not symbol or size is None:
        return None

    try:
        quantity = _amount(size)
    except Exception:
        return None

    if not quantity.is_finite() or quantity == 0:
        return None

    return str(market), symbol, quantity


def _fetch_bullet_position_funding(session, credentials):
    """Read native funding from Bullet's extended account endpoint."""
    from plugins.trade.canonical import native_funding_text

    try:
        payload = _get_json(
            session,
            "/api/v1/account",
            {"address": credentials["address"]},
        )

        rows = payload.get("positions")

        if not isinstance(rows, list):
            raise ValueError("Invalid Bullet extended account payload")

        result = {}
        duplicates = set()

        for row in rows:
            if not isinstance(row, dict):
                continue

            position = row.get("position")

            if not isinstance(position, dict):
                continue

            key = _bullet_funding_key(
                row, position.get("size")
            )

            if key is None:
                continue

            if key in result or key in duplicates:
                result.pop(key, None)
                duplicates.add(key)
                continue

            amount = native_funding_text(
                position.get("fundingPaymentsOnPosition")
            )

            if amount is not None:
                result[key] = amount

        return result

    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning(
            "Bullet native funding unavailable (%s)",
            type(exc).__name__,
        )

        return {}


def _canonical_positions(rows, orders, funding_by_position=None):

    positions = []

    for row in rows:

        amount = _amount(row["positionAmt"])

        if amount == 0:
            continue

        native = str(row["symbol"])

        position_side = (
            "long" if amount > 0 else "short"
        )

        closing_side = (
            "sell" if amount > 0 else "buy"
        )

        protection = _position_protections(
            orders, native, closing_side
        )

        tp = protection["take_profit"]
        sl = protection["stop_loss"]

        pnl = _amount_text(row["unrealizedProfit"])

        funding_amount = (funding_by_position or {}).get(
            _bullet_funding_key(row, row.get("positionAmt"))
        )

        positions.append(CanonicalPosition(
            symbol=_display_symbol(native),
            exchange_instrument=native,
            side=position_side,
            size=_amount_text(abs(amount)),
            entry_price=_amount_text(row["entryPrice"]),
            pnl=pnl,
            pnl_usd=pnl,
            funding_amount=funding_amount,
            funding_currency="USDC" if funding_amount is not None else None,
            mark=_amount_text(row["markPrice"]),
            tp=_single_trigger_price(tp),
            sl=_single_trigger_price(sl),
            tp_count=len(tp),
            sl_count=len(sl),
        ))

    return positions


def _canonical_order_groups(rows):

    groups = {}

    for row in rows:

        native = str(row["symbol"])
        side = _bullet_side(row["side"])

        if side is None:
            raise ValueError("INVALID_BULLET_ORDER_SIDE")

        kind = _order_classification(row)

        reduce_only = row.get("reduceOnly")

        if not isinstance(reduce_only, bool):
            raise ValueError("INVALID_BULLET_REDUCE_ONLY")

        key = (
            native,
            side,
            kind,
            reduce_only,
            str(row["orderType"]).upper(),
        )

        size = (
            _amount(row["origQty"])
            - _amount(row["executedQty"])
        )

        if size < 0:
            raise ValueError("INVALID_BULLET_REMAINING_SIZE")

        limit_price = _amount(row["price"])

        trigger_price = (
            _amount(row["stopPrice"])
            if row.get("isTrigger") is True
            and row.get("stopPrice") is not None
            else None
        )

        display_price = (
            trigger_price
            if trigger_price is not None
            else limit_price
        )

        groups.setdefault(key, []).append({
            "size": size,
            "price": display_price,
            "limit": limit_price,
            "trigger": trigger_price,
            "id": str(row["orderId"]),
        })

    result = []

    for key, items in sorted(groups.items()):

        native, side, kind, reduce_only, order_type = key

        size = sum(
            (item["size"] for item in items),
            Decimal("0"),
        )

        weighted = sum(
            (
                item["price"] * item["size"]
                for item in items
            ),
            Decimal("0"),
        )

        prices = [item["price"] for item in items]

        triggers = {
            item["trigger"] for item in items
        }

        limits = {
            item["limit"] for item in items
        }

        result.append(CanonicalOrderGroup(
            symbol=_display_symbol(native),
            exchange_instrument=native,
            side=side,
            order_count=len(items),
            total_size=_amount_text(size),
            vwap=_amount_text(
                weighted / size if size else Decimal("0")
            ),
            min_price=_amount_text(min(prices)),
            max_price=_amount_text(max(prices)),
            classification=kind,
            display_type=order_type,
            reduce_only=reduce_only,
            trigger_price=(
                _amount_text(next(iter(triggers)))
                if len(triggers) == 1
                and None not in triggers
                else None
            ),
            limit_price=(
                _amount_text(next(iter(limits)))
                if len(limits) == 1
                else None
            ),
            order_ids=[
                item["id"] for item in items
            ],
        ))

    return result


def _handle_positions_orders(account, operation):

    credentials = _require_credentials(account)

    with requests.Session() as session:

        payload = _account_payload(
            session, credentials
        )

        funding_by_position = {}

        if any(
            isinstance(row, dict)
            and _bullet_funding_key(
                row, row.get("positionAmt")
            ) is not None
            for row in payload["positions"]
        ):
            funding_by_position = _fetch_bullet_position_funding(
                session, credentials
            )

        rows = _open_orders(
            session, credentials
        )

    positions = _canonical_positions(
        payload["positions"], rows, funding_by_position
    )

    if operation == "positions_management":
        return make_success(
            operation, name, account,
            positions=positions,
        )

    return make_success(
        operation, name, account,
        positions=positions,
        open_order_count=len(rows),
        order_groups=_canonical_order_groups(rows),
    )


def execute(request):

    operation = str(
        request.get("operation") or ""
    ).strip().lower()

    account = str(
        request.get("account") or ""
    ).strip().lower()

    try:

        if operation == "balance":
            return _handle_balance(account)

        if operation in {
            "positions_orders",
            "positions_management",
        }:
            return _handle_positions_orders(
                account, operation
            )

        if operation in {
            "list_instruments",
            "resolve_instrument",
            "market_price",
        }:
            return _handle_instruments(
                account, request, operation
            )

        if operation in {
            "ladder", "new_order", "market_order",
            "cancel_orders", "cancel_order_group",
            "close_position", "set_tp", "set_sl",
        }:
            if str(
                request.get("dry_run") or ""
            ).lower() in {"true", "1", "yes"}:
                return make_failure(
                    operation, name, account,
                    "DRY_RUN_UNSUPPORTED",
                    "No live orders were submitted.",
                )

            _verify_delegate_parent(
                _require_credentials(account)
            )

            if operation == "ladder":
                return _handle_ladder_live(
                    account, request
                )

            if operation in {
                "new_order", "market_order"
            }:
                return _handle_new_order(
                    account, request
                )

            if operation == "close_position":
                return _handle_close_position(
                    account, request
                )

            if operation in {"set_tp", "set_sl"}:
                return _handle_set_protection(
                    account, request
                )

            return _handle_cancel_order_group(
                account, request
            )

        return make_failure(
            operation, name, account,
            "NOT_IMPLEMENTED",
            "Bullet operation is not implemented.",
        )

    except requests.RequestException:

        return make_failure(
            operation, name, account,
            "BULLET_CONNECTION_ERROR",
            "Bullet connection failed. Review any "
            "uncertain write before retrying.",
        )

    except Exception as exc:

        message = str(exc)

        code = (
            message
            if re.fullmatch(
                r"[A-Z][A-Z0-9_]{2,100}", message
            )
            else "BULLET_REQUEST_ERROR"
        )

        return make_failure(
            operation, name, account,
            code,
            f"Bullet operation failed ({code}).",
        )


# ----------------------------------------------------
# Single orders and scoped cancellation
# ----------------------------------------------------

import secrets

from decimal import ROUND_FLOOR, ROUND_CEILING

from ..canonical import (
    CanonicalOrderResult,
    CanonicalCancelGroupResult,
)

# IOC execution price protection. This is not
# a ladder calculation or an account execution lock.
IOC_SLIPPAGE = Decimal("0.01")

NATIVE_CANCEL_BATCH_SIZE = 10


def _verify_delegate_parent(credentials):

    with requests.Session() as session:

        result = _get_json(
            session,
            "/api/v1/delegateOf",
            {
                "address":
                credentials["delegate_address"]
            },
        )

    if (
        not isinstance(result, dict)
        or result.get("parent") != credentials["address"]
    ):
        raise ValueError("BULLET_DELEGATE_ACCOUNT_MISMATCH")


def _write_instrument(session, account, request):

    metadata = _get_json(
        session, "/fapi/v1/exchangeInfo"
    )

    row = _resolve_market(
        metadata, _requested_symbol(request)
    )

    return _constraint_snapshot(row, account)


def _positive_amount(value):

    number = _amount(value)

    if number <= 0:
        raise ValueError("INVALID_BULLET_ORDER_AMOUNT")

    return number


def _validate_single_order(
    snapshot, price, size, reduce_only=False
):

    price = _positive_amount(price)
    size = _positive_amount(size)

    tick = _positive_amount(
        snapshot["price_increment"]
    )

    step = _positive_amount(
        snapshot["size_increment"]
    )

    if price % tick:
        raise ValueError("BULLET_INVALID_PRICE_INCREMENT")

    if size % step:
        raise ValueError("BULLET_INVALID_SIZE_INCREMENT")

    minimum = _amount(snapshot["minimum_size"])
    maximum = _amount(snapshot["maximum_size"])

    if not reduce_only and size < minimum:
        raise ValueError("BULLET_BELOW_MINIMUM_SIZE")

    if maximum > 0 and size > maximum:
        raise ValueError("BULLET_ABOVE_MAXIMUM_SIZE")

    minimum_notional = _amount(
        snapshot["minimum_notional"]
    )

    if (
        not reduce_only
        and price * size < minimum_notional
    ):
        raise ValueError("BULLET_BELOW_MINIMUM_NOTIONAL")

    lower = _amount(
        snapshot.get("minimum_limit_price", "0")
    )

    upper = _amount(
        snapshot.get("maximum_limit_price", "0")
    )

    if lower > 0 and price < lower:
        raise ValueError("BULLET_PRICE_BELOW_LIMIT")

    if upper > 0 and price > upper:
        raise ValueError("BULLET_PRICE_ABOVE_LIMIT")


def _make_ioc_price(session, snapshot, side):

    book = _get_json(
        session,
        "/fapi/v1/depth",
        {
            "symbol": snapshot["symbol"],
            "limit": 5,
        },
    )

    tick = _positive_amount(
        snapshot["price_increment"]
    )

    if side == "buy":

        reference = _positive_amount(
            book["asks"][0][0]
        )

        protected = reference * (
            Decimal("1") + IOC_SLIPPAGE
        )

        maximum = _amount(
            snapshot.get("maximum_limit_price", "0")
        )

        if maximum > 0:
            protected = min(protected, maximum)

        price = (
            (protected / tick).to_integral_value(
                rounding=ROUND_FLOOR
            ) * tick
        )

        if price < reference:
            raise ValueError("BULLET_IOC_PRICE_UNAVAILABLE")

    elif side == "sell":

        reference = _positive_amount(
            book["bids"][0][0]
        )

        protected = reference * (
            Decimal("1") - IOC_SLIPPAGE
        )

        minimum = _amount(
            snapshot.get("minimum_limit_price", "0")
        )

        if minimum > 0:
            protected = max(protected, minimum)

        price = (
            (protected / tick).to_integral_value(
                rounding=ROUND_CEILING
            ) * tick
        )

        if price > reference:
            raise ValueError("BULLET_IOC_PRICE_UNAVAILABLE")

    else:
        raise ValueError("INVALID_SIDE")

    return _positive_amount(price)


def _history_match(
    rows, tx_id, native, side, child, order_type
):

    if not tx_id:
        return None

    matches = []

    for row in rows:

        if row.get("symbol") != native:
            continue

        if _bullet_side(row.get("side")) != side:
            continue

        if tx_id not in (row.get("txHashes") or []):
            continue

        if row.get("kind") not in {"LIMIT", "MARKET"}:
            continue

        if _amount(row["origQty"]) != _amount(child["size"]):
            continue

        if (
            order_type != "ioc"
            and _amount(row["price"]) != _amount(child["price"])
        ):
            continue

        matches.append(row)

    if len(matches) != 1:
        return None

    return matches[0]


def _order_history(
    session, credentials, native
):

    result = _get_json(
        session,
        "/fapi/v1/orderHistory",
        {
            "address": credentials["address"],
            "symbol": native,
            "limit": 100,
        },
    )

    if (
        not isinstance(result, dict)
        or not isinstance(result.get("data"), list)
    ):
        raise RuntimeError("INVALID_BULLET_ORDER_HISTORY")

    return result["data"]



def _match_user_trade_fills(
    rows, credentials, native, side, child, tx_id
):

    expected_cid = str(child["client_order_id"])
    requested = _amount(child["size"])

    fills = {}

    for row in rows:

        if row.get("address") != credentials["address"]:
            continue

        if row.get("symbol") != native:
            continue

        if row.get("isDegen") is not False:
            continue

        if _bullet_side(row.get("side")) != side:
            continue

        if str(row.get("clientOrderId")) != expected_cid:
            continue

        actual_tx = row.get("txHash")

        if not actual_tx:
            continue

        if tx_id and actual_tx != tx_id:
            continue

        fill_id = int(row["id"])
        order_id = int(row["orderId"])

        quantity = _positive_amount(row["qty"])
        price = _positive_amount(row["price"])

        if fill_id <= 0 or order_id <= 0:
            raise ValueError("INVALID_BULLET_FILL_ID")

        value = (
            order_id, actual_tx, quantity, price
        )

        if fill_id in fills and fills[fill_id] != value:
            raise ValueError("BULLET_CONFLICTING_FILL_RECORD")

        fills[fill_id] = value

    if not fills:
        return None

    identities = {
        (row[0], row[1])
        for row in fills.values()
    }

    if len(identities) != 1:
        raise ValueError("BULLET_AMBIGUOUS_FILL_IDENTITY")

    order_id, actual_tx = next(iter(identities))

    executed = sum(
        (row[2] for row in fills.values()),
        Decimal("0"),
    )

    if executed > requested:
        raise ValueError("BULLET_EXCESS_EXECUTED_SIZE")

    notional = sum(
        (row[2] * row[3] for row in fills.values()),
        Decimal("0"),
    )

    return {
        "order_id": order_id,
        "tx_id": actual_tx,
        "executed": _amount_text(executed),
        "average_price": _amount_text(
            notional / executed
        ),
    }


def _user_trade_fills(
    session, credentials, native, side, child, tx_id
):

    payload = _get_json(
        session,
        "/fapi/v1/userTrades",
        {
            "address": credentials["address"],
            "symbol": native,
            "limit": 100,
            "isDegen": "false",
        },
    )

    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("data"), list)
    ):
        raise RuntimeError("INVALID_BULLET_TRADE_HISTORY")

    return _match_user_trade_fills(
        payload["data"],
        credentials,
        native,
        side,
        child,
        tx_id,
    )


def _submit_single_order(
    credentials, snapshot, side, child,
    order_type, reduce_only=False,
):

    native = snapshot["symbol"]
    requested = _amount(child["size"])

    call = _place_call(
        snapshot["market_id"],
        [child],
        side,
        order_type=order_type,
        reduce_only=reduce_only,
    )

    with _NativeTransport(
        credentials, DEFAULT_TRANSPORT
    ) as connection:

        receipt = connection.submit(
            call, "ORDER.PLACE"
        )

        result = {
            "state": "unknown",
            "tx_id": receipt.get("tx_id"),
            "order_id": None,
            "executed": "0",
            "average_price": None,
        }

        if receipt["state"] == "rejected":

            result["state"] = "rejected"
            result["reason"] = receipt.get("reason")

            return result

        for attempt in range(6):

            # Limit orders can be verified directly
            # from an exact matching open order.

            if order_type != "ioc":

                try:

                    matched = _match_open_orders(
                        _open_orders(
                            connection.http,
                            credentials,
                            native,
                        ),
                        [child],
                        native,
                        side,
                        reduce_only=reduce_only,
                    )

                    cid = child["client_order_id"]

                    if cid in matched:

                        result["state"] = "accepted"
                        result["order_id"] = matched[cid]

                        return result

                except Exception:
                    pass

            # Actual fills carry the exact client ID
            # and transaction hash.

            try:

                fills = _user_trade_fills(
                    connection.http,
                    credentials,
                    native,
                    side,
                    child,
                    result["tx_id"],
                )

                if fills:

                    if _amount(fills["executed"]) >= _amount(
                        result["executed"]
                    ):
                        result.update(fills)

                    if _amount(result["executed"]) == requested:

                        result["state"] = "accepted"
                        return result

            except Exception:
                pass

            # Order history can lag and temporarily
            # report an IOC as cancelled with zero fills.
            # Do not let stale history overwrite verified fills.

            try:

                history = _history_match(
                    _order_history(
                        connection.http,
                        credentials,
                        native,
                    ),
                    result["tx_id"],
                    native,
                    side,
                    child,
                    order_type,
                )

                if history is not None:

                    status = str(history["status"]).upper()

                    executed = _amount(history["executedQty"])

                    if not 0 <= executed <= requested:
                        raise ValueError(
                            "INVALID_BULLET_EXECUTED_SIZE"
                        )

                    if result["order_id"] is None:
                        result["order_id"] = history["id"]

                    if executed > _amount(result["executed"]):

                        result["executed"] = _amount_text(
                            executed
                        )

                        result["average_price"] = _amount_text(
                            history["avgPrice"]
                        )

                    if _amount(result["executed"]) == requested:

                        result["state"] = "accepted"
                        return result

                    if (
                        order_type != "ioc"
                        and status in {
                            "NEW", "PARTIALLY_FILLED"
                        }
                    ):

                        result["state"] = "accepted"
                        return result

            except Exception:
                pass

            if attempt < 5:
                time.sleep(0.3)

    # No automatic resubmission. Report actual verified
    # quantity, and distinguish uncertainty from rejection.

    if _amount(result["executed"]) > 0:
        result["state"] = "partial"

    else:
        result["state"] = "unknown"
        result["reason"] = "BULLET_FILL_NOT_CONFIRMED"

    return result



def _handle_new_order(account, request):

    credentials = _require_credentials(account)

    side = _bullet_side(request.get("side"))

    if side is None:
        raise ValueError("INVALID_SIDE")

    requested_type = str(
        request.get("order_type")
        or request.get("type")
        or "limit"
    ).lower()

    if request.get("operation") == "market_order":
        requested_type = "market"

    if requested_type not in {"limit", "market", "post_only"}:
        raise ValueError("UNSUPPORTED_BULLET_ORDER_TYPE")

    size = _positive_amount(
        request.get("volume")
        or request.get("size")
        or request.get("quantity")
    )

    reduce_only = str(
        request.get("reduce_only")
        or request.get("reduceOnly")
        or ""
    ).lower() in {"1", "true", "yes"}

    with requests.Session() as session:

        snapshot = _write_instrument(
            session, account, request
        )

        if requested_type == "market":

            price = _make_ioc_price(
                session, snapshot, side
            )

            wire_type = "ioc"

        else:

            price = _positive_amount(
                request.get("price")
            )

            wire_type = requested_type

    _validate_single_order(
        snapshot, price, size,
        reduce_only=reduce_only,
    )

    child = {
        "price": _amount_text(price),
        "size": _amount_text(size),
        "client_order_id": secrets.randbits(63) or 1,
    }

    outcome = _submit_single_order(
        credentials,
        snapshot,
        side,
        child,
        wire_type,
        reduce_only=reduce_only,
    )

    verified = outcome["state"] == "accepted"

    submitted_volume = (
        outcome["executed"]
        if requested_type == "market" or not verified
        else child["size"]
    )

    submitted_price = (
        outcome["average_price"]
        if requested_type == "market"
        and outcome["average_price"] is not None
        else child["price"]
    )

    order = CanonicalOrderResult(
        symbol=snapshot["symbol"],
        side=side,
        order_type=requested_type,
        requested_volume=child["size"],
        requested_price=(
            "" if requested_type == "market"
            else child["price"]
        ),
        submitted_volume=submitted_volume,
        submitted_price=submitted_price,
        verified=verified,
        status=(
            "success" if verified
            else outcome["state"]
        ),
        exchange_order_id=outcome["order_id"],
        client_order_id=child["client_order_id"],
    )

    data = {
        "tx_id": outcome.get("tx_id"),
        "execution": wire_type,
    }

    if requested_type == "market":
        data["ioc_limit_price"] = child["price"]

    if verified:

        return make_success(
            "new_order", name, account,
            order=order,
            data=data,
        )

    return make_failure(
        "new_order", name, account,
        "BULLET_ORDER_NOT_FULLY_CONFIRMED",
        "Bullet order was rejected, partial, "
        "or could not be fully verified.",
        order=order,
        data=data,
    )


def _regular_cancel_matches(rows, native, side, kind, ids):

    if side not in {"buy", "sell", "all"}:
        raise ValueError("BULLET_CANCEL_SIDE_REQUIRED")

    if kind not in {"limit", "entry_limit", "other"}:
        raise ValueError("BULLET_CANCEL_SCOPE_UNSUPPORTED")

    matches = []

    for row in rows:

        if row.get("symbol") != native:
            continue

        # Regular and trigger order IDs belong
        # to independent namespaces.

        if row.get("isTrigger") is not False:
            continue

        if side != "all" and _bullet_side(row["side"]) != side:
            continue

        if str(row["orderType"]).upper() != "LIMIT":
            continue

        classification = _order_classification(row)

        if kind != "limit" and classification != kind:
            continue

        if ids is not None and str(row["orderId"]) not in ids:
            continue

        matches.append(row)

    if kind == "limit" and ids is None:

        classes = {
            _order_classification(row)
            for row in matches
        }

        if len(classes) > 1:
            raise ValueError("BULLET_AMBIGUOUS_CANCEL_SCOPE")

    return matches


def _handle_cancel_order_group(account, request):

    credentials = _require_credentials(account)

    operation = str(
        request.get("operation") or "cancel_order_group"
    )

    side = str(request.get("side") or "").lower()

    kind = str(
        request.get("classification")
        or request.get("order_type")
        or ""
    ).lower()

    if kind in {
        "stop", "sl", "stop_loss",
        "stop_market", "stop_limit",
        "tp", "take_profit",
        "take_profit_market", "take_profit_limit",
    }:
        return _handle_cancel_trigger_group(
            account, request, kind
        )

    selected = request.get("order_ids")

    if selected is not None:

        if not isinstance(selected, (list, tuple)):
            raise ValueError("INVALID_BULLET_CANCEL_IDS")

        selected = {
            str(int(value)) for value in selected
        }

    with requests.Session() as session:

        snapshot = _write_instrument(
            session, account, request
        )

        native = snapshot["symbol"]

        rows = _open_orders(
            session, credentials, native
        )

    matches = _regular_cancel_matches(
        rows, native, side, kind, selected
    )

    ids = sorted({
        int(row["orderId"]) for row in matches
    })

    reports = []
    absent = 0

    for start in range(
        0, len(ids), NATIVE_CANCEL_BATCH_SIZE
    ):

        batch = ids[
            start:start + NATIVE_CANCEL_BATCH_SIZE
        ]

        summary = _cancel_native_batch(
            credentials,
            native,
            snapshot["market_id"],
            batch,
        )

        reports.append(summary)

        absent += summary["confirmed_absent"]

        if not summary["verified"]:
            break

    verified = absent == len(ids)

    result = CanonicalCancelGroupResult(
        symbol=native,
        side=side,
        targeted_order_count=len(ids),
        cancelled_order_count=absent,
        confirmed_absent_count=absent,
        remaining_target_count=len(ids) - absent,
        verified=verified,
        partial=bool(absent and not verified),
        status=(
            "success" if verified
            else "partial" if absent
            else "unknown"
        ),
        batch_count=len(reports),
        batches=reports,
        requested_cancel_count=len(ids),
        verified_cancel_count=absent,
    )

    if verified:

        return make_success(
            operation, name, account,
            cancel_group=result,
        )

    return make_failure(
        operation, name, account,
        "BULLET_CANCEL_INCOMPLETE",
        "Some orders could not be confirmed absent.",
        cancel_group=result,
    )


# ----------------------------------------------------
# Native position TP/SL and reduce-only closing
# ----------------------------------------------------

from ..canonical import CanonicalPositionActionResult


def _requested_position_side(request):

    side = str(
        request.get("side")
        or request.get("position_side")
        or ""
    ).lower()

    normalized = {
        "long": "long",
        "buy": "long",
        "short": "short",
        "sell": "short",
    }.get(side)

    if normalized is None:
        raise ValueError("BULLET_POSITION_SIDE_REQUIRED")

    return normalized


def _find_position(payload, native):

    matches = [
        row for row in payload["positions"]
        if row.get("symbol") == native
        and _amount(row["positionAmt"]) != 0
    ]

    if len(matches) > 1:
        raise ValueError("BULLET_AMBIGUOUS_POSITION")

    return matches[0] if matches else None


def _check_position_side(position, requested):

    amount = _amount(position["positionAmt"])

    actual = "long" if amount > 0 else "short"

    if actual != requested:
        raise ValueError("BULLET_POSITION_SIDE_CHANGED")

    return abs(amount)


def _handle_close_position(account, request):

    credentials = _require_credentials(account)

    position_side = _requested_position_side(request)

    closing_side = (
        "sell" if position_side == "long" else "buy"
    )

    with requests.Session() as session:

        snapshot = _write_instrument(
            session, account, request
        )

        native = snapshot["symbol"]

        position = _find_position(
            _account_payload(session, credentials),
            native,
        )

        if position is None:

            return make_success(
                "close_position", name, account,
                position_action=CanonicalPositionActionResult(
                    operation="close_position",
                    symbol=native,
                    verified=True,
                    current_size="0",
                    message="Position already closed.",
                ),
            )

        size = _check_position_side(
            position, position_side
        )

        if request.get("volume") is not None:

            if _amount(request["volume"]) != size:
                raise ValueError(
                    "BULLET_PARTIAL_CLOSE_UNSUPPORTED"
                )

        price = _make_ioc_price(
            session, snapshot, closing_side
        )

    _validate_single_order(
        snapshot,
        price,
        size,
        reduce_only=True,
    )

    child = {
        "price": _amount_text(price),
        "size": _amount_text(size),
        "client_order_id": secrets.randbits(63) or 1,
    }

    outcome = _submit_single_order(
        credentials,
        snapshot,
        closing_side,
        child,
        "ioc",
        reduce_only=True,
    )

    current = None
    read_verified = False

    with requests.Session() as session:

        for attempt in range(4):

            try:

                current = _find_position(
                    _account_payload(
                        session, credentials
                    ),
                    native,
                )

                read_verified = True

                if current is None:
                    break

            except Exception:
                read_verified = False

            if attempt < 3:
                time.sleep(0.25)

    verified = (
        read_verified
        and current is None
        and outcome["state"] != "rejected"
        and bool(outcome.get("tx_id"))
    )

    remaining = (
        abs(_amount(current["positionAmt"]))
        if current is not None
        else Decimal("0")
    )

    partial = (
        read_verified
        and current is not None
        and remaining < size
        and (
            (_amount(current["positionAmt"]) > 0)
            == (position_side == "long")
        )
    )

    result = CanonicalPositionActionResult(
        operation="close_position",
        symbol=native,
        verified=verified,
        status=(
            "success" if verified
            else "partial" if partial
            else "unknown"
        ),
        current_side=(
            "long"
            if current is not None
            and _amount(current["positionAmt"]) > 0
            else "short"
            if current is not None
            else None
        ),
        current_size=(
            _amount_text(remaining)
            if read_verified else None
        ),
        exchange_order_id=outcome.get("order_id"),
    )

    data = {
        "tx_id": outcome.get("tx_id"),
        "execution": "reduce_only_ioc",
        "ioc_limit_price": child["price"],
    }

    if verified:

        return make_success(
            "close_position", name, account,
            position_action=result,
            data=data,
        )

    return make_failure(
        "close_position", name, account,
        "BULLET_CLOSE_NOT_FULLY_CONFIRMED",
        "Position closing was partial or unverified. "
        "Review the current position before retrying.",
        position_action=result,
        data=data,
    )


def _position_tpsl_call(
    market_id, operation, trigger_price, order_price
):

    # Tpsl:
    # order_price, trigger_price, Mark=0, IOC=3.
    #
    # TpslPair:
    # Option<TP>, Option<SL>.
    #
    # size=None means full position.

    leg = (
        b"\x01"
        + _decimal_wire(order_price)
        + _decimal_wire(trigger_price)
        + b"\x00"
        + b"\x03"
    )

    if operation == "set_tp":
        pair = leg + b"\x00"

    elif operation == "set_sl":
        pair = b"\x00" + leg

    else:
        raise ValueError("INVALID_BULLET_PROTECTION_TYPE")

    return (
        b"\x07\x00\x19"
        + _uint(market_id, 2)
        + pair
        + b"\x00"  # Full position size
        + b"\x00"  # Main account
    )


def _cancel_trigger_call(market_id, ids):

    ids = list(ids)

    if not ids or any(int(value) <= 0 for value in ids):
        raise ValueError("INVALID_BULLET_TRIGGER_IDS")

    return (
        b"\x07\x00\x1a"
        + _uint(market_id, 2)
        + _uint(len(ids), 4)
        + b"".join(
            _uint(value, 8) for value in ids
        )
        + b"\x00"
    )


def _protection_order_price(
    trigger, tick, closing_side
):

    trigger = _positive_amount(trigger)
    tick = _positive_amount(tick)

    if trigger % tick:
        raise ValueError("BULLET_INVALID_TRIGGER_INCREMENT")

    if closing_side == "buy":

        price = (
            (
                trigger * (1 + IOC_SLIPPAGE) / tick
            ).to_integral_value(
                rounding=ROUND_FLOOR
            ) * tick
        )

    elif closing_side == "sell":

        price = (
            (
                trigger * (1 - IOC_SLIPPAGE) / tick
            ).to_integral_value(
                rounding=ROUND_CEILING
            ) * tick
        )

    else:
        raise ValueError("INVALID_SIDE")

    return _positive_amount(price)


def _validate_protection_direction(
    operation, position_side, trigger, mark
):

    above = (
        (operation == "set_tp" and position_side == "long")
        or
        (operation == "set_sl" and position_side == "short")
    )

    if above and trigger <= mark:
        raise ValueError("BULLET_TRIGGER_MUST_BE_ABOVE_MARK")

    if not above and trigger >= mark:
        raise ValueError("BULLET_TRIGGER_MUST_BE_BELOW_MARK")


def _native_trigger_map(session, credentials, snapshot):

    payload = _get_json(
        session,
        "/api/v1/account",
        {"address": credentials["address"]},
    )

    rows = payload.get("perpTriggerOrders")

    if not isinstance(rows, list):
        raise RuntimeError("INVALID_BULLET_TRIGGER_RESPONSE")

    result = {}

    for row in rows:

        if row.get("symbol") != snapshot["symbol"]:
            continue

        if int(row["marketId"]) != snapshot["market_id"]:
            continue

        oid = int(row["triggerOrderId"])

        if oid in result:
            raise RuntimeError("DUPLICATE_BULLET_TRIGGER_ID")

        result[oid] = row

    return result


def _assert_unlinked_triggers(mapping, ids):

    for oid in ids:

        if oid not in mapping:
            raise RuntimeError(
                "BULLET_TRIGGER_SCOPE_UNCONFIRMED"
            )

        if mapping[oid].get("linkedTriggerOrderId") is not None:

            raise ValueError(
                "BULLET_LINKED_TPSL_REQUIRES_MANUAL_REVIEW"
            )


def _cancel_trigger_ids(
    connection, credentials, snapshot, ids
):

    wanted = {int(value) for value in ids}

    before = _native_trigger_map(
        connection.http, credentials, snapshot
    )

    targeted = sorted(wanted & set(before))

    _assert_unlinked_triggers(before, targeted)

    reports = []

    for start in range(
        0, len(targeted), NATIVE_CANCEL_BATCH_SIZE
    ):

        batch = targeted[
            start:start + NATIVE_CANCEL_BATCH_SIZE
        ]

        receipt = connection.submit(
            _cancel_trigger_call(
                snapshot["market_id"], batch
            ),
            "TRIGGER.CANCEL",
        )

        reports.append({
            "targeted": len(batch),
            "state": receipt["state"],
            "tx_id": receipt.get("tx_id"),
        })

        if receipt["state"] in {"rejected", "unknown"}:
            break

    remaining = None

    for attempt in range(4):

        try:

            after = _native_trigger_map(
                connection.http,
                credentials,
                snapshot,
            )

            remaining = wanted & set(after)

            if not remaining:
                break

        except Exception:
            remaining = None

        if attempt < 3:
            time.sleep(0.25)

    return {
        "requested": len(wanted),
        "targeted": len(targeted),
        "confirmed_absent": (
            len(wanted - remaining)
            if remaining is not None else 0
        ),
        "remaining": (
            sorted(remaining)
            if remaining is not None else None
        ),
        "verified": remaining == set(),
        "batches": reports,
    }


def _handle_cancel_trigger_group(
    account, request, kind
):

    credentials = _require_credentials(account)

    operation = str(
        request.get("operation") or "cancel_order_group"
    )

    side = str(request.get("side") or "").lower()

    if side not in {"buy", "sell", "all"}:
        raise ValueError("BULLET_CANCEL_SIDE_REQUIRED")

    classification = (
        "take_profit"
        if kind.startswith("take_profit") or kind == "tp"
        else "stop_loss"
    )

    selected = request.get("order_ids")

    if selected is not None:

        if not isinstance(selected, (list, tuple)):
            raise ValueError("INVALID_BULLET_CANCEL_IDS")

        selected = {int(value) for value in selected}

    with requests.Session() as session:

        snapshot = _write_instrument(
            session, account, request
        )

        native = snapshot["symbol"]

        rows = _open_orders(
            session, credentials, native
        )

    ids = {
        int(row["orderId"])
        for row in rows
        if row.get("symbol") == native
        and row.get("isTrigger") is True
        and _order_classification(row) == classification
        and (
            side == "all"
            or _bullet_side(row.get("side")) == side
        )
        and (
            selected is None
            or int(row["orderId"]) in selected
        )
    }

    if ids:

        with _NativeTransport(
            credentials, "http"
        ) as connection:

            summary = _cancel_trigger_ids(
                connection,
                credentials,
                snapshot,
                ids,
            )

    else:

        summary = {
            "confirmed_absent": 0,
            "verified": True,
            "batches": [],
        }

    absent = summary["confirmed_absent"]
    verified = summary["verified"]

    result = CanonicalCancelGroupResult(
        symbol=native,
        side=side,
        targeted_order_count=len(ids),
        cancelled_order_count=absent,
        confirmed_absent_count=absent,
        remaining_target_count=len(ids) - absent,
        verified=verified,
        partial=bool(absent and not verified),
        status=(
            "success" if verified
            else "partial" if absent
            else "unknown"
        ),
        batch_count=len(summary["batches"]),
        batches=summary["batches"],
    )

    if verified:

        return make_success(
            operation, name, account,
            cancel_group=result,
        )

    return make_failure(
        operation, name, account,
        "BULLET_TRIGGER_CANCEL_INCOMPLETE",
        "Trigger cancellation was not fully verified.",
        cancel_group=result,
    )


def _handle_set_protection(account, request):

    credentials = _require_credentials(account)

    operation = request["operation"]
    position_side = _requested_position_side(request)

    closing_side = (
        "sell" if position_side == "long" else "buy"
    )

    kind = (
        "take_profit" if operation == "set_tp"
        else "stop_loss"
    )

    opposite = (
        "stop_loss" if kind == "take_profit"
        else "take_profit"
    )

    trigger = _positive_amount(request.get("price"))

    with requests.Session() as session:

        snapshot = _write_instrument(
            session, account, request
        )

        native = snapshot["symbol"]

        position = _find_position(
            _account_payload(session, credentials),
            native,
        )

        if position is None:
            raise ValueError("BULLET_POSITION_NOT_FOUND")

        size = _check_position_side(
            position, position_side
        )

        mark = _positive_amount(position["markPrice"])

        _validate_protection_direction(
            operation, position_side, trigger, mark
        )

        order_price = _protection_order_price(
            trigger,
            snapshot["price_increment"],
            closing_side,
        )

    new_id = None
    receipt = {}
    verified = False

    with _NativeTransport(
        credentials, "http"
    ) as connection:

        before = _native_trigger_map(
            connection.http, credentials, snapshot
        )

        before_orders = _open_orders(
            connection.http, credentials, native
        )

        protection = _position_protections(
            before_orders, native, closing_side
        )

        old_ids = {
            int(row["orderId"])
            for row in protection[kind]
        }

        opposite_ids = {
            int(row["orderId"])
            for row in protection[opposite]
        }

        # Do not cancel a linked OCO leg until
        # opposite-leg preservation is qualified.

        _assert_unlinked_triggers(before, old_ids)

        receipt = connection.submit(
            _position_tpsl_call(
                snapshot["market_id"],
                operation,
                trigger,
                order_price,
            ),
            "POSITION.TPSL",
        )

        if receipt["state"] != "rejected":

            for attempt in range(4):

                after = _native_trigger_map(
                    connection.http,
                    credentials,
                    snapshot,
                )

                rows = _open_orders(
                    connection.http,
                    credentials,
                    native,
                )

                candidates = []

                for row in _position_protections(
                    rows, native, closing_side
                )[kind]:

                    oid = int(row["orderId"])

                    if oid in before or oid not in after:
                        continue

                    native_row = after[oid]

                    if (
                        native_row.get("size") is None
                        and _amount(
                            native_row["triggerPrice"]
                        ) == trigger
                        and _amount(
                            native_row["orderPrice"]
                        ) == order_price
                        and _bullet_side(
                            native_row["side"]
                        ) == closing_side
                    ):

                        candidates.append(oid)

                if len(candidates) == 1:

                    new_id = candidates[0]
                    break

                if attempt < 3:
                    time.sleep(0.25)

        # Verify replacement before cancelling
        # any existing same-kind protection.

        if new_id is not None:

            removed = True

            if old_ids:

                cancelled = _cancel_trigger_ids(
                    connection,
                    credentials,
                    snapshot,
                    old_ids,
                )

                removed = cancelled["verified"]

            final = _native_trigger_map(
                connection.http,
                credentials,
                snapshot,
            )

            verified = (
                removed
                and new_id in final
                and opposite_ids.issubset(final)
                and not old_ids.intersection(final)
            )

    result = CanonicalPositionActionResult(
        operation=operation,
        symbol=native,
        verified=verified,
        price=_amount_text(trigger),
        status=(
            "success" if verified
            else "partial" if new_id is not None
            else "unknown"
        ),
        exchange_order_id=new_id,
        current_side=position_side,
        current_size=_amount_text(size),
    )

    data = {
        "tx_id": receipt.get("tx_id"),
        "trigger_price": _amount_text(trigger),
        "ioc_limit_price": _amount_text(order_price),
        "coverage": "full_position",
    }

    if verified:

        return make_success(
            operation, name, account,
            position_action=result,
            data=data,
        )

    return make_failure(
        operation, name, account,
        "BULLET_PROTECTION_NOT_FULLY_CONFIRMED",
        "Review current TP/SL orders before retrying.",
        position_action=result,
        data=data,
    )
