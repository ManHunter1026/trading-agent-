"""The closing desk: published rules that trade only in the closing auction and hold for one to five
days. Large funds only, buys only, and never with borrowed money.

    panic            buy a fund that closes near the low of its day, sell at the first better close
                     (Pagonidis 2013)
    panic_rsi        buy after a steep three-day fall, sell once it has bounced (same paper)
    rsi25            buy the dip of a fund that is above its 200-day average, sell the bounce
                     (Connors & Alvarez 2009)
    month_end_bonds  own US government bonds for the last three sessions of the month
                     (Hartley & Schwarz 2019)

Each rule is a desk with its own equal part of the money, its own broker account and its own books,
so every rule can be judged, and dropped, on its own.

Every session: 15 minutes before the close each rule looks at the day so far and sends its orders.
They all fill in the closing auction, at the official closing price. Nothing else is ever traded.

Money that no rule wants, 86% of it on an average day, waits in a Treasury-bill fund and earns interest.
"""
from __future__ import annotations

import math
import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from statistics import fmean
from typing import NamedTuple

from .agents.base import Agent
from .agents.compliance import ComplianceOfficer
from .agents.execution import ExecutionTrader
from .brokers import PaperBroker
from .bus import MessageBus
from .config import ClosingConfig, FirmConfig, GuardConfig
from .data.alpaca import session_close
from .data.holidays import sessions_left_in_month
from .models import Bar, Order, Side

STOCK_FUNDS, BOND_FUNDS, BENCHMARK = ("SPY", "QQQ", "IWM", "EFA", "EEM"), ("IEF", "TLT"), "SPY"
FUNDS = (*STOCK_FUNDS, *BOND_FUNDS)
BILLS = "BIL"                     # Treasury bills of 1 to 3 months: where idle money waits
HISTORY = 260                     # closes kept per fund; the longest rule needs 199


class Late(NamedTuple):
    """A fund's day so far, minutes before the close."""
    high: float
    low: float
    price: float

    @property
    def position(self) -> float:
        """Where the price is in the day's range: 0 = at the low, 1 = at the high."""
        return (self.price - self.low) / (self.high - self.low) if self.high > self.low else math.inf


@dataclass(frozen=True)
class Session:
    """One day of prices, as traded that day."""
    day: date
    close: dict[str, float]                                       # official closing prices
    late: dict[str, Late] = field(default_factory=dict)           # empty on days that only build history
    split: dict[str, float] = field(default_factory=dict)         # new shares per old one, on the day it happens
    dividend: dict[str, float] = field(default_factory=dict)      # dollars a share, on the day it is taken out


@dataclass(frozen=True)
class View:
    """All a rule may know when it decides."""
    closes: dict[str, list[float]]                                # official closes of earlier sessions
    late: dict[str, Late]
    sessions_left: int                                            # in this month, after today


# ---- the rules ------------------------------------------------------------
def _rsi(up: float, down: float) -> float:
    return 100.0 if down == 0 else 100 - 100 / (1 + up / down)


def cutler_rsi(closes: list[float], price: float, n: int) -> float:
    """RSI from plain averages of the last n moves."""
    path = [*closes[-n:], price]
    moves = [b - a for a, b in zip(path, path[1:])]
    return _rsi(sum(m for m in moves if m > 0), -sum(m for m in moves if m < 0))


def wilder_rsi(closes: list[float], price: float, n: int) -> float:
    """The usual RSI, with Wilder's smoothing."""
    path = [*closes, price]
    moves = [b - a for a, b in zip(path, path[1:])]
    up, down = fmean(max(m, 0.0) for m in moves[:n]), fmean(max(-m, 0.0) for m in moves[:n])
    for m in moves[n:]:
        up, down = (up * (n - 1) + max(m, 0.0)) / n, (down * (n - 1) + max(-m, 0.0)) / n
    return _rsi(up, down)


# A rule gets what it remembered about one fund and answers (what to remember, how much to hold: 0 to 1).
def panic(cfg: ClosingConfig, view: View, fund: str, _: int) -> tuple[int, float]:
    return 0, float(view.late[fund].position <= cfg.panic_position)


def panic_rsi(cfg: ClosingConfig, view: View, fund: str, active: int) -> tuple[int, float]:
    late = view.late[fund]
    rsi = cutler_rsi(view.closes[fund], late.price, 3)
    active = int(rsi <= cfg.panic_rsi_keep if active else rsi < cfg.panic_rsi_buy)
    return active, float(active and late.position <= cfg.panic_rsi_position)


def rsi25(cfg: ClosingConfig, view: View, fund: str, halves: int) -> tuple[int, float]:
    price, closes = view.late[fund].price, view.closes[fund]
    average = (sum(closes[-(cfg.trend_days - 1):]) + price) / cfg.trend_days
    rsi = wilder_rsi(closes, price, 4)
    if halves and rsi > cfg.rsi25_sell:
        halves = 0
    elif not halves and price > average and rsi < cfg.rsi25_buy:
        halves = 1
    if halves == 1 and rsi < cfg.rsi25_add:
        halves = 2
    return halves, halves / 2


def month_end_bonds(cfg: ClosingConfig, view: View, fund: str, _: int) -> tuple[int, float]:
    return 0, float(1 <= view.sessions_left <= cfg.bond_sessions)


RULES: dict[str, tuple[Callable[[ClosingConfig, View, str, int], tuple[int, float]], tuple[str, ...]]] = {
    "panic": (panic, STOCK_FUNDS),
    "panic_rsi": (panic_rsi, STOCK_FUNDS),
    "rsi25": (rsi25, STOCK_FUNDS),
    "month_end_bonds": (month_end_bonds, BOND_FUNDS),
}


# ---- shared with the bargain desk -----------------------------------------
def corporate_actions(broker: PaperBroker, split: dict[str, float], dividend: dict[str, float]) -> None:
    """Splits change the number of shares. Dividends arrive as cash and lower the price paid,
    so that a trade's profit includes them."""
    for symbol, pos in list(broker.positions.items()):
        if ratio := split.get(symbol):
            exact = pos.qty * ratio
            pos.qty, pos.avg_price = math.floor(exact + 1e-9), pos.avg_price / ratio
            broker.last_price[symbol] /= ratio
            broker.cash += (exact - pos.qty) * broker.last_price[symbol]
            if not pos.qty:
                del broker.positions[symbol]
        if paid := dividend.get(symbol):
            broker.cash += pos.qty * paid
            pos.avg_price -= paid


def must_stop(guard: GuardConfig, equity: float, peak: float, max_drawdown_pct: float) -> str:
    """Why the desk must sell everything and never trade again, or nothing."""
    if guard.kill_switch_file and os.path.exists(guard.kill_switch_file):
        return "manual_kill_switch"
    return "drawdown_brake" if 1 - equity / peak >= max_drawdown_pct / 100 else ""


# ---- the desks ------------------------------------------------------------
class RuleDesk(Agent):
    """One rule, one part of the money, split evenly over the rule's funds."""
    role = "Trades one published rule in the closing auction"

    def __init__(self, name: str, cfg: FirmConfig, money: float):
        super().__init__(MessageBus())
        self.name, self.cfg = name, cfg.closing
        self.rule, self.funds = RULES[name]
        self.broker = PaperBroker(replace(cfg.broker, starting_cash=money))
        self.execution = ExecutionTrader(self.bus, self.broker, cfg.guard)
        self.compliance = ComplianceOfficer(self.bus, cfg.gate, money)
        self.memory = dict.fromkeys(self.funds, 0)
        self.held = dict.fromkeys(self.funds, 0.0)          # 0 to 1 of each fund's share of the money
        self.parked = self.interest = 0.0                   # dollars of its cash now in bills, and earned there

    def see(self, late: dict[str, Late]) -> None:
        self.broker.last_price.update({fund: late[fund].price for fund in self.funds})

    def decide(self, view: View, ts: datetime) -> None:
        size, cash = self.broker.equity() / len(self.funds), self.broker.cash
        for fund in self.funds:
            self.memory[fund], want = self.rule(self.cfg, view, fund, self.memory[fund])
            more, self.held[fund] = want - self.held[fund], want
            if want == 0:
                self.sell(fund, ts, self.name)
            elif more > 0:
                price = view.late[fund].price
                cost = price * (1 + self.cfg.cash_buffer_pct / 100)
                qty = max(math.floor(min(more * size / price, cash / cost)), 0)
                if qty:
                    self.publish("order", Order(fund, Side.BUY, qty, ts, self.name))
                    cash -= qty * cost                       # only money already in the account

    def sell(self, fund: str, ts: datetime, reason: str) -> None:
        if pos := self.broker.positions.get(fund):
            self.publish("order", Order(fund, Side.SELL, pos.qty, ts, reason))

    def park(self, growth: float, worth_it: bool) -> None:
        """Bills held since yesterday's close pay `growth`. Then all cash left goes into bills, or none."""
        worth = self.parked * (1 + growth)
        cash = self.broker.cash + worth - self.parked
        want = max(cash, 0.0) if worth_it else 0.0
        cost = abs(want - worth) * self.cfg.bills_cost_bps / 10_000
        self.interest += worth - self.parked - cost
        self.broker.cash, self.parked = cash - cost, max(want - cost, 0.0)

    def auction(self, session: Session, ts: datetime, growth: float, worth_it: bool) -> None:
        for fund in self.funds:
            price = session.close[fund]
            self.execution.on_bar(Bar(fund, ts, price, price, price, price, 0.0))
        self.park(growth, worth_it)
        self.compliance.mark(self.broker.equity())
        self.compliance.close_day(session.day, self.broker.equity())


class ClosingFirm:
    """Runs the rule desks side by side and keeps the books of the whole."""

    def __init__(self, cfg: FirmConfig):
        if unknown := set(cfg.closing.rules) - set(RULES):
            raise ValueError(f"unknown rules: {sorted(unknown)}")
        self.cfg, start = cfg, cfg.broker.starting_cash
        self.desks = [RuleDesk(name, cfg, start / len(cfg.closing.rules)) for name in cfg.closing.rules]
        self.compliance = ComplianceOfficer(MessageBus(), cfg.gate, start)
        self.closes: dict[str, list[float]] = {fund: [] for fund in FUNDS}
        self.bill_price, self.bill_days = 0.0, []            # last close, and what bills paid each day
        self.peak, self.halted = start, ""

    def equity(self) -> float:
        return sum(d.broker.equity() for d in self.desks)

    def exposure(self) -> float:
        """Share of the money that is invested."""
        return sum(d.broker.gross_exposure() for d in self.desks) / self.equity()

    def learn(self, session: Session) -> None:
        """Add a finished day to the price history, in today's shares."""
        for fund, closes in self.closes.items():
            ratio = session.split.get(fund, 1.0)
            self.closes[fund] = [*(c / ratio for c in closes), session.close[fund]][-HISTORY:]
        self.bill_days = [*self.bill_days, self.bill_growth(session)][-self.cfg.closing.bills_days:]
        self.bill_price = session.close[BILLS]

    def bill_growth(self, session: Session) -> float:
        """What a dollar in bills has earned since the previous close."""
        if not self.bill_price:
            return 0.0
        return ((session.close[BILLS] + session.dividend.get(BILLS, 0.0)) * session.split.get(BILLS, 1.0)
                / self.bill_price - 1)

    def bills_pay(self) -> bool:
        """Do bills pay enough to cover the cost of moving money in and out? Judged by the last few months."""
        cfg, days = self.cfg.closing, self.bill_days
        return (cfg.bills and not self.halted and len(days) == cfg.bills_days
                and 100 * 252 * fmean(days) >= cfg.bills_min_yield_pct)

    def run_day(self, session: Session) -> None:
        close_at = datetime.combine(session.day, session_close(session.day))
        ts = close_at - timedelta(minutes=self.cfg.closing.minutes_before_close)
        before = {fund: closes[-1] / session.split.get(fund, 1.0) for fund, closes in self.closes.items()}
        view = View({f: [c / session.split.get(f, 1.0) for c in closes] for f, closes in self.closes.items()},
                    session.late, sessions_left_in_month(session.day))
        for desk in self.desks:
            corporate_actions(desk.broker, session.split, session.dividend)
            desk.see(session.late)
        self.halted = self.halted or must_stop(self.cfg.guard, self.equity(), self.peak, self.cfg.closing.max_drawdown_pct)
        growth, worth_it = self.bill_growth(session), self.bills_pay()
        for desk in self.desks:
            if self.halted:
                for fund in desk.funds:
                    desk.sell(fund, ts, self.halted)
                    desk.held[fund] = 0.0
            else:
                desk.decide(view, ts)
            desk.auction(session, close_at, growth, worth_it)
        self.learn(session)

        books, equity = self.compliance, self.equity()
        self.peak = max(self.peak, equity)
        held = books.benchmark_equity                        # SPY, bought in the first day's auction
        growth = (session.close[BENCHMARK] + session.dividend.get(BENCHMARK, 0.0)) / before[BENCHMARK]
        held.append(held[-1] * growth if held else books.starting_equity)
        books.trades = [t for desk in self.desks for t in desk.compliance.trades]
        books.mark(equity)
        books.close_day(session.day, equity)
