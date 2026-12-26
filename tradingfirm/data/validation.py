"""Data-quality guardrails. Bad prices are the fastest way to make a trading bot
do something stupid, so every bar from outside is checked before agents see it."""
from __future__ import annotations

import math
import re

from ..models import Bar

SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
MAX_PRICE = 1_000_000.0


class DataQualityError(ValueError):
    pass


def valid_symbol(symbol: str) -> bool:
    return bool(SYMBOL_RE.match(symbol))


def bar_problem(bar: Bar) -> str | None:
    """Why this bar can't be trusted, or None if it looks sane."""
    if not valid_symbol(bar.symbol):
        return "bad symbol"
    prices = (bar.open, bar.high, bar.low, bar.close)
    if not all(math.isfinite(x) for x in (*prices, bar.volume)):
        return "non-finite value"
    if any(x <= 0 or x > MAX_PRICE for x in prices):
        return "price out of range"
    if bar.volume < 0:
        return "negative volume"
    tol = 1e-6 * bar.high
    if bar.low > bar.high + tol:
        return "low above high"
    if max(bar.open, bar.close) > bar.high + tol or min(bar.open, bar.close) < bar.low - tol:
        return "open/close outside high-low range"
    return None
