"""Record keeping shared by the paper tests of the auction desks (paper_bargains, paper_daymodel).
Simulated money only: nothing here talks to a broker's trading API.

Run them once a day, any time after New York midnight. They work through every session completed since the
last run and rewrite the record in --dir: state.json, STATUS.md, daily.csv and trades.csv.

Finished days are never recalculated, a new record cannot be backdated, and it refuses to continue
if the settings changed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import defaultdict
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from .auction_desk import AuctionDesk, Session
from .bargains import most_traded
from .config import PROFILES, BargainConfig, DayModelConfig, FirmConfig
from .data.alpaca import NY, OFFICIAL, AlpacaClient, AlpacaError, RateLimit
from .data.validation import DataQualityError
from .inplay.outside_data import FUNDS_URL, SourceUnavailable, Web, parse_companies
from .models import Bar, Position, Trade
from .paper import gate_table, write_files
from .paper_close import dollars, expected, split_and_dividend
from .paper_day import verdict

BENCHMARK = "SPY"
HISTORY_DAYS = 45          # calendar days behind the first new session (the list needs 22 sessions)
CHUNK = 2500               # symbols per request
MAX_GAP = 0.5              # an auction this far from the trades around it is a wrong price
ENOUGH = 252               # sessions before the record is worth judging
VERSION = 1


# ---- data -----------------------------------------------------------------
def companies(web: Web) -> list[str]:
    found = parse_companies(web.fetch(FUNDS_URL).decode(errors="replace"))
    if len(found) < 3000:
        raise DataQualityError("the list of US companies does not look right; try again later")
    return found


class Market:
    """The prices every auction desk needs. Each desk adds its own `session`."""

    def __init__(self, client: AlpacaClient, web: Web, cfg: FirmConfig, symbols: list[str], start: date, end: date):
        self.client, self.web, self.cfg, self.symbols = client, web, cfg, symbols
        self.daily: dict[str, dict[date, tuple[float, float]]] = defaultdict(dict)       # close and volume, as traded
        start -= timedelta(days=HISTORY_DAYS)
        for i in range(0, len(symbols), CHUNK):
            for b in client.iter_bars(symbols[i:i + CHUNK], start, end, adjustment="raw", timeframe="1Day"):
                self.daily[b.symbol][b.ts.date()] = (b.close, b.volume)
        self.days = sorted({b.ts.date() for b in client.iter_bars([BENCHMARK], start, end, timeframe="1Day")})

    def session(self, day: date, held: dict[str, date]) -> Session:
        """`held`: stocks owned this morning, and the day each was bought."""
        raise NotImplementedError

    def busiest(self, day: date, cfg: BargainConfig | DayModelConfig) -> list[str]:
        """The most traded companies, from the sessions before `day` only."""
        i = self.days.index(day)
        past = self.days[max(0, i - cfg.lookback - 1):i]
        if len(past) <= cfg.lookback:
            raise DataQualityError(f"only {len(past)} sessions of price history before {day}")
        delivered = [sum(d in rows for rows in self.daily.values()) for d in past]
        if min(delivered) < 0.9 * max(delivered):
            raise DataQualityError(f"a day before {day} is only half delivered; try again later")
        return most_traded({s: [rows.get(d) for d in past[1:]] for s, rows in self.daily.items()}, cfg)

    def before(self, day: date) -> date:
        return self.days[self.days.index(day) - 1]

    def overnight(self, day: date, held: dict[str, date]) -> tuple[dict[str, float], dict[str, float], dict[str, float]]:
        """This morning's price of each stock held, and the splits and dividends since yesterday."""
        opened, split, dividend = {}, {}, {}
        for bought in sorted(set(held.values())):                 # looked up under the ticker it had when bought
            names, before = [s for s, d in held.items() if d == bought], self.before(day)
            daily, first = self._closes(names, before, day, bought)
            auction = self.client.auctions(names, day, day, OFFICIAL, asof=bought)["o"]
            for s in names:
                if (day, s) not in first:
                    continue                                      # it did not trade at all
                opened[s] = auction.get((day, s), first[day, s])
                self.check(s, day, "opening", opened[s], first[day, s])
                if (before, s) in daily["raw"]:
                    ratio, paid = split_and_dividend(daily, (before, s), (day, s))
                    if ratio != 1:
                        split[s] = ratio
                    if paid:
                        dividend[s] = paid
        return opened, split, dividend

    def benchmark(self, day: date) -> float:
        """What SPY has earned since the previous close."""
        before = self.before(day)
        daily, _ = self._closes([BENCHMARK], before, day, None)
        close = self.client.closing_prices([BENCHMARK], before, day)
        old, new = (before, BENCHMARK), (day, BENCHMARK)
        if old not in close or new not in close:
            raise DataQualityError(f"no closing price of {BENCHMARK} for {day}; try again later")
        ratio, paid = split_and_dividend(daily, old, new)
        return (close[new] + paid) * ratio / close[old] - 1

    def _closes(self, symbols: list[str], start: date, end: date, asof: date | None
                ) -> tuple[dict[str, dict[tuple[date, str], float]], dict[tuple[date, str], float]]:
        """Closes on real trading days by adjustment, and first prices as traded."""
        bars: dict[str, dict[tuple[date, str], Bar]] = {
            how: {(b.ts.date(), b.symbol): b for b in self.client.iter_bars(symbols, start, end, adjustment=how,
                                                                            timeframe="1Day", asof=asof) if b.volume > 0}
            for how in ("raw", "split", "all")}
        real = set.intersection(*(set(b) for b in bars.values()))
        return {how: {k: b[k].close for k in real} for how, b in bars.items()}, {k: bars["raw"][k].open for k in real}

    @staticmethod
    def check(symbol: str, day: date, what: str, price: float, near: float) -> None:
        if abs(price / near - 1) > MAX_GAP:
            raise DataQualityError(f"the {what} price of {symbol} on {day} looks wrong: {price}, "
                                   f"but it traded at {near} around that time")


# ---- the record -----------------------------------------------------------
def gain(t: Trade) -> float:
    return t.exit_price / t.entry_price - 1


def trade(t: Trade) -> str:
    return f"{t.symbol} {100 * gain(t):+.1f}%"


def results(trades: list[Trade]) -> str:
    return (f"{len(trades)} stocks, result {dollars(sum(t.pnl for t in trades))}, best {trade(max(trades, key=gain))}, "
            f"worst {trade(min(trades, key=gain))}")


@dataclass(frozen=True)
class Program:
    """The paper test of one desk."""
    name: str                                         # its section in the settings
    title: str
    firm: type[AuctionDesk]
    market: type[Market]
    tested: tuple[float, float]                       # what this same code earned in the test years: average return and
    #                                                   usual swing after costs, % a year
    latest: Callable[[AuctionDesk, str], list[str]]   # the report on one day
    files: Callable[[FirmConfig], list[str]] = lambda cfg: []      # hashes of files that decide what it does

    def fingerprint(self, cfg: FirmConfig) -> str:
        """Hash of everything that decides what the desk does."""
        rules = {k: v for k, v in cfg.to_dict().items() if k in ("broker", self.name, "guard", "gate")}
        return hashlib.sha256(json.dumps([rules, cfg.risk.cash_account, *self.files(cfg)], sort_keys=True).encode()).hexdigest()

    # ---- saved state ----
    @staticmethod
    def save(firm: AuctionDesk, meta: dict) -> dict:
        books, broker = firm.compliance, firm.broker
        return {**meta, "version": VERSION, "last_session": books.daily_equity[-1][0].isoformat(),
                "cash": broker.cash, "positions": [asdict(p) for p in broker.positions.values()],
                "last_price": {s: broker.last_price[s] for s in broker.positions},
                "silent": firm.silent, "peak": firm.peak, "halted": firm.halted,
                "daily_equity": [[d.isoformat(), e] for d, e in books.daily_equity],
                "benchmark_equity": books.benchmark_equity, "trades": [asdict(t) for t in books.trades]}

    @staticmethod
    def restore(firm: AuctionDesk, state: dict) -> None:
        ts, books, broker = datetime.fromisoformat, firm.compliance, firm.broker
        broker.cash, broker.last_price = state["cash"], dict(state["last_price"])
        broker.positions = {p["symbol"]: Position(**{**p, "entry_ts": ts(p["entry_ts"])}) for p in state["positions"]}
        firm.silent, firm.peak, firm.halted = dict(state["silent"]), state["peak"], state["halted"]
        books.daily_equity = [(date.fromisoformat(d), e) for d, e in state["daily_equity"]]
        books.equity_curve = [e for _, e in books.daily_equity]
        books.benchmark_equity = list(state["benchmark_equity"])
        books.trades.extend(Trade(**{**t, "entry_ts": ts(t["entry_ts"]), "exit_ts": ts(t["exit_ts"])}) for t in state["trades"])

    def advance(self, state: dict | None, market: Market, cfg: FirmConfig) -> tuple[dict, AuctionDesk]:
        """Trade every session after the saved one. A new record starts at the latest completed session."""
        firm = self.firm(cfg)
        if state is None:
            if not market.days:
                raise DataQualityError("Alpaca returned no price history")
            days, meta = market.days[-1:], {"started": market.days[-1].isoformat(), "fingerprint": self.fingerprint(cfg)}
        else:
            if state["version"] != VERSION or state["fingerprint"] != self.fingerprint(cfg):
                raise DataQualityError("the strategy settings changed since this record started. "
                                       "Restore them, or start a new record in an empty folder.")
            last, meta = date.fromisoformat(state["last_session"]), {k: state[k] for k in ("started", "fingerprint")}
            if last not in market.days:
                raise DataQualityError(f"price history does not include the last processed day, {last}")
            self.restore(firm, state)
            days = market.days[market.days.index(last) + 1:]
        for day in days:
            firm.run_day(market.session(day, {s: p.entry_ts.date() for s, p in firm.broker.positions.items()}))
        return self.save(firm, meta), firm

    # ---- report ----
    def status_markdown(self, state: dict, firm: AuctionDesk) -> str:
        m, start, n = firm.compliance.metrics(), firm.cfg.broker.starting_cash, len(state["daily_equity"])
        equity, last = [start] + [e for _, e in state["daily_equity"]], state["last_session"]
        low, high = expected(self.tested, n)
        stuck = [s for s in firm.broker.positions if s in firm.silent]
        lines = [
            f"# Paper trading record: {self.title}", "",
            f"Simulated money. Rules frozen since {state['started']}. Updated through {last}, session {n}. "
            "It only buys, and only with its own money that has already settled.", "",
            "| | Bot | SPY, simply held |", "|---|---|---|",
            f"| Value of ${start:,.0f} | ${equity[-1]:,.0f} | ${state['benchmark_equity'][-1]:,.0f} |",
            f"| Return after costs | {m['return_pct']:+.2f}% | {m['benchmark_return_pct']:+.2f}% |",
            f"| Worst drop | {m['max_drawdown_pct']:.2f}% | {m['benchmark_max_drawdown_pct']:.2f}% |",
            f"| Trades finished, won | {m['trades']}, {100 * m['win_rate']:.0f}% | |", ""]
        if firm.halted:
            lines += [f"**HALTED ({firm.halted.replace('_', ' ')}).** It will not buy again.", ""]
        lines += [
            "**Verdict: " + verdict([(b / a - 1) * 100 for a, b in zip(equity, equity[1:])], ENOUGH, "a year") + "**", "",
            f"By now, 9 out of 10 stretches like the test years would show between {low:+.1f}% and {high:+.1f}%. "
            + ("It is inside that range." if low <= m["return_pct"] <= high else
               "**It is below that range: something may be wrong.**" if m["return_pct"] < low else
               "It is above that range."), "",
            f"## {last}", "", *self.latest(firm, last)]
        if stuck:
            lines += [f"Not trading at the moment, still held: {', '.join(sorted(stuck))}.", ""]
        return "\n".join([*lines, *gate_table(firm.compliance.gate()), "",
                          "Drops are measured at the close. Taxes and currency costs are not included.", ""])

    # ---- command line ----
    def main(self, argv: list[str] | None = None, client: AlpacaClient | None = None, web: Web | None = None,
             today: date | None = None) -> int:
        p = argparse.ArgumentParser(description=f"Advance the forward paper test: {self.title}. Simulated money.")
        p.add_argument("--dir", default=f"paper_record/{self.name}", help="folder holding the record")
        p.add_argument("--profile", default="india_lrs", choices=sorted(PROFILES),
                       help="a cash account (india_lrs) buys only with money that has settled")
        args = p.parse_args(argv)
        cfg, folder = FirmConfig.for_profile(args.profile, self.name), Path(args.dir)
        path = folder / "state.json"
        state = json.loads(path.read_text()) if path.exists() else None
        if state is None and folder.exists() and any(folder.glob("*.csv")):
            print(f"{folder} has a record but no state.json; refusing to start over it", file=sys.stderr)
            return 4
        end = (today or datetime.now(NY).date()) - timedelta(days=1)     # completed sessions only
        last = date.fromisoformat(state["last_session"]) if state else None
        client, web = client or AlpacaClient(limit=RateLimit(180)), web or Web()
        try:
            if last and not any(b.ts.date() > last for b in client.iter_bars([BENCHMARK], last, end, timeframe="1Day")):
                print(f"Nothing new since {last}.")
                return 0
            # A new record needs only the latest session; a long weekend is at most four days.
            market = self.market(client, web, cfg, companies(web), last or end - timedelta(days=5), end)
            state, firm = self.advance(state, market, cfg)
        except (AlpacaError, DataQualityError, SourceUnavailable) as e:
            print(f"Paper run stopped, record unchanged: {e}", file=sys.stderr)
            return 1
        write_files(folder, state, firm.compliance.trades, self.status_markdown(state, firm))
        m = firm.compliance.metrics()
        print(f"{state['last_session']}: bot {m['return_pct']:+.2f}%, {BENCHMARK} {m['benchmark_return_pct']:+.2f}%, "
              f"{m['trades']} trades in {m['trading_days']} sessions, {100 * firm.exposure():.0f}% invested")
        return 0
