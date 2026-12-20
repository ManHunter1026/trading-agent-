from __future__ import annotations

from collections import deque

from ..bus import MessageBus
from ..config import StrategyConfig
from ..indicators import ATR
from ..models import Bar, Snapshot
from .base import Agent


class DataDesk(Agent):
    """Market data team: ingests raw bars, maintains per-symbol state
    (history, VWAP, ATR, opening range) and publishes a `snapshot` per bar."""
    name = "data_desk"
    role = "Market data & features"

    HISTORY = 100

    def __init__(self, bus: MessageBus, cfg: StrategyConfig):
        super().__init__(bus)
        self.cfg = cfg
        self._closes: dict[str, deque[float]] = {}
        self._atr: dict[str, ATR] = {}
        self._day: dict[str, dict] = {}
        self.session_len = 0

    def start_session(self, session_len: int) -> None:
        self.session_len = session_len
        self._day.clear()

    def on_bar(self, bar: Bar) -> Snapshot:
        s = bar.symbol
        closes = self._closes.setdefault(s, deque(maxlen=self.HISTORY))
        closes.append(bar.close)
        atr = self._atr.setdefault(s, ATR(self.cfg.atr_period)).update(bar.high, bar.low, bar.close)

        day = self._day.setdefault(s, {"n": 0, "pv": 0.0, "v": 0.0, "hi": bar.high, "lo": bar.low})
        day["n"] += 1
        typical = (bar.high + bar.low + bar.close) / 3
        day["pv"] += typical * bar.volume
        day["v"] += bar.volume
        orb = self.cfg.opening_range_bars
        if day["n"] <= orb:
            day["hi"] = max(day["hi"], bar.high)
            day["lo"] = min(day["lo"], bar.low)
        range_done = day["n"] > orb

        snap = Snapshot(
            symbol=s, ts=bar.ts, bar=bar, closes=tuple(closes),
            day_bars=day["n"], session_len=self.session_len,
            vwap=day["pv"] / day["v"] if day["v"] else bar.close,
            atr=atr,
            opening_high=day["hi"] if range_done else None,
            opening_low=day["lo"] if range_done else None,
        )
        self.publish("snapshot", snap)
        return snap
