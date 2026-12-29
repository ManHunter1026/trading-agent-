"""Multi-day strategy: ranks a wide list of stocks on DAILY bars, holds the best ones
for weeks, and keeps them overnight.

Each session, in order:
  1. Execution fills yesterday's orders at today's open, then checks stops (a stock that
     gaps through its stop overnight fills at the open, not at the stop price).
  2. The data desk adds today's bar to the history.
  3. On the first session of a new month (or week) the ranking desk re-ranks everything
     from closes up to and including today.
  4. The portfolio desk sells what dropped out and buys what is missing. Orders fill at
     the NEXT open. Buys only ever use cash already in the account, so there is no
     margin, no shorting, and sale proceeds are never spent before they arrive.

Overnight limits: many small positions, a cap that trims any winner that grows too
large, a disaster stop on each position, and a drawdown brake that sells everything
and stays out until a human restarts the firm.
"""
from __future__ import annotations

import math
import os
from collections import defaultdict
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from statistics import fmean, pstdev

from .agents.base import Agent
from .agents.compliance import ComplianceOfficer
from .agents.execution import ExecutionTrader
from .brokers import PaperBroker
from .bus import MessageBus
from .config import FirmConfig, SwingConfig
from .data.feeds import Session
from .data.validation import DataQualityError
from .models import Bar, Order, Side

YEAR, MONTH = 252, 21


def _momentum(closes: list[float], months: int) -> float:
    """Return over the last `months`, skipping the most recent month."""
    return closes[-1 - MONTH] / closes[-1 - MONTH * months] - 1


def _volatility(closes: list[float], days: int = 126) -> float:
    window = closes[-days - 1:]
    return pstdev(b / a - 1 for a, b in zip(window, window[1:]))


def _above_trend(closes: list[float]) -> bool:
    return closes[-1] > fmean(closes[-200:])


# Each signal scores one stock from its closes (oldest first). Higher is better;
# None means "not a candidate".
SIGNALS = {
    "momentum_12_1": lambda c: _momentum(c, 12),
    "momentum_6_1": lambda c: _momentum(c, 6),
    "steady_trend": lambda c: (_momentum(c, 12) / (_volatility(c) or math.inf)
                               if _above_trend(c) else None),
    "low_volatility": lambda c: -_volatility(c),
    "pullback": lambda c: -(c[-1] / c[-6] - 1) if _above_trend(c) else None,
}


class DailyDataDesk(Agent):
    name = "data_desk"
    role = "Daily price history"
    HISTORY = YEAR + 1

    def __init__(self, bus: MessageBus):
        super().__init__(bus)
        self.closes: dict[str, list[float]] = defaultdict(list)
        self.missing: dict[str, int] = {}        # sessions since each symbol last traded
        self.market = [1.0]                      # equal-weight index of the whole list

    def on_day(self, bars: dict[str, Bar]) -> None:
        moves = [b.close / self.closes[s][-1] - 1 for s, b in bars.items() if self.closes[s]]
        self.market = [*self.market, self.market[-1] * (1 + (fmean(moves) if moves else 0))][-self.HISTORY:]
        for sym, bar in bars.items():
            self.closes[sym] = [*self.closes[sym], bar.close][-self.HISTORY:]
            self.missing[sym] = 0
        for sym in self.missing:
            if sym not in bars:
                self.missing[sym] += 1

    def candidates(self) -> list[str]:
        return [s for s, c in self.closes.items() if len(c) == self.HISTORY and not self.missing[s]]


class RankingDesk(Agent):
    name = "ranking"
    role = "Ranks every stock"

    def __init__(self, bus: MessageBus, cfg: SwingConfig, data: DailyDataDesk):
        super().__init__(bus)
        if unknown := set(cfg.signal_weights) - set(SIGNALS):
            raise ValueError(f"unknown signals in signal_weights: {sorted(unknown)}")
        self.cfg, self.data = cfg, data

    def rank(self) -> list[str]:
        """Best first. Several signals are combined by averaging their ranks."""
        syms = self.data.candidates()
        total: dict[str, float] = dict.fromkeys(syms, 0.0)
        for name, weight in self.cfg.signal_weights.items():
            scores = {s: SIGNALS[name](self.data.closes[s]) for s in syms}
            for s in [s for s, v in scores.items() if v is None]:
                total.pop(s, None)
            ordered = sorted((s for s, v in scores.items() if v is not None),
                             key=lambda s: (-scores[s], s))
            for place, s in enumerate(ordered):
                if s in total:
                    total[s] += weight * place
        return sorted(total, key=lambda s: (total[s], s))

    def market_ok(self) -> bool:
        m = self.data.market
        return not self.cfg.market_filter or len(m) < 200 or _above_trend(m)


class PortfolioDesk(Agent):
    name = "portfolio"
    role = "Holdings, sizing, overnight limits"

    def __init__(self, bus: MessageBus, cfg: SwingConfig, broker: PaperBroker, data: DailyDataDesk):
        super().__init__(bus)
        self.cfg, self.broker, self.data = cfg, broker, data
        self.wishlist: list[str] = []            # still to buy, best first
        self.peak = broker.equity()
        self.halted = False

    def _sell(self, sym: str, qty: int, ts, reason: str) -> None:
        if not self.broker.has_pending(sym):
            self.publish("order", Order(sym, Side.SELL, qty, ts, reason))

    def rebalance(self, ranked: list[str], ts) -> None:
        keep = set(ranked[:self.cfg.keep_rank])
        equity = self.broker.equity()
        for sym, pos in list(self.broker.positions.items()):
            price = self.broker.last_price[sym]
            if sym not in keep:
                self._sell(sym, pos.qty, ts, "dropped out of the ranking")
            elif pos.qty * price > equity * self.cfg.max_position_pct / 100:
                target = equity * min(1 / self.cfg.holdings, self.cfg.max_position_pct / 100)
                extra = pos.qty - math.floor(target / price)
                self._sell(sym, extra, ts, "trim: position too large")
        self.wishlist = [s for s in ranked[:self.cfg.holdings] if s not in self.broker.positions]
        self.publish("ranking", {"ts": ts, "top": ranked[:self.cfg.holdings]})

    def buy_missing(self, bars: dict[str, Bar], ts) -> None:
        b, cfg = self.broker, self.cfg
        leaving = {o.symbol for o in b.pending if o.side == Side.SELL
                   and o.qty == b.positions[o.symbol].qty}
        slots = cfg.holdings - len(set(b.positions) - leaving)
        cash = b.cash
        size = b.equity() * min(1 / cfg.holdings, cfg.max_position_pct / 100)
        for sym in list(self.wishlist):
            if slots <= 0:
                break
            if sym not in bars or sym in b.positions:
                continue
            price = bars[sym].close
            cost = price * (1 + cfg.cash_buffer_pct / 100)     # room for an overnight gap up
            qty = math.floor(min(size / price, cash / cost))
            if qty * price < size / 2:                         # wait for sale proceeds
                break
            self.publish("order", Order(sym, Side.BUY, qty, ts, "entered the ranking",
                                        stop=price * (1 - cfg.disaster_stop_pct / 100)))
            self.wishlist.remove(sym)
            cash -= qty * cost
            slots -= 1

    def drawdown_breached(self) -> bool:
        equity = self.broker.equity()
        self.peak = max(self.peak, equity)
        return equity <= self.peak * (1 - self.cfg.max_drawdown_pct / 100)


class SwingFirm:
    """Same surface as TradingFirm (desks, bus, broker, compliance, run)."""
    DELISTED_AFTER = 5        # sessions without a bar before a holding is written off as gone

    def __init__(self, cfg: FirmConfig, journal_path: str | Path | None = None,
                 trade_from: date | None = None, benchmark: dict[date, Bar] | None = None):
        self.cfg = cfg
        self.trade_from = trade_from             # earlier sessions only build history
        self.bus = MessageBus(journal_path)
        self.broker = PaperBroker(cfg.broker)
        self.data_desk = DailyDataDesk(self.bus)
        self.ranking = RankingDesk(self.bus, cfg.swing, self.data_desk)
        self.portfolio = PortfolioDesk(self.bus, cfg.swing, self.broker, self.data_desk)
        self.execution = ExecutionTrader(self.bus, self.broker, cfg.guard)
        self.compliance = ComplianceOfficer(self.bus, cfg.gate, self.broker.equity())
        self._period = None
        self.benchmark = benchmark               # SPY by date, for the gate

    @property
    def desks(self):
        return [self.data_desk, self.ranking, self.portfolio, self.execution, self.compliance]

    def _new_period(self, day: date) -> bool:
        period = day.isocalendar()[:2] if self.cfg.swing.rebalance == "weekly" else (day.year, day.month)
        new, self._period = period != self._period, period
        return new

    def _mark_benchmark(self, day: date) -> None:
        """Put the same money in SPY at the open after our first decision (when our own
        first orders fill, with the same slippage) and hold it."""
        if self.benchmark is None:
            return
        if day not in self.benchmark:
            raise DataQualityError(f"no benchmark price for {day}")
        curve, bar = self.compliance.benchmark_equity, self.benchmark[day]
        if not curve:
            curve.append(self.compliance.starting_equity)
        elif len(curve) == 1:
            curve.append(curve[0] * bar.close / (bar.open * (1 + self.cfg.broker.slippage_bps / 10_000)))
        else:
            previous = self.compliance.daily_equity[-1][0]
            curve.append(curve[-1] * bar.close / self.benchmark[previous].close)

    def _close_out(self, sym: str, ts, reason: str) -> None:
        self.execution._report(*self.broker.flatten(sym, self.broker.last_price[sym], ts, reason))

    def run_day(self, day: date, bars: dict[str, Bar]) -> None:
        ts = next(iter(bars.values())).ts
        for bar in bars.values():
            self.execution.on_bar(bar)
        self.data_desk.on_day(bars)
        if self.trade_from and day < self.trade_from:
            return
        for sym in list(self.broker.positions):
            if self.data_desk.missing[sym] >= self.DELISTED_AFTER:
                self._close_out(sym, ts, "delisted")
        desk = self.portfolio
        kill = os.path.exists(self.cfg.guard.kill_switch_file) if self.cfg.guard.kill_switch_file else False
        if not desk.halted and (kill or desk.drawdown_breached()):
            desk.halted = True
            reason = "manual_kill_switch" if kill else "drawdown_brake"
            self.bus.publish("risk_alert", {"event": reason, "day": day.isoformat()}, "portfolio")
            self.broker.cancel_all()
            for sym, pos in list(self.broker.positions.items()):
                desk._sell(sym, pos.qty, ts, reason)     # at the next open: we act after the close
        if not desk.halted:
            if self._new_period(day):
                desk.rebalance(self.ranking.rank() if self.ranking.market_ok() else [], ts)
            desk.buy_missing(bars, ts)
        self._mark_benchmark(day)
        self.compliance.mark(self.broker.equity())
        self.compliance.close_day(day, self.broker.equity())

    def run(self, feed: Iterable[Session], on_day=None) -> dict:
        try:
            ts = None
            for day, steps in feed:
                if len(steps) != 1:
                    raise DataQualityError("the swing strategy needs daily bars "
                                           "(download with --timeframe 1Day)")
                self.run_day(day, steps[0])
                ts = next(iter(steps[0].values())).ts
                if on_day and self.compliance.daily_equity:
                    on_day(day, self)
            self.broker.cancel_all()
            for sym in list(self.broker.positions):       # so every position is in the books
                self._close_out(sym, ts, "end_of_test")
            if self.compliance.daily_equity:
                self.compliance.equity_curve[-1] = self.broker.equity()
                self.compliance.daily_equity[-1] = (self.compliance.daily_equity[-1][0], self.broker.equity())
        finally:
            self.bus.close()
        return self.compliance.metrics()
