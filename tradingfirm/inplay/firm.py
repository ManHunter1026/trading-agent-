"""The stocks-in-play firm: one trading day, desk by desk.

  09:30-09:35  watch only. The Scout ranks every liquid stock by how unusual its opening
               volume is; the desks review the top of the list (see desks.py).
  09:35        Risk sizes the approved trades. Execution places orders that only fill if the
               price breaks out of its opening range.
  until close  Execution manages stops. Risk sends everyone home if the day goes badly.
  close        Everything is sold. Nothing is ever held overnight.
"""
from __future__ import annotations

import math
import os
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from pathlib import Path

from ..agents.base import Agent
from ..agents.compliance import ComplianceOfficer
from ..agents.execution import ExecutionTrader
from ..brokers import PaperBroker
from ..bus import MessageBus
from ..config import FirmConfig
from ..data.alpaca import NY, REGULAR_OPEN, session_close
from ..data.validation import DataQualityError
from ..models import Bar, Order, Side
from .desks import Morning, meeting
from .forecast import ForecastDesk, Model
from .market_data import Store
from .outside_data import OutsideFacts
from .scout import Candidate, Scout, open_scout

# Bid/ask gaps narrow through the day. Measured on stocks in play, 2021-2023: at 10:30 the gap is
# 43% of the 9:35 gap, at 15:59 it is 22%.
GAP_DECAY = -0.34


def gap_at(gap: float, minute: int, start: int) -> float:
    """The bid/ask gap at some minute of the day, given the gap at minute `start`."""
    return gap * (max(minute, start) / start) ** GAP_DECAY


def session_minutes(day: date) -> int:
    close = session_close(day)
    return (close.hour - REGULAR_OPEN.hour) * 60 + close.minute - REGULAR_OPEN.minute


class RiskDesk(Agent):
    """Equal slots, a fixed worst-case loss per trade, and a daily loss limit."""
    name, role = "risk", "Position sizes, exposure and the daily loss limit"

    def __init__(self, bus: MessageBus, cfg: FirmConfig, broker: PaperBroker):
        super().__init__(bus)
        self.cfg, self.broker = cfg, broker
        self.day_start, self.halted = broker.equity(), False

    def start_day(self) -> None:
        self.day_start, self.halted = self.broker.equity(), False

    def size(self, c: Candidate) -> int:
        risk, play, equity = self.cfg.risk, self.cfg.inplay, self.broker.equity()
        slot = equity * min(risk.max_gross_exposure_pct / play.picks, risk.max_position_pct) / 100
        dollars = slot * (1 - play.cash_buffer_pct / 100)
        if play.stop_atr:
            allowed_loss = equity * risk.risk_per_trade_pct / 100
            dollars = min(dollars, allowed_loss / (play.stop_atr * c.atr) * c.trigger)
        # Never more than a sliver of what actually trades, so our order does not move the price
        shares = min(dollars / c.trigger, c.opening[4] * play.max_volume_share_pct / 100)
        return math.floor(shares)

    def day_is_lost(self) -> bool:
        limit = self.day_start * self.cfg.risk.daily_loss_limit_pct / 100
        if not self.halted and self.broker.equity() <= self.day_start - limit:
            self.halted = True
            self.publish("risk_alert", {"event": "daily_loss_limit",
                                        "equity": round(self.broker.equity(), 2)})
            return True
        return False


class InPlayFirm:
    """Same surface as TradingFirm (desks, bus, broker, compliance)."""

    def __init__(self, cfg: FirmConfig, journal_path: str | Path | None = None, broker=None):
        self.cfg = cfg
        self.scout: Scout | None = None
        self.data_fingerprint: str | None = None
        self.bus = MessageBus(journal_path)
        self.broker = broker or PaperBroker(cfg.broker)
        self.analysts = meeting(cfg.inplay, cfg.risk.allow_short)
        if cfg.inplay.forecast:
            self.analysts.append(ForecastDesk(cfg.inplay, Model.load(cfg.inplay.forecast)))
        self.risk = RiskDesk(self.bus, cfg, self.broker)
        self.execution = ExecutionTrader(self.bus, self.broker, cfg.guard)
        self.compliance = ComplianceOfficer(self.bus, cfg.gate, self.broker.equity())

    @property
    def desks(self):
        scout = [self.scout] if self.scout else []
        return [*scout, *self.analysts, self.risk, self.execution, self.compliance]

    def decide(self, ranked: list[Candidate], morning: Morning) -> list[Candidate]:
        """The morning meeting: the best stocks nobody objects to. "Best" means the highest
        forecast if the team has a Forecast desk, else the most unusual opening volume."""
        learned = bool(self.cfg.inplay.forecast)
        chosen = []
        for c in ranked:
            for desk in self.analysts:
                desk.review(c, morning)
                if c.objections:
                    break
            if not c.objections:
                chosen.append(c)
            if not learned and len(chosen) == self.cfg.inplay.picks:
                break
        if learned:
            chosen.sort(key=lambda c: -c.facts["forecast"])
        return chosen[:self.cfg.inplay.picks]

    def order_for(self, c: Candidate, ts: datetime) -> Order | None:
        qty = self.risk.size(c)
        if qty < 1:
            return None
        play = self.cfg.inplay
        return Order(c.symbol, Side.BUY if c.direction > 0 else Side.SELL, qty, ts,
                     f"in play: rank {c.rank}, {c.relative_volume:.1f}x volume",
                     trigger=c.trigger,
                     stop_distance=play.stop_atr * c.atr if play.stop_atr else None)

    @staticmethod
    def _gaps(chosen: list[Candidate], morning: Morning) -> dict[str, float]:
        """Bid/ask gap per stock at 9:35. An unknown one is assumed to be as wide as the widest known."""
        known = {c.symbol: morning.spreads[c.symbol] / c.trigger for c in chosen if c.symbol in morning.spreads}
        worst = max(known.values(), default=0.002)
        return {c.symbol: known.get(c.symbol, worst) * c.trigger for c in chosen}

    def _stopped_by_hand(self) -> bool:
        path = self.cfg.guard.kill_switch_file
        return bool(path) and os.path.exists(path)

    def run_day(self, day: str, ranked: list[Candidate], morning: Morning) -> list[Candidate]:
        d, start_after = date.fromisoformat(day), self.cfg.inplay.range_minutes
        opened, length = datetime.combine(d, REGULAR_OPEN, NY), session_minutes(d)
        self.risk.start_day()
        chosen = [] if self._stopped_by_hand() else self.decide(ranked, morning)

        gaps = self._gaps(chosen, morning)

        steps: list[list[Bar]] = [[] for _ in range(length)]
        for c in chosen:
            for m, o, h, l, close, v in morning.minutes.get(c.symbol, ()):
                if 0 <= m < length:
                    steps[m].append(Bar(c.symbol, opened + timedelta(minutes=m), o, h, l, close, v))
        for m, bars in enumerate(steps):
            if m == start_after:
                for c in chosen:
                    if order := self.order_for(c, opened + timedelta(minutes=m)):
                        self.bus.publish("order", order, "risk")
            self.broker.spreads = {sym: gap_at(gap, m, start_after) for sym, gap in gaps.items()}
            for bar in bars:
                self.execution.on_bar(bar)
            if m >= start_after and (self.broker.positions or self.broker.pending):
                last = m == length - 1
                if self.risk.day_is_lost() or last or self._stopped_by_hand():
                    now = {b.symbol: b for b in bars} or {"": Bar("", opened + timedelta(minutes=m), 0, 0, 0, 0, 0)}
                    self.execution.flatten_all(now, "close" if last else "sent_home")
            self.compliance.mark(self.broker.equity())
        self.compliance.close_day(d, self.broker.equity())
        return chosen

    @classmethod
    def replay(cls, cfg: FirmConfig, root: str | Path, start: date | None, end: date | None,
               journal_path: str | Path | None = None, on_day=None) -> "InPlayFirm":
        """Trade past days from data downloaded with tradingfirm.inplay.prepare."""
        store = Store(root)
        have = sorted(p.name[:10] for p in (store.root / "minutes").glob("*.json.gz"))
        days = [d for d in have if (not start or d >= start.isoformat()) and (not end or d <= end.isoformat())]
        if not days:
            raise DataQualityError(f"no downloaded days in {root}; run python3 -m tradingfirm.inplay.prepare first")
        scout = open_scout(store, cfg.inplay, int(days[0][:4]), int(days[-1][:4]))
        # A silently missing day would hide its result, good or bad
        if gone := [d for d in scout.book.days if days[0] <= d <= days[-1] and d not in set(days)]:
            raise DataQualityError(f"{len(gone)} trading days are missing, first {gone[0]}; run prepare again")
        firm = cls(cfg, journal_path)
        years = range(int(days[0][:4]) - 1, int(days[-1][:4]) + 1)
        firm.data_fingerprint = store.fingerprint(
            ["funds", "outside/vix", "outside/filings", *(f"{k}/{y}" for y in years for k in ("daily", "splits")),
             *(f"{k}/{d}" for d in scout.book.days for k in ("openings", "minutes", "spreads", "outside/short"))])
        firm.run(days, scout, store, OutsideFacts(store, scout.book.days), on_day)
        return firm

    def run(self, days: Iterable[str], scout: Scout, store: Store,
            outside: Callable[[str], dict] | None = None, on_day=None) -> dict:
        self.scout = scout
        try:
            for day in days:
                minutes = store.load(f"minutes/{day}") if store.has(f"minutes/{day}") else {}
                spreads = store.load(f"spreads/{day}") if store.has(f"spreads/{day}") else {}
                morning = Morning(day, minutes, outside(day) if outside else {}, spreads)
                self.run_day(day, scout.rank(day), morning)
                if on_day:
                    on_day(day, self)
        finally:
            self.bus.close()
        return self.compliance.metrics()
