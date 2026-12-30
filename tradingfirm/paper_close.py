"""Forward paper test of the closing desk (tradingfirm.closing). Simulated money only: this module reads
market data and never talks to a broker's trading API.

    python3 -m tradingfirm.paper_close --dir paper_record/closing
    python3 -m tradingfirm.paper_close --test-from 2016-11-01        # test on past years, saves nothing

Run it once a day, any time after New York midnight. It works through every session completed since the
last run and rewrites the record in --dir: state.json, STATUS.md, daily.csv and trades.csv.

Finished days are never recalculated, a new record cannot be backdated, and it refuses to continue
if the settings changed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import stdev

from .closing import BENCHMARK, BILLS, FUNDS, ClosingFirm, Late, Session
from .config import PROFILES, FirmConfig
from .data.alpaca import NY, AlpacaClient, AlpacaError, RateLimit, session_close
from .data.validation import DataQualityError
from .inplay.firm import session_minutes
from .models import Bar, Position, Trade
from .paper import gate_table, write_files
from .paper_day import verdict

PRICED = (*FUNDS, BILLS)
HISTORY_DAYS = 330         # calendar days behind the first new session (rsi25 needs 200 sessions)
ENOUGH = 252               # sessions before the record is worth judging
STEP = 15                  # minutes per bar of the day so far
MIN_DIVIDEND = 0.03        # dollars; smaller differences between adjusted prices are rounding
VERSION = 1


# ---- data -----------------------------------------------------------------
def day_so_far(bars: list[Bar], day: date, minutes_before: int) -> tuple[Late, float]:
    """What was known `minutes_before` the close, and the last regular trade of the day."""
    want = session_minutes(day) // STEP
    if len(bars) < want - 1:
        raise DataQualityError(f"only {len(bars)} of {want} price bars for {day}; try again later")
    cutoff = datetime.combine(day, session_close(day)) - timedelta(minutes=minutes_before + STEP)
    seen = [b for b in bars if b.ts <= cutoff]
    return Late(max(b.high for b in seen), min(b.low for b in seen), seen[-1].close), bars[-1].close


def split_and_dividend(daily: dict[str, dict[tuple[date, str], float]], old: tuple[date, str], new: tuple[date, str]
                       ) -> tuple[float, float]:
    """What happened to a share between two closes: new shares per old one, and dollars paid on each new one.
    `daily`: the closes as traded ("raw"), adjusted for splits ("split"), and for dividends too ("all")."""
    raw, split, every = daily["raw"], daily["split"], daily["all"]
    ratio = (split[new] / raw[new]) / (split[old] / raw[old])
    if abs(ratio - 1) <= 0.01:
        ratio = 1.0
    paid = raw[old] / ratio * (1 - (every[old] / split[old]) / (every[new] / split[new]))
    return ratio, paid if paid >= MIN_DIVIDEND else 0.0


def fetch(client: AlpacaClient, start: date, end: date, trade_from: date, minutes_before: int = 15) -> list[Session]:
    """Every session from `start`. From `trade_from` on they include the day so far."""
    daily = {how: {(b.ts.date(), b.symbol): b.close for b in client.iter_bars(
        list(PRICED), start, end, adjustment=how, timeframe="1Day")} for how in ("raw", "split", "all")}
    auction = client.closing_prices(list(PRICED), start, end)
    bars: dict[tuple[date, str], list[Bar]] = defaultdict(list)
    for b in client.iter_bars(list(FUNDS), trade_from, end, adjustment="raw", timeframe=f"{STEP}Min"):
        bars[b.ts.date(), b.symbol].append(b)

    sessions, before = [], None
    for day in sorted({d for d, _ in daily["raw"]}):
        close, late, split, dividend = {}, {}, {}, {}
        for fund in PRICED:
            key, old = (day, fund), (before, fund)
            if any(key not in prices for prices in daily.values()):
                raise DataQualityError(f"no {fund} price for {day}; try again later")
            close[fund] = auction.get(key, daily["raw"][key])
            if day >= trade_from and fund in FUNDS:
                late[fund], last = day_so_far(bars[key], day, minutes_before)
                close[fund] = auction.get(key, last)
                if abs(close[fund] / last - 1) > 0.02:       # the most ever seen since 2016 is 1%
                    raise DataQualityError(f"the closing price of {fund} on {day} looks wrong: {close[fund]}, "
                                           f"but the last trade was at {last}")
            if before:
                ratio, paid = split_and_dividend(daily, old, key)
                if ratio != 1:
                    split[fund] = ratio
                if paid:
                    dividend[fund] = paid
        if before:
            growth = (close[BILLS] + dividend.get(BILLS, 0.0)) * split.get(BILLS, 1.0) / sessions[-1].close[BILLS] - 1
            if abs(growth) > 0.005:                          # the most ever seen since 2016 is 0.08%
                raise DataQualityError(f"the price of the Treasury-bill fund on {day} looks wrong: {close[BILLS]}")
        sessions.append(Session(day, close, late, split, dividend))
        before = day
    return sessions


# ---- saved state ----------------------------------------------------------
def fingerprint(cfg: FirmConfig) -> str:
    """Hash of everything that decides what the desk does."""
    rules = {k: v for k, v in cfg.to_dict().items() if k in ("broker", "closing", "guard", "gate")}
    return hashlib.sha256(json.dumps([rules, PRICED], sort_keys=True).encode()).hexdigest()


def save(firm: ClosingFirm, meta: dict) -> dict:
    books = firm.compliance
    return {**meta, "version": VERSION, "last_session": books.daily_equity[-1][0].isoformat(),
            "peak": firm.peak, "halted": firm.halted, "benchmark_equity": books.benchmark_equity,
            "daily_equity": [[d.isoformat(), e] for d, e in books.daily_equity],
            "rules": {d.name: {"cash": d.broker.cash, "last_price": d.broker.last_price,
                               "positions": [asdict(p) for p in d.broker.positions.values()],
                               "memory": d.memory, "held": d.held, "parked": d.parked, "interest": d.interest,
                               "daily_equity": [e for _, e in d.compliance.daily_equity],
                               "trades": [asdict(t) for t in d.compliance.trades]} for d in firm.desks}}


def restore(firm: ClosingFirm, state: dict) -> None:
    ts, books = datetime.fromisoformat, firm.compliance
    days = [date.fromisoformat(d) for d, _ in state["daily_equity"]]
    firm.peak, firm.halted = state["peak"], state["halted"]
    books.benchmark_equity = list(state["benchmark_equity"])
    books.equity_curve = [e for _, e in state["daily_equity"]]
    books.daily_equity = list(zip(days, books.equity_curve))
    for desk in firm.desks:
        s, b, c = state["rules"][desk.name], desk.broker, desk.compliance
        b.cash, b.last_price = s["cash"], dict(s["last_price"])
        b.positions = {p["symbol"]: Position(**{**p, "entry_ts": ts(p["entry_ts"])}) for p in s["positions"]}
        desk.memory, desk.held = dict(s["memory"]), dict(s["held"])
        desk.parked, desk.interest = s["parked"], s["interest"]
        c.equity_curve = list(s["daily_equity"])
        c.daily_equity = list(zip(days, c.equity_curve))
        c.trades.extend(Trade(**{**t, "entry_ts": ts(t["entry_ts"]), "exit_ts": ts(t["exit_ts"])})
                        for t in s["trades"])


def advance(state: dict | None, sessions: list[Session], cfg: FirmConfig) -> tuple[dict, ClosingFirm]:
    """Trade every session after the saved one. A new record starts at the latest completed session."""
    days = [s.day for s in sessions]
    if state is None:
        if len(days) < 2:
            raise DataQualityError("Alpaca returned almost no price history")
        last, meta = days[-2], {"started": days[-1].isoformat(), "fingerprint": fingerprint(cfg)}
    else:
        if state["version"] != VERSION or state["fingerprint"] != fingerprint(cfg):
            raise DataQualityError("the strategy settings changed since this record started. "
                                   "Restore them, or start a new record in an empty folder.")
        last, meta = date.fromisoformat(state["last_session"]), {k: state[k] for k in ("started", "fingerprint")}
        if last not in days:
            raise DataQualityError(f"price history does not include the last processed day, {last}")
    return _run(sessions, last, state, meta, cfg)


def _run(sessions: list[Session], last: date, state: dict | None, meta: dict, cfg: FirmConfig
         ) -> tuple[dict, ClosingFirm]:
    history = [s for s in sessions if s.day <= last]
    if len(history) < cfg.closing.trend_days:
        raise DataQualityError(f"only {len(history)} sessions of price history up to {last}, "
                               f"the rules need {cfg.closing.trend_days}")
    firm = ClosingFirm(cfg)
    for s in history:
        firm.learn(s)
    if state:
        restore(firm, state)
    for s in sessions[len(history):]:
        firm.run_day(s)
    return save(firm, meta), firm


# ---- report ---------------------------------------------------------------
# What this same code earned after costs from 2016-11-01 to 2026-12-28 (--test-from 2016-11-01):
# average return and usual swing (standard deviation), % a year.
TESTED = {"panic": (7.4, 7.8), "panic_rsi": (6.9, 7.5), "rsi25": (4.1, 6.9), "month_end_bonds": (4.3, 3.5),
          "all": (5.7, 4.6)}
NAMES = {"panic": "Panic: buy a close near the day's low", "panic_rsi": "Panic after three bad days",
         "rsi25": "Dip in a rising fund", "month_end_bonds": "Bonds at month end"}


def expected(tested: tuple[float, float], sessions: int) -> tuple[float, float]:
    """Total return in % that nine out of ten such periods would fall between, going by the test years."""
    mean, swing = tested
    years = sessions / 252
    return mean * years - 1.645 * swing * years ** 0.5, mean * years + 1.645 * swing * years ** 0.5


def dollars(amount: float) -> str:
    return f"{'-' if amount < 0 else '+'}${abs(amount):,.0f}"


def status_markdown(state: dict, firm: ClosingFirm) -> str:
    m, start, n = firm.compliance.metrics(), firm.cfg.broker.starting_cash, len(state["daily_equity"])
    equity = [start] + [e for _, e in state["daily_equity"]]
    low, high = expected(TESTED["all"], n)
    lines = [
        "# Paper trading record: closing desk (holds 1 to 5 days)", "",
        f"Simulated money. Rules frozen since {state['started']}. Updated through {state['last_session']}, session {n}. "
        "It only buys, and only with its own money, so it is the same for every account profile.", "",
        "| | Bot | SPY, simply held |", "|---|---|---|",
        f"| Value of ${start:,.0f} | ${equity[-1]:,.0f} | ${state['benchmark_equity'][-1]:,.0f} |",
        f"| Return after costs | {m['return_pct']:+.2f}% | {m['benchmark_return_pct']:+.2f}% |",
        f"| Worst drop | {m['max_drawdown_pct']:.2f}% | {m['benchmark_max_drawdown_pct']:.2f}% |",
        f"| Money in use now | {100 * firm.exposure():.0f}% | 100% |", "",
        f"Included above: {dollars(sum(d.interest for d in firm.desks))} from Treasury bills, where money that no rule "
        f"wants waits (now ${sum(d.parked for d in firm.desks):,.0f}).", ""]
    if firm.halted:
        lines += [f"**HALTED ({firm.halted.replace('_', ' ')}).** It sold everything and will not trade again.", ""]
    lines += [
        "**Verdict: " + verdict([(b / a - 1) * 100 for a, b in zip(equity, equity[1:])], ENOUGH, "a year") + "**", "",
        f"By now, 9 out of 10 stretches like the test years would show between {low:+.1f}% and {high:+.1f}%. "
        + ("It is inside that range." if low <= m["return_pct"] <= high else
           "**It is below that range: something may be wrong.**" if m["return_pct"] < low else "It is above that range."), "",
        "| Rule | Return | Usual range by now | Trades | Won | Holds now |", "|---|---|---|---|---|---|"]
    for d in firm.desks:
        r, (low, high) = d.compliance.metrics(), expected(TESTED[d.name], n)
        lines.append(f"| {NAMES[d.name]} | {r['return_pct']:+.2f}% | {low:+.1f}% to {high:+.1f}% | {r['trades']} | "
                     f"{f'''{100 * r['win_rate']:.0f}%''' if r['trades'] else '-'} | {', '.join(d.broker.positions) or 'nothing'} |")
    lines += ["", *gate_table(firm.compliance.gate()), "",
              "Drops are measured at the close. Taxes and currency costs are not included.", ""]
    return "\n".join(lines)


def test_report(firm: ClosingFirm) -> str:
    """The past, rule by rule and year by year."""
    out = [f"{'':17}{'% a year':>9}{'swing':>7}{'per risk':>9}{'worst drop':>11}{'trades':>7}{'won':>6}{'avg trade':>10}"]
    books = [(d.name, d.compliance) for d in firm.desks] + [("all", firm.compliance)]
    for name, c in books:
        m, e = c.metrics(), [c.starting_equity] + [x for _, x in c.daily_equity]
        r = [b / a - 1 for a, b in zip(e, e[1:])]
        each = [(t.exit_price / t.entry_price - 1) * 100 for t in c.trades]
        out.append(f"{name:17}{25200 * sum(r) / len(r):>+9.2f}{100 * stdev(r) * 252 ** .5:>7.2f}{m['sharpe_annualized']:>9.2f}"
                   f"{m['max_drawdown_pct']:>10.1f}%{m['trades']:>7}{100 * m['win_rate']:>5.0f}%{sum(each) / max(len(each), 1):>+9.2f}%")
    m = firm.compliance.metrics()
    out += [f"total {m['return_pct']:+.1f}%, SPY held {m['benchmark_return_pct']:+.1f}% with a worst drop of "
            f"{m['benchmark_max_drawdown_pct']:.1f}%",
            f"of which Treasury bills on idle money {dollars(sum(d.interest for d in firm.desks))}",
            "by year: " + " ".join(_years(firm))]
    return "\n".join(out)


def _years(firm: ClosingFirm) -> list[str]:
    ends, before = {}, firm.compliance.starting_equity
    for day, equity in firm.compliance.daily_equity:
        ends[day.year] = equity
    out = []
    for year, equity in ends.items():
        out.append(f"{year}:{100 * (equity / before - 1):+.1f}%")
        before = equity
    return out


def main(argv: list[str] | None = None, client: AlpacaClient | None = None, today: date | None = None) -> int:
    p = argparse.ArgumentParser(description="Advance the forward paper test of the closing desk (simulated money).")
    p.add_argument("--dir", default="paper_record/closing", help="folder holding the record")
    p.add_argument("--profile", default="india_lrs", choices=sorted(PROFILES), help="all profiles trade it identically")
    p.add_argument("--test-from", type=date.fromisoformat, help="print a test on past sessions from this date; saves nothing")
    args = p.parse_args(argv)
    cfg, folder = FirmConfig.for_profile(args.profile, "closing"), Path(args.dir)
    path = folder / "state.json"
    state = json.loads(path.read_text()) if path.exists() and not args.test_from else None
    if state is None and not args.test_from and folder.exists() and any(folder.glob("*.csv")):
        print(f"{folder} has a record but no state.json; refusing to start over it", file=sys.stderr)
        return 4
    end = (today or datetime.now(NY).date()) - timedelta(days=1)     # completed sessions only
    last = date.fromisoformat(state["last_session"]) if state else None
    # A new record needs only the latest session in detail; a long weekend is at most four days.
    trade_from = args.test_from or (last + timedelta(days=1) if last else end - timedelta(days=5))
    try:
        sessions = fetch(client or AlpacaClient(limit=RateLimit(180)), trade_from - timedelta(days=HISTORY_DAYS), end, trade_from,
                         cfg.closing.minutes_before_close)
        if args.test_from:
            _, firm = _run(sessions, max(s.day for s in sessions if s.day < args.test_from), None, {}, cfg)
            print(test_report(firm))
            return 0
        if state and sessions and sessions[-1].day <= last:
            print(f"Nothing new since {last}.")
            return 0
        state, firm = advance(state, sessions, cfg)
    except (AlpacaError, DataQualityError) as e:
        print(f"Paper run stopped, record unchanged: {e}", file=sys.stderr)
        return 1
    write_files(folder, state, firm.compliance.trades, status_markdown(state, firm))
    m = firm.compliance.metrics()
    print(f"{state['last_session']}: bot {m['return_pct']:+.2f}%, {BENCHMARK} {m['benchmark_return_pct']:+.2f}%, "
          f"{m['trades']} trades in {m['trading_days']} sessions, {100 * firm.exposure():.0f}% invested")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
