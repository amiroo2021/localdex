"""Shared instrument leverage validation.

No exchange-specific transport or signing.
"""

from dataclasses import dataclass
from typing import Optional


def positive_integer(value):
    if isinstance(value, bool):
        raise ValueError("Invalid leverage")
    text = str(value).strip()
    if not text.isascii() or not text.isdigit():
        raise ValueError("Leverage must be a positive integer")
    result = int(text)
    if result < 1:
        raise ValueError("Leverage must be positive")
    return result


@dataclass(frozen=True)
class LeverageInfo:
    symbol: str
    current: int
    maximum: int
    margin_mode: str

    def __post_init__(self):
        if not self.symbol:
            raise ValueError("Missing instrument")
        if positive_integer(self.current) != self.current:
            raise ValueError("Invalid current leverage")
        if positive_integer(self.maximum) != self.maximum:
            raise ValueError("Invalid maximum leverage")
        if self.margin_mode not in {"cross", "isolated", "unspecified"}:
            raise ValueError("Unknown margin mode")

    def to_dict(self):
        return {
            "symbol": self.symbol,
            "current": self.current,
            "maximum": self.maximum,
            "margin_mode": self.margin_mode,
        }

    def validate_target(self, value):
        target = positive_integer(value)
        if target > self.maximum:
            raise ValueError(
                f"Leverage must be between 1x and {self.maximum}x"
            )
        return target


def read_leverage(
    desk, exchange, account, symbol, chain=""
) -> Optional[LeverageInfo]:
    """Optional read capability; unsupported venues remain unchanged."""
    try:
        if "get_leverage" not in desk.capabilities(exchange):
            return None

        request = {
            "operation": "get_leverage",
            "exchange": exchange,
            "account": account,
            "symbol": symbol,
        }
        if chain:
            request["chain"] = chain

        response = desk.execute(request)

        if (
            not response.success
            or response.operation != "get_leverage"
            or response.exchange != exchange
            or response.account != account
        ):
            return None

        data = response.data["leverage"]

        if data["symbol"] != symbol:
            return None

        return LeverageInfo(
            symbol=symbol,
            current=positive_integer(data["current"]),
            maximum=positive_integer(data["maximum"]),
            margin_mode=data["margin_mode"],
        )
    except Exception:
        return None


def change_leverage(
    desk, exchange, account, info, target, chain=""
):
    """Submit an explicitly confirmed leverage change.

    Caller must obtain confirmation before invoking this function.
    """
    target = info.validate_target(target)

    if "set_leverage" not in desk.capabilities(exchange):
        raise ValueError("Leverage changes are unavailable")

    request = {
        "operation": "set_leverage",
        "exchange": exchange,
        "account": account,
        "symbol": info.symbol,
        "leverage": target,
        "expected_current": info.current,
        "expected_margin_mode": info.margin_mode,
        "confirmed": True,
        "dry_run": False,
    }

    if chain:
        request["chain"] = chain

    response = desk.execute(request)

    if (
        response.operation != "set_leverage"
        or response.exchange != exchange
        or response.account != account
    ):
        raise ValueError("Unexpected leverage response")

    return response
