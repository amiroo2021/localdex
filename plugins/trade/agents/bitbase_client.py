"""Bitbase v2 futures REST transport."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time

from urllib.parse import urlencode, quote

import requests
from requests.adapters import HTTPAdapter
from dotenv import dotenv_values
from paths import env_file


BASE = "https://www.bitbase.com"
PREFIX = "/openapi/fapi/trade/v2"
MAX_BATCH = 100
TIMEOUT = 15

CREDENTIAL_PATTERN = re.compile(
    r"^BITBASE_([A-Z][A-Z0-9_]*)_(ACCESSKEY|PRIVATEKEY)$"
)

GET_ENDPOINTS = {
    "/public/symbol/detail",
    "/public/q/agg-ticker",
    "/public/q/depth",
    "/public/leverage-bracket/detail",
    "/balance/list",
    "/position/list",
    "/position/risk",
    "/order/list",
    "/order/detail",
    "/order/list-history",
    "/entrust/plan-list",
    "/entrust/track-list",
    "/entrust/profit-list",
}

POST_ENDPOINTS = {
    "/order/create",
    "/order/create-batch",
    "/order/cancel",
    "/entrust/cancel-plan",
    "/entrust/cancel-track",
    "/entrust/cancel-profit-stop",
    "/entrust/create-profit",
    "/entrust/update-profit-stop",
}


class BitbaseAPIError(RuntimeError):
    def __init__(self, code, status=None):
        value = str(code)

        self.code = (
            value if re.fullmatch(
                r"[A-Za-z0-9_.-]{1,80}", value
            ) else "unknown_error"
        )

        self.status = status

        super().__init__(
            f"BITBASE_API_ERROR: {self.code}; HTTP={status}"
        )


class IPv4Adapter(HTTPAdapter):
    """Use a local IPv4 bind without global socket changes."""

    def init_poolmanager(
        self, connections, maxsize, block=False, **kwargs
    ):
        kwargs["source_address"] = ("0.0.0.0", 0)

        return super().init_poolmanager(
            connections, maxsize, block=block, **kwargs
        )


def credential_map():
    found = {}

    for key, value in dotenv_values(
        env_file(), interpolate=False
    ).items():

        match = CREDENTIAL_PATTERN.fullmatch(
            str(key).upper()
        )

        if match:
            alias, field = match.groups()
            found.setdefault(alias.lower(), {})[
                field.lower()
            ] = str(value or "").strip()

    return {
        alias: row
        for alias, row in found.items()
        if row.get("accesskey") and row.get("privatekey")
    }


def list_accounts():
    return sorted(credential_map())


def signed_headers(
    access, secret, method, path,
    query="", body="", timestamp=None
):
    timestamp = str(
        timestamp if timestamp is not None
        else int(time.time() * 1000)
    )

    headers = {
        "validate-algorithms": "HmacSHA256",
        "validate-appkey": access,
        "validate-recvwindow": "5000",
        "validate-timestamp": timestamp,
    }

    auth = "&".join(
        f"{k}={v}" for k, v in sorted(headers.items())
    )

    parts = [auth, method.upper(), path]

    if query:
        parts.append(query)

    if body:
        parts.append(body)

    headers["validate-signature"] = hmac.new(
        secret.encode("utf-8"),
        "#".join(parts).encode("utf-8"),
        hashlib.sha256
    ).hexdigest()

    return headers


class BitbaseClient:

    def __init__(self, account):
        self.account = str(account).strip().lower()
        self.credentials = credential_map().get(self.account)

        if not self.credentials:
            raise ValueError("MISSING_BITBASE_CREDENTIALS")

        self.session = requests.Session()
        self.session.trust_env = False

        self.session.mount(
            BASE + "/",
            IPv4Adapter(max_retries=0)
        )

        self.last_request = 0.0

    def close(self):
        self.session.close()

    def request(
        self, method, endpoint,
        params=None, body="", content_type=None
    ):
        method = method.upper()

        allowed = (
            GET_ENDPOINTS if method == "GET"
            else POST_ENDPOINTS if method == "POST"
            else set()
        )

        if endpoint not in allowed:
            raise ValueError("BITBASE_ENDPOINT_NOT_ALLOWED")

        path = PREFIX + endpoint

        pairs = sorted(
            (str(k), str(v))
            for k, v in (params or {}).items()
            if v is not None and v != ""
        )

        signing_query = "&".join(
            f"{k}={v}" for k, v in pairs
        )

        url_query = urlencode(pairs, quote_via=quote)

        url = BASE + path

        if url_query:
            url += "?" + url_query

        # Conservative per-client rate control.
        delay = 0.25 - (
            time.monotonic() - self.last_request
        )

        if delay > 0:
            time.sleep(delay)

        headers = {"Accept": "application/json"}

        if not endpoint.startswith("/public/"):
            headers.update(signed_headers(
                self.credentials["accesskey"],
                self.credentials["privatekey"],
                method, path, signing_query, body
            ))

        if content_type:
            headers["Content-Type"] = content_type

        self.last_request = time.monotonic()

        try:
            response = self.session.request(
                method,
                url,
                headers=headers,
                data=body.encode("utf-8") if body else None,
                timeout=TIMEOUT,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise BitbaseAPIError(
                type(exc).__name__
            ) from None

        try:
            data = response.json()
        except ValueError:
            raise BitbaseAPIError(
                "invalid_json", response.status_code
            ) from None

        if not isinstance(data, dict):
            raise BitbaseAPIError(
                "invalid_response", response.status_code
            )

        if (
            response.status_code != 200
            or data.get("returnCode") != 0
        ):
            error = data.get("error")

            error = (
                error if isinstance(error, dict) else {}
            )

            raise BitbaseAPIError(
                data.get("mc")
                or error.get("code")
                or "request_failed",
                response.status_code
            )

        return data.get("result")

    def get(self, endpoint, params=None):
        return self.request("GET", endpoint, params=params)

    def post_json(self, endpoint, payload):
        body = json.dumps(
            payload,
            separators=(",", ":"),
            ensure_ascii=False
        )

        return self.request(
            "POST",
            endpoint,
            body=body,
            content_type="application/json"
        )

    def create_batch(self, orders):

        if not 1 <= len(orders) <= MAX_BATCH:
            raise ValueError("BITBASE_INVALID_BATCH_SIZE")

        body = urlencode({
            "list": json.dumps(
                orders,
                separators=(",", ":"),
                ensure_ascii=False
            )
        }, quote_via=quote)

        return self.request(
            "POST",
            "/order/create-batch",
            body=body,
            content_type=(
                "application/x-www-form-urlencoded"
            )
        )

    def order_detail(self, client_id):
        return self.get(
            "/order/detail",
            {"clientOrderId": client_id}
        )

    def cancel_client_order(self, client_id):
        return self.post_json(
            "/order/cancel",
            {"clientOrderId": client_id}
        )
