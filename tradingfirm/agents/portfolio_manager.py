from __future__ import annotations

from collections import defaultdict

from ..bus import MessageBus
from ..config import StrategyConfig
from ..models import Position, Proposal, Signal, Snapshot
from .base import Agent


class PortfolioManager(Agent):
    """Weighs the analysts' signals into a consensus score per symbol and turns
    strong consensus into trade proposals (with ATR-based stop and target).
    Proposals go to the risk manager; the PM cannot place orders itself."""
    name = "portfolio_manager"
    role = "Signal aggregation & trade ideas"

    def __init__(self, bus: MessageBus, cfg: StrategyConfig):
        super().__init__(bus)
        self.cfg = cfg
        self._signals: dict[str, list[Signal]] = defaultdict(list)
        self._snaps: dict[str, Snapshot] = {}
        bus.subscribe("signal", lambda s: self._signals[s.symbol].append(s))
        bus.subscribe("snapshot", lambda s: self._snaps.__setitem__(s.symbol, s))

    def score(self, signals: list[Signal]) -> float:
        """Weighted vote in [-1, 1]. Divides by the weight of ALL analysts, so a
        silent analyst counts as a vote of zero - agreement is required."""
        weights = self.cfg.analyst_weights
        total = sum(weights.values()) or 1.0
        return sum(weights.get(s.source, 0.0) * s.direction * s.confidence for s in signals) / total

    def decide(self, positions: dict[str, Position], pending: set[str]) -> list[Proposal]:
        proposals = []
        for sym, snap in self._snaps.items():
            if not snap.decision_point:
                continue
            unit = snap.day_atr if self.cfg.stop_on_daily_atr else snap.atr
            sigs = self._signals.get(sym, [])
            score = self.score(sigs)
            why = "; ".join(f"{s.source}:{s.direction:+d}({s.reason})" for s in sigs)
            pos = positions.get(sym)
            if pos is not None:
                support = score * pos.direction
                flipped = support <= -self.cfg.exit_threshold
                if flipped or (self.cfg.exit_when_signal_ends and support < self.cfg.entry_threshold):
                    proposals.append(Proposal(sym, snap.ts, "exit", -pos.direction, score, snap.bar.close,
                                              reason=f"{'consensus flipped' if flipped else 'signal ended'}: {why}"))
            elif sym not in pending and abs(score) >= self.cfg.entry_threshold and unit:
                d = 1 if score > 0 else -1
                price = snap.bar.close
                proposals.append(Proposal(
                    sym, snap.ts, "enter", d, score, price,
                    stop=price - d * self.cfg.stop_atr * unit,
                    target=price + d * self.cfg.target_atr * unit if self.cfg.target_atr else None,
                    reason=why))
        self.forget()
        for p in proposals:
            self.publish("proposal", p)
        return proposals

    def forget(self) -> None:
        self._signals.clear()
        self._snaps.clear()
