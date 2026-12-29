"""Slow-strategy analysts. They vote only at decision points (every 30 minutes by
default) and judge a move against the stock's normal DAILY behaviour, not the last
few minutes. Votes are all-or-nothing: confidence is always 1."""
from __future__ import annotations

from .analysts import Analyst


class SlowAnalyst(Analyst):
    def _on_snapshot(self, snap):
        if snap.decision_point and snap.day_atr:      # day_atr is None during warm-up
            super()._on_snapshot(snap)


class NoiseBreakoutAnalyst(SlowAnalyst):
    """Follows moves bigger than the stock usually makes by this time of day."""
    name = "noise_breakout"
    role = "Unusually large intraday move research"

    def analyze(self, snap):
        if snap.typical_move is None:
            return None
        upper = max(snap.day_open, snap.prev_close) * (1 + snap.typical_move)
        lower = min(snap.day_open, snap.prev_close) * (1 - snap.typical_move)
        price = snap.bar.close
        direction = 1 if price > upper else -1 if price < lower else 0
        return self._signal(snap, direction, 1.0, f"noise band {lower:.2f}-{upper:.2f}")


class NoiseAreaAnalyst(SlowAnalyst):
    """The published intraday momentum rule for SPY (Zarattini, Aziz & Barbon, "Beat the Market",
    2024): outside the band of usual moves AND on the right side of the day's average price."""
    name = "noise_area"
    role = "Index momentum: unusually large moves of the whole market"

    def analyze(self, snap):
        if snap.typical_move is None or snap.prev_close is None:
            return None
        upper = max(max(snap.day_open, snap.prev_close) * (1 + snap.typical_move), snap.vwap)
        lower = min(min(snap.day_open, snap.prev_close) * (1 - snap.typical_move), snap.vwap)
        price = snap.bar.close
        direction = 1 if price > upper else -1 if price < lower else 0
        return self._signal(snap, direction, 1.0, f"outside {lower:.2f}-{upper:.2f}")


class WideRangeAnalyst(SlowAnalyst):
    """Opening-range breakout, confirmed by VWAP."""
    name = "wide_range"
    role = "Slow opening-range research"

    def analyze(self, snap):
        if snap.opening_high is None:
            return None
        price = snap.bar.close
        direction = (1 if price > snap.opening_high and price > snap.vwap else
                     -1 if price < snap.opening_low and price < snap.vwap else 0)
        return self._signal(snap, direction, 1.0, "outside opening range")


class DailyTrendAnalyst(SlowAnalyst):
    """Trades with the multi-week trend: yesterday's close vs its daily average."""
    name = "daily_trend"
    role = "Multi-week trend research"

    def analyze(self, snap):
        if snap.trend_mean is None:
            return None
        diff = snap.prev_close - snap.trend_mean
        return self._signal(snap, (diff > 0) - (diff < 0), 1.0, f"{diff:+.2f} vs daily average")


class GapFadeAnalyst(SlowAnalyst):
    """Bets that a large overnight gap that is still open will partly close."""
    name = "gap_fade"
    role = "Overnight-gap research"

    def analyze(self, snap):
        gap = snap.day_open - snap.prev_close
        if abs(gap) < self.cfg.gap_min_atr * snap.day_atr:
            return None
        still_open = (snap.bar.close - snap.prev_close) * gap > 0
        return self._signal(snap, (-1 if gap > 0 else 1) if still_open else 0, 1.0,
                            f"gap {gap / snap.day_atr:+.2f} daily ATR")


SLOW_ANALYSTS = (NoiseBreakoutAnalyst, NoiseAreaAnalyst, WideRangeAnalyst, DailyTrendAnalyst, GapFadeAnalyst)
