"""What the desks that trade single companies in the auctions share: one account, its books, and what to do
with a stock that stops trading. They only buy, and only with their own money that has already settled."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from .agents.base import Agent
from .agents.compliance import ComplianceOfficer
from .agents.execution import ExecutionTrader
from .brokers import PaperBroker
from .bus import MessageBus
from .closing import corporate_actions, must_stop
from .config import BargainConfig, DayModelConfig, FirmConfig
from .data.alpaca import REGULAR_OPEN
from .models import Bar, Order, Side


@dataclass(frozen=True)
class Stock:
    """One stock to send an order for, as known when the orders go out."""
    price: float                                                  # the last trade
    move: float = 0.0                                             # a usual day's move: 0.05 = 5%


@dataclass(frozen=True)
class Session:
    """One day of prices, as traded that day."""
    day: date
    stocks: dict[str, Stock]                                      # today's orders, chosen without knowing what follows
    close: dict[str, float]                                       # official closing prices of those stocks
    open: dict[str, float] = field(default_factory=dict)          # official opening prices, and of what was held overnight
    split: dict[str, float] = field(default_factory=dict)         # new shares per old one, for what was held
    dividend: dict[str, float] = field(default_factory=dict)      # dollars a share, for what was held
    market: float = 0.0                                           # what SPY has earned since the previous close


class AuctionDesk(Agent):
    """A desk says in `trade` what it buys. Whatever it still owns the next morning is sold in the opening auction."""

    def __init__(self, cfg: FirmConfig, rules: BargainConfig | DayModelConfig):
        super().__init__(MessageBus())
        self.cfg, self.rules, start = cfg, rules, cfg.broker.starting_cash
        self.broker = PaperBroker(cfg.broker)
        self.execution = ExecutionTrader(self.bus, self.broker, cfg.guard)
        self.compliance = ComplianceOfficer(self.bus, cfg.gate, start)
        self.peak, self.halted = start, ""
        self.silent: dict[str, int] = {}                          # stocks held that had no price: for how many sessions

    def trade(self, session: Session, money: float) -> None:
        """Send the day's orders. `money`: cash that is there and has settled."""
        raise NotImplementedError

    def exposure(self) -> float:
        """Share of the money that is invested."""
        return self.broker.gross_exposure() / self.broker.equity()

    def run_day(self, session: Session) -> None:
        unsettled = self._sell_leftovers(session)
        self.halted = self.halted or must_stop(self.cfg.guard, self.broker.equity(), self.peak,
                                               self.rules.max_drawdown_pct)
        if not self.halted:
            self.trade(session, self.broker.cash - (unsettled if self.cfg.risk.cash_account else 0.0))

        books, equity = self.compliance, self.broker.equity()
        self.peak = max(self.peak, equity)
        held = books.benchmark_equity                             # SPY, bought in the first day's closing auction
        held.append(held[-1] * (1 + session.market) if held else books.starting_equity)
        books.mark(equity)
        books.close_day(session.day, equity)

    def _sell_leftovers(self, session: Session) -> float:
        """Sell everything held overnight in the opening auction. Returns the proceeds, which settle the next day."""
        before, ts = self.broker.cash, datetime.combine(session.day, REGULAR_OPEN)
        corporate_actions(self.broker, session.split, session.dividend)
        for symbol in list(self.broker.positions):
            price, reason = session.open.get(symbol), "next_open"
            if price is None:                                     # halted: keep it, but not forever
                self.silent[symbol] = self.silent.get(symbol, 0) + 1
                if self.silent[symbol] < self.rules.gone_after:
                    continue
                price, reason = 0.0, "gone"
            self._sell(symbol, ts, price, reason)
        return self.broker.cash - before

    def _sell(self, symbol: str, ts: datetime, price: float, reason: str) -> None:
        self.silent.pop(symbol, None)
        self._order(symbol, Side.SELL, self.broker.positions[symbol].qty, ts, reason)
        self._auction(symbol, ts, price)

    def _order(self, symbol: str, side: Side, qty: int, ts: datetime, reason: str, limit: float | None = None) -> None:
        self.publish("order", Order(symbol, side, qty, ts, reason, limit=limit))

    def _auction(self, symbol: str, ts: datetime, price: float) -> None:
        self.execution.on_bar(Bar(symbol, ts, price, price, price, price, 0.0))
