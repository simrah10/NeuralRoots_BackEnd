"""Formatting helpers for Indian Rupee currency, quantities, and API responses."""

import math
from typing import Any, Optional


def js_round(value: float) -> int:
    """Match JavaScript Math.round() behavior (half towards +infinity)."""
    return int(math.floor(float(value) + 0.5))


def js_to_fixed(value: float, digits: int = 1) -> float:
    """Match JavaScript Number(value.toFixed(digits)) rounding."""
    factor = 10**digits
    return js_round(float(value) * factor) / factor


def format_indian_number(value: float) -> str:
    """Format an integer using Indian numbering system (e.g., 1,23,456)."""
    n = abs(js_round(value))
    s = str(n)
    if len(s) <= 3:
        formatted = s
    else:
        last_three = s[-3:]
        rest = s[:-3]
        groups = []
        while len(rest) > 2:
            groups.append(rest[-2:])
            rest = rest[:-2]
        if rest:
            groups.append(rest)
        formatted = ",".join(reversed(groups)) + "," + last_three
    return f"-{formatted}" if value < 0 else formatted


def format_currency(value: float) -> str:
    """Format value as INR currency string (e.g. ₹1,23,456)."""
    if value < 0:
        return f"-₹{format_indian_number(abs(value))}"
    return f"₹{format_indian_number(value)}"


def api_success(data: Any = None, message: Optional[str] = None, status: int = 200):
    """Build consistent JSON success response tuple."""
    payload: dict[str, Any] = {"success": True}
    if message is not None:
        payload["message"] = message
    if data is not None:
        payload["data"] = data
    return payload, status


def api_error(message: str, status: int = 400, details: Any = None):
    """Build consistent JSON error response tuple."""
    payload: dict[str, Any] = {"success": False, "error": message}
    if details is not None:
        payload["details"] = details
    return payload, status
