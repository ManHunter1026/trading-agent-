"""Research analysts. Each watches snapshots and publishes its own opinion as a
Signal. They are deliberately simple and independent - the portfolio manager
decides how much to trust each one. Add a new strategy by subclassing Analyst."""
from __future__ import annotations

from ..bus import MessageBus
from ..config import StrategyConfig
from ..indicators import EMA, mean_std
from ..models import Signal, Snapshot
from .base import Agent


class Analyst(Agent):
    def __init__(self, bus: MessageBus, cfg: StrategyConfig):
        super().__init__(bus)
        self.cfg = cfg
        bus.subscribe("snapshot", self._on_snapshot)

    def _on_snapshot(self, snap: Snapshot) -> None:
        sig = self.analyze(snap)
        if sig is not None and sig.direction != 0:
            self.publish("signal", sig)

    def analyze(self, snap: Snapshot) -> Signal | None:
        raise NotImplementedError

    def _signal(self, snap: Snapshot, direction: int, confidence: float, reason: str) -> Signal:
        return Signal(snap.symbol, snap.ts, direction, max(0.0, min(1.0, confidence)),
                      self.name, reason)


class MomentumAnalyst(Analyst):
    """Trend follower: fast EMA vs slow EMA, confirmed by price vs VWAP."""
    name = "momentum"
    role = "Trend / momentum research"

    def __init__(self, bus, cfg):
        super().__init__(bus, cfg)
        self._fast: dict[str, EMA] = {}
        self._slow: dict[str, EMA] = {}

    def analyze(self, snap):
        price = snap.bar.close
        fast = self._fast.setdefault(snap.symbol, EMA(self.cfg.ema_fast)).update(price)
        slow = self._slow.setdefault(snap.symbol, EMA(self.cfg.ema_slow)).update(price)
        if snap.day_bars < self.cfg.ema_slow or not snap.atr:
            return None
        spread = (fast - slow) / snap.atr
        direction = 1 if spread > 0 and price > snap.vwap else -1 if spread < 0 and price < snap.vwap else 0
        return self._signal(snap, direction, abs(spread) / 2, f"ema spread {spread:+.2f} ATR")


class MeanReversionAnalyst(Analyst):
    """Fades stretched moves: z-score of price vs its rolling mean."""
    name = "mean_reversion"
    role = "Mean-reversion research"

    def analyze(self, snap):
        w = self.cfg.mr_window
        if len(snap.closes) < w or snap.day_bars < w:
            return None
        mean, std = mean_std(snap.closes[-w:])
        if std == 0:
            return None
        z = (snap.bar.close - mean) / std
        if abs(z) < self.cfg.mr_z_entry:
            return None
        return self._signal(snap, -1 if z > 0 else 1, (abs(z) - self.cfg.mr_z_entry + 1) / 2,
                            f"z-score {z:+.2f}")


class OpeningRangeAnalyst(Analyst):
    """Opening-range breakout: trades the break of the first N minutes' range."""
    name = "opening_range"
    role = "Opening-range breakout research"

    def analyze(self, snap):
        if snap.opening_high is None or not snap.atr:
            return None
        price = snap.bar.close
        if price > snap.opening_high:
            return self._signal(snap, 1, 0.5 + (price - snap.opening_high) / snap.atr / 4,
                                "above opening range")
        if price < snap.opening_low:
            return self._signal(snap, -1, 0.5 + (snap.opening_low - price) / snap.atr / 4,
                                "below opening range")
        return None


ALL_ANALYSTS = (MomentumAnalyst, MeanReversionAnalyst, OpeningRangeAnalyst)
