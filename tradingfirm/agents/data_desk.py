from __future__ import annotations

from collections import deque

from ..bus import MessageBus
from ..config import StrategyConfig
from ..indicators import ATR
from ..models import Bar, Snapshot
from .base import Agent


class DailyHistory:
    """One symbol's completed sessions. Today only joins the history when the next
    session starts, so nothing here can leak the future into a decision."""

    def __init__(self, lookback: int, trend_days: int):
        self.trend_days = trend_days
        self.ranges: deque[float] = deque(maxlen=lookback)
        self.moves: deque[dict[int, float]] = deque(maxlen=lookback)
        self.closes: deque[float] = deque(maxlen=trend_days)
        self.day_atr = self.trend_mean = None
        self._today: dict | None = None

    def roll(self) -> None:
        t, self._today = self._today, None
        if t is None:
            return
        prev = self.closes[-1] if self.closes else None
        hi, lo = (t["hi"], t["lo"]) if prev is None else (max(t["hi"], prev), min(t["lo"], prev))
        self.ranges.append(hi - lo)
        self.moves.append(t["moves"])
        self.closes.append(t["close"])
        full = len(self.ranges) == self.ranges.maxlen
        self.day_atr = sum(self.ranges) / len(self.ranges) if full else None
        self.trend_mean = (sum(self.closes) / len(self.closes)
                           if len(self.closes) == self.trend_days else None)

    def update(self, bar: Bar, minute: int) -> dict:
        t = self._today
        if t is None:
            t = self._today = {"open": bar.open, "hi": bar.high, "lo": bar.low, "moves": {}}
        t["hi"], t["lo"], t["close"] = max(t["hi"], bar.high), min(t["lo"], bar.low), bar.close
        t["moves"][minute] = abs(bar.close / t["open"] - 1)
        return t

    def typical_move(self, minute: int) -> float | None:
        if len(self.moves) < self.moves.maxlen:
            return None
        seen = [m[minute] for m in self.moves if minute in m]
        return sum(seen) / len(seen) if len(seen) * 2 >= len(self.moves) else None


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
        self._daily: dict[str, DailyHistory] = {}
        self.session_len = 0

    def start_session(self, session_len: int) -> None:
        self.session_len = session_len
        self._day.clear()
        for history in self._daily.values():
            history.roll()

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

        # Decision points follow the clock, so a missing bar cannot shift them.
        minute = (bar.ts.hour - 9) * 60 + bar.ts.minute - 30
        every = self.cfg.decision_every_bars
        decide = every <= 1 or (minute + 1) % every == 0
        daily = self._daily.setdefault(s, DailyHistory(self.cfg.daily_lookback, self.cfg.trend_days))
        today = daily.update(bar, minute)

        snap = Snapshot(
            symbol=s, ts=bar.ts, bar=bar, closes=tuple(closes),
            day_bars=day["n"], session_len=self.session_len,
            vwap=day["pv"] / day["v"] if day["v"] else bar.close,
            atr=atr,
            opening_high=day["hi"] if range_done else None,
            opening_low=day["lo"] if range_done else None,
            decision_point=decide,
            day_open=today["open"],
            prev_close=daily.closes[-1] if daily.closes else None,
            day_atr=daily.day_atr,
            typical_move=daily.typical_move(minute) if decide and every > 1 else None,
            trend_mean=daily.trend_mean,
        )
        self.publish("snapshot", snap)
        return snap
