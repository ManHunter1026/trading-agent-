"""The small-account desk: the closing desk's four rules with one book of $500 and larger positions. It failed its
test (see README), so no daily workflow runs it. Simulated money only: this module reads market data and never talks to a broker's trading API.

    python3 -m tradingfirm.paper_small --dir paper_record/small
    python3 -m tradingfirm.paper_small --test-from 2021-01-04       # test on past years, saves nothing

The closing desk gives each rule a quarter of the money, so most of it sits idle. Here every rule may ask for its
full size, up to all the money together: usually one to five funds, or nothing. It buys parts of shares, because one
share of SPY costs more than the whole account. It buys only, and never borrows.

Finished days are never recalculated, a new record cannot be backdated, and it refuses to continue if the settings
changed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import stdev

from .closing import BENCHMARK, FUNDS, HISTORY, RULES, Session, View, must_stop
from .config import ClosingConfig, GuardConfig
from .data.alpaca import NY, AlpacaClient, AlpacaError, RateLimit, session_close
from .data.holidays import sessions_left_in_month
from .data.validation import DataQualityError
from .models import Trade
from .paper import write_files
from .paper_close import ENOUGH, HISTORY_DAYS, dollars, expected, fetch
from .paper_day import verdict

VERSION = 1
TESTED = (7.4, 11.1)       # this code from 2021-01-04 to 2026-12-29: average return and usual swing, % a year


@dataclass(frozen=True)
class SmallConfig:
    starting_cash: float = 500.0
    cost_bps: float = 2.0              # lost on every dollar bought or sold ...
    sale_fee: float = 0.02             # ... and dollars per sale: exchange fees are rounded up to whole cents
    min_order: float = 1.0             # dollars; brokers refuse less
    max_drawdown_pct: float = 25.0     # sell everything and halt past this loss from the peak
    rules: ClosingConfig = field(default_factory=ClosingConfig)      # the published rules, shared with the closing desk


@dataclass
class Holding:
    shares: float
    paid: float                        # dollars paid for them, costs included, less dividends received
    since: datetime


class SmallDesk:
    def __init__(self, cfg: SmallConfig, guard: GuardConfig | None = None):
        self.cfg, self.guard = cfg, guard or GuardConfig()
        self.cash = self.peak = cfg.starting_cash
        self.holdings: dict[str, Holding] = {}
        self.memory = {name: dict.fromkeys(RULES[name][1], 0) for name in cfg.rules.rules}
        self.share = dict.fromkeys(FUNDS, 0.0)               # of the money each fund was last meant to have
        self.closes: dict[str, list[float]] = {fund: [] for fund in FUNDS}
        self.price: dict[str, float] = {}
        self.halted = ""
        self.trades: list[Trade] = []
        self.daily_equity: list[tuple[date, float]] = []
        self.benchmark: list[float] = []

    def equity(self) -> float:
        return self.cash + sum(h.shares * self.price[fund] for fund, h in self.holdings.items())

    def learn(self, session: Session) -> None:
        """Add a finished day to the price history, in today's shares."""
        for fund, closes in self.closes.items():
            ratio = session.split.get(fund, 1.0)
            self.closes[fund] = [*(c / ratio for c in closes), session.close[fund]][-HISTORY:]

    def wanted(self, view: View) -> dict[str, float]:
        """The share of the money each fund should have: what the rules ask for, added up, at most 1 together."""
        want = dict.fromkeys(FUNDS, 0.0)
        for name, memory in self.memory.items():
            rule, funds = RULES[name]
            for fund in funds:
                memory[fund], size = rule(self.cfg.rules, view, fund, memory[fund])
                want[fund] += size / len(funds)
        total = max(sum(want.values()), 1.0)
        return {fund: w / total for fund, w in want.items()}

    def run_day(self, session: Session) -> None:
        close_at = datetime.combine(session.day, session_close(session.day))
        before = {f: [c / session.split.get(f, 1.0) for c in closes] for f, closes in self.closes.items()}
        for fund, h in self.holdings.items():
            h.shares *= session.split.get(fund, 1.0)
            received = h.shares * session.dividend.get(fund, 0.0)
            self.cash, h.paid = self.cash + received, h.paid - received
        self.price = {fund: session.late[fund].price for fund in FUNDS}
        self.halted = self.halted or must_stop(self.guard, self.equity(), self.peak, self.cfg.max_drawdown_pct)
        want = (dict.fromkeys(FUNDS, 0.0) if self.halted else
                self.wanted(View(before, session.late, sessions_left_in_month(session.day))))
        # Decided with the prices known before the close, in dollars; filled at the official close, sales first
        money, orders = self.equity(), {}
        for fund in FUNDS:
            if abs(want[fund] - self.share[fund]) > 1e-9:
                has = self.holdings[fund].shares * self.price[fund] if fund in self.holdings else 0.0
                orders[fund] = want[fund] * money - has
        self.share, self.price = want, {fund: session.close[fund] for fund in FUNDS}
        for fund, amount in sorted(orders.items(), key=lambda order: order[1]):
            if amount < 0 or want[fund] == 0:
                self._sell(fund, -amount / session.late[fund].price, want[fund] == 0, close_at)
            else:
                self._buy(fund, min(amount, self.cash), close_at)
        self.learn(session)

        equity = self.equity()
        self.peak = max(self.peak, equity)
        grown = (session.close[BENCHMARK] + session.dividend.get(BENCHMARK, 0.0)) / before[BENCHMARK][-1]
        self.benchmark.append(self.benchmark[-1] * grown if self.benchmark else self.cfg.starting_cash)
        self.daily_equity.append((session.day, equity))

    def _buy(self, fund: str, amount: float, ts: datetime) -> None:
        if amount < self.cfg.min_order:
            return
        h = self.holdings.setdefault(fund, Holding(0.0, 0.0, ts))
        h.shares += amount * (1 - self.cfg.cost_bps / 10_000) / self.price[fund]
        h.paid += amount
        self.cash -= amount

    def _sell(self, fund: str, shares: float, everything: bool, ts: datetime) -> None:
        h = self.holdings.get(fund)
        if h is None:
            return
        shares = h.shares if everything else min(shares, h.shares)
        if not everything and shares * self.price[fund] < self.cfg.min_order:
            return
        got = shares * self.price[fund] * (1 - self.cfg.cost_bps / 10_000) - self.cfg.sale_fee
        paid = h.paid * shares / h.shares
        self.cash += got
        self.trades.append(Trade(fund, 1, round(shares, 6), paid / shares, got / shares, h.since, ts, got - paid,
                                 self.halted or "rules"))
        h.shares, h.paid = h.shares - shares, h.paid - paid
        if everything or h.shares < 1e-9:
            del self.holdings[fund]


# ---- saved state ----------------------------------------------------------
def fingerprint(cfg: SmallConfig) -> str:
    """Hash of everything that decides what the desk does."""
    return hashlib.sha256(json.dumps([asdict(cfg), FUNDS], sort_keys=True).encode()).hexdigest()


def save(desk: SmallDesk, started: str) -> dict:
    return {"version": VERSION, "started": started, "fingerprint": fingerprint(desk.cfg),
            "last_session": desk.daily_equity[-1][0].isoformat(), "cash": desk.cash, "peak": desk.peak,
            "halted": desk.halted, "holdings": {f: asdict(h) for f, h in desk.holdings.items()}, "memory": desk.memory,
            "share": desk.share, "price": desk.price, "benchmark_equity": desk.benchmark,
            "daily_equity": [[d.isoformat(), e] for d, e in desk.daily_equity], "trades": [asdict(t) for t in desk.trades]}


def restore(desk: SmallDesk, state: dict) -> None:
    ts = datetime.fromisoformat
    for name in ("cash", "peak", "halted", "memory", "share", "price"):
        setattr(desk, name, state[name])
    desk.benchmark = list(state["benchmark_equity"])
    desk.holdings = {f: Holding(h["shares"], h["paid"], ts(h["since"])) for f, h in state["holdings"].items()}
    desk.daily_equity = [(date.fromisoformat(d), e) for d, e in state["daily_equity"]]
    desk.trades = [Trade(**{**t, "entry_ts": ts(t["entry_ts"]), "exit_ts": ts(t["exit_ts"])}) for t in state["trades"]]


def run(sessions: list[Session], last: date, cfg: SmallConfig, state: dict | None = None,
        guard: GuardConfig | None = None) -> SmallDesk:
    """Learn from every session up to `last`, then trade the later ones."""
    history = [s for s in sessions if s.day <= last]
    if len(history) < cfg.rules.trend_days:
        raise DataQualityError(f"only {len(history)} sessions of price history up to {last}, "
                               f"the rules need {cfg.rules.trend_days}")
    desk = SmallDesk(cfg, guard)
    for s in history:
        desk.learn(s)
    if state:
        restore(desk, state)
    for s in sessions[len(history):]:
        desk.run_day(s)
    return desk


def advance(state: dict | None, sessions: list[Session], cfg: SmallConfig) -> tuple[dict, SmallDesk]:
    """Trade every session after the saved one. A new record starts at the latest completed session."""
    days = [s.day for s in sessions]
    if state is None:
        if len(days) < 2:
            raise DataQualityError("Alpaca returned almost no price history")
        last, started = days[-2], days[-1].isoformat()
    else:
        if state["version"] != VERSION or state["fingerprint"] != fingerprint(cfg):
            raise DataQualityError("the strategy settings changed since this record started. "
                                   "Restore them, or start a new record in an empty folder.")
        last, started = date.fromisoformat(state["last_session"]), state["started"]
        if last not in days:
            raise DataQualityError(f"price history does not include the last processed day, {last}")
    desk = run(sessions, last, cfg, state)
    return save(desk, started), desk


# ---- report ---------------------------------------------------------------
def worst_drop(values: list[float]) -> float:
    peak, worst = values[0], 0.0
    for v in values:
        peak = max(peak, v)
        worst = max(worst, 1 - v / peak)
    return 100 * worst


def status_markdown(state: dict, desk: SmallDesk) -> str:
    start, n = desk.cfg.starting_cash, len(desk.daily_equity)
    equity, spy = [start] + [e for _, e in desk.daily_equity], [start] + desk.benchmark
    gain, won = 100 * (equity[-1] / start - 1), sum(t.won for t in desk.trades)
    low, high = expected(TESTED, n)
    held = ", ".join(f"{f} ${h.shares * desk.price[f]:,.0f}" for f, h in desk.holdings.items()) or "nothing"
    lines = [
        "# Paper trading record: small account (closing rules, larger positions)", "",
        f"Simulated money. Rules frozen since {state['started']}. Updated through {state['last_session']}, session {n}.", "",
        "| | Bot | SPY, simply held |", "|---|---|---|",
        f"| Value of ${start:,.0f} | ${equity[-1]:,.2f} | ${spy[-1]:,.2f} |",
        f"| Return after costs | {gain:+.2f}% | {100 * (spy[-1] / start - 1):+.2f}% |",
        f"| Worst drop | {worst_drop(equity):.2f}% | {worst_drop(spy):.2f}% |", "",
        f"Holds now: {held}. Cash ${desk.cash:,.2f}. Finished trades: {len(desk.trades)}, won {won}, "
        f"together {dollars(sum(t.pnl for t in desk.trades))}.", ""]
    if desk.halted:
        lines += [f"**HALTED ({desk.halted.replace('_', ' ')}).** It sold everything and will not trade again.", ""]
    return "\n".join(lines + [
        "**Verdict: " + verdict([(b / a - 1) * 100 for a, b in zip(equity, equity[1:])], ENOUGH, "a year") + "**", "",
        f"By now, 9 out of 10 stretches like the test years would show between {low:+.1f}% and {high:+.1f}%. "
        + ("**It is below that range: something may be wrong.**" if gain < low else
           "It is above that range." if gain > high else "It is inside that range."), "",
        "Drops are measured at the close. Taxes and currency costs are not included. Live trading is locked.", ""])


def test_report(desk: SmallDesk) -> str:
    equity = [desk.cfg.starting_cash] + [e for _, e in desk.daily_equity]
    r = [b / a - 1 for a, b in zip(equity, equity[1:])]
    mean, swing = 25200 * sum(r) / len(r), 100 * stdev(r) * 252 ** 0.5
    years, before = {}, equity[0]
    for day, e in desk.daily_equity:
        years[day.year] = e
    shown = []
    for year, e in years.items():
        shown.append(f"{year}:{100 * (e / before - 1):+.1f}%")
        before = e
    return "\n".join([
        f"${equity[0]:,.0f} -> ${equity[-1]:,.2f}, SPY held ${desk.benchmark[-1]:,.2f}",
        f"average {mean:+.2f}% a year, swing {swing:.2f}, per risk {mean / swing:.2f}, worst drop {worst_drop(equity):.1f}% "
        f"(SPY {worst_drop(desk.benchmark):.1f}%), {len(desk.trades)} trades, {sum(t.won for t in desk.trades)} won, "
        f"halted: {desk.halted or 'never'}", "by year: " + " ".join(shown)])


def main(argv: list[str] | None = None, client: AlpacaClient | None = None, today: date | None = None) -> int:
    p = argparse.ArgumentParser(description="Advance the forward paper test of the small-account desk (simulated money).")
    p.add_argument("--dir", default="paper_record/small", help="folder holding the record")
    p.add_argument("--test-from", type=date.fromisoformat, help="print a test on past sessions from this date; saves nothing")
    args = p.parse_args(argv)
    cfg, folder = SmallConfig(), Path(args.dir)
    path = folder / "state.json"
    state = json.loads(path.read_text()) if path.exists() and not args.test_from else None
    if state is None and not args.test_from and folder.exists() and any(folder.glob("*.csv")):
        print(f"{folder} has a record but no state.json; refusing to start over it", file=sys.stderr)
        return 4
    end = (today or datetime.now(NY).date()) - timedelta(days=1)     # completed sessions only
    last = date.fromisoformat(state["last_session"]) if state else None
    trade_from = args.test_from or (last + timedelta(days=1) if last else end - timedelta(days=5))
    try:
        sessions = fetch(client or AlpacaClient(limit=RateLimit(180)), trade_from - timedelta(days=HISTORY_DAYS), end,
                         trade_from, cfg.rules.minutes_before_close)
        if args.test_from:
            print(test_report(run(sessions, max(s.day for s in sessions if s.day < args.test_from), cfg)))
            return 0
        if state and sessions and sessions[-1].day <= last:
            print(f"Nothing new since {last}.")
            return 0
        state, desk = advance(state, sessions, cfg)
    except (AlpacaError, DataQualityError) as e:
        print(f"Paper run stopped, record unchanged: {e}", file=sys.stderr)
        return 1
    write_files(folder, state, desk.trades, status_markdown(state, desk))
    print(f"{state['last_session']}: ${desk.equity():,.2f}, {BENCHMARK} ${desk.benchmark[-1]:,.2f}, {len(desk.trades)} finished "
          f"trades in {len(desk.daily_equity)} sessions, holds {', '.join(desk.holdings) or 'nothing'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
