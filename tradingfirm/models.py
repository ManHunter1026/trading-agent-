"""Core data types passed between the firm's agents."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"


@dataclass(frozen=True)
class Bar:
    symbol: str
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class Snapshot:
    """What the data desk hands to analysts after each bar."""
    symbol: str
    ts: datetime
    bar: Bar
    closes: tuple[float, ...]      # recent closes, oldest first (includes this bar)
    day_bars: int                  # bars seen so far this session (1-based)
    session_len: int               # bars in the full session
    vwap: float
    atr: float | None
    opening_high: float | None     # opening-range high once the range is complete
    opening_low: float | None
    # Daily context, from completed sessions only (None until there is enough history)
    decision_point: bool = True    # may the PM act on this bar?
    day_open: float = 0.0
    prev_close: float | None = None
    day_atr: float | None = None   # average daily true range
    typical_move: float | None = None   # average |move from the open| by this minute
    trend_mean: float | None = None     # average of recent daily closes


@dataclass(frozen=True)
class Signal:
    symbol: str
    ts: datetime
    direction: int                 # +1 long, -1 short, 0 neutral
    confidence: float              # 0..1
    source: str
    reason: str = ""


@dataclass(frozen=True)
class Proposal:
    """Portfolio manager's trade idea, before risk review."""
    symbol: str
    ts: datetime
    action: str                    # "enter" | "exit"
    direction: int
    score: float
    ref_price: float
    stop: float | None = None
    target: float | None = None
    reason: str = ""


@dataclass
class Order:
    symbol: str
    side: Side
    qty: int
    ts: datetime
    reason: str = ""
    stop: float | None = None
    target: float | None = None
    id: int = 0
    trigger: float | None = None   # wait until the price breaks this level (a "stop entry")
    stop_distance: float | None = None   # with a trigger: set the stop this far from the real fill
    limit: float | None = None     # an auction order: take the auction's price only if it is this good


@dataclass(frozen=True)
class Fill:
    order_id: int
    symbol: str
    side: Side
    qty: int
    price: float
    ts: datetime
    fee: float
    reason: str


@dataclass
class Position:
    symbol: str
    qty: int                       # signed: >0 long, <0 short
    avg_price: float
    entry_ts: datetime
    stop: float | None = None
    target: float | None = None
    entry_fees: float = 0.0

    @property
    def direction(self) -> int:
        return 1 if self.qty > 0 else -1


@dataclass(frozen=True)
class Trade:
    """A closed round trip. `pnl` is net of all fees."""
    symbol: str
    direction: int
    qty: int
    entry_price: float
    exit_price: float
    entry_ts: datetime
    exit_ts: datetime
    pnl: float
    exit_reason: str

    @property
    def won(self) -> bool:
        return self.pnl > 0


@dataclass(frozen=True)
class RiskDecision:
    proposal: Proposal
    approved: bool
    qty: int = 0
    reason: str = ""


@dataclass(frozen=True)
class GateCheck:
    name: str
    value: float
    threshold: float
    passed: bool
    comparison: str = ">="


@dataclass(frozen=True)
class GateResult:
    passed: bool
    checks: tuple[GateCheck, ...] = field(default_factory=tuple)

    def failures(self) -> list[GateCheck]:
        return [c for c in self.checks if not c.passed]
