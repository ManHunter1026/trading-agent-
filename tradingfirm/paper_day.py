"""Forward paper test of the index day-trading desk. Simulated money only: this module reads
market data and never talks to a broker's trading API.

    python3 -m tradingfirm.paper_day --profile uk_us --dir paper_record/uk_us

Run it once a day, any time after New York midnight. Every session completed since the last run
goes through the same desks and the same simulated broker as the backtest. Then it rewrites the
record in --dir: state.json, STATUS.md, daily.csv and trades.csv.

Finished days are never recalculated, a new record cannot be backdated, and it refuses to
continue if the settings changed.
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
from statistics import fmean, stdev

from .config import PROFILES, STRATEGIES, FirmConfig
from .data.alpaca import NY, AlpacaClient, AlpacaError
from .data.feeds import Session
from .data.validation import DataQualityError
from .firm import TradingFirm
from .inplay.firm import session_minutes
from .models import Trade
from .paper import gate_table, write_files

STRATEGY, BENCHMARK = "index", "SPY"
FUNDS = STRATEGIES[STRATEGY]["symbols"]
HISTORY_DAYS = 45          # calendar days behind the first new session (the desk needs 14 sessions)
ENOUGH = 120               # sessions before the record is worth judging
VERSION = 1


def fetch(client: AlpacaClient, start: date, end: date) -> list[Session]:
    days: dict[date, dict[datetime, dict]] = defaultdict(lambda: defaultdict(dict))
    for bar in client.iter_bars(list(FUNDS), start, end):
        days[bar.ts.date()][bar.ts][bar.symbol] = bar
    return [(d, [days[d][t] for t in sorted(days[d])]) for d in sorted(days)]


def fingerprint(cfg: FirmConfig) -> str:
    """Hash of everything that decides what the desk does."""
    rules = {k: v for k, v in cfg.to_dict().items() if k in ("broker", "strategy", "risk", "guard", "gate")}
    return hashlib.sha256(json.dumps([rules, FUNDS], sort_keys=True).encode()).hexdigest()


def squeeze(curve: list[float], start: float) -> list[float]:
    """Four points with the same worst drop, peak and end as the whole minute-by-minute curve."""
    peak = high = low = start
    for e in curve:
        peak = max(peak, e)
        if (peak - e) / peak > (high - low) / high:
            high, low = peak, e
    return [high, low, peak, curve[-1]]


def advance(state: dict | None, sessions: list[Session], cfg: FirmConfig) -> tuple[dict, TradingFirm]:
    """Trade every session after the saved one. A new record starts at the latest completed session."""
    days = [d for d, _ in sessions]
    if state is None:
        if len(days) < 2:
            raise DataQualityError("Alpaca returned almost no price history")
        state = {"version": VERSION, "started": days[-1].isoformat(), "fingerprint": fingerprint(cfg),
                 "last_session": days[-2].isoformat(), "daily_equity": [], "benchmark_equity": [],
                 "curve": [], "trades": []}
    if state["version"] != VERSION or state["fingerprint"] != fingerprint(cfg):
        raise DataQualityError("the strategy settings changed since this record started. "
                               "Restore them, or start a new record in an empty folder.")
    last = date.fromisoformat(state["last_session"])
    if last not in days or days.index(last) < cfg.strategy.daily_lookback:
        raise DataQualityError(f"not enough price history up to the last processed day, {last}")
    for day, steps in sessions:
        for fund in FUNDS if day > last else ():
            have, want = sum(fund in bars for bars in steps), session_minutes(day)
            if have < 0.95 * want:
                raise DataQualityError(f"only {have} of {want} minutes of {fund} for {day}; try again later")

    firm, start = TradingFirm(cfg), cfg.broker.starting_cash
    books, ts = firm.compliance, datetime.fromisoformat
    books.daily_equity = [(date.fromisoformat(d), e) for d, e in state["daily_equity"]]
    books.benchmark_equity, books.equity_curve = list(state["benchmark_equity"]), list(state["curve"])
    books.trades.extend(Trade(**{**t, "entry_ts": ts(t["entry_ts"]), "exit_ts": ts(t["exit_ts"])})
                        for t in state["trades"])
    if books.daily_equity:
        firm.broker.cash = books.daily_equity[-1][1]
    firm.run(sessions, trade_from=last + timedelta(days=1))

    close = {d: next(bars[BENCHMARK].close for bars in reversed(steps) if BENCHMARK in bars) for d, steps in sessions}
    for before, day in zip(days, days[1:]):
        if day > last:
            held = books.benchmark_equity[-1] if books.benchmark_equity else start
            books.benchmark_equity.append(held * close[day] / close[before])
    return {**state, "last_session": days[-1].isoformat(),
            "daily_equity": [[d.isoformat(), e] for d, e in books.daily_equity],
            "benchmark_equity": books.benchmark_equity, "curve": squeeze(books.equity_curve, start),
            "trades": [asdict(t) for t in books.trades]}, firm


def verdict(daily: list[float], enough: int = ENOUGH, about: str = "half a year") -> str:
    """Plain words for: is the average day more than luck explains?"""
    n = len(daily)
    if n < enough:
        return f"too early. Judge it after {enough} sessions (about {about})."
    mean, doubt = fmean(daily), 2 * stdev(daily) / n ** 0.5
    said = f" The average day is {mean:+.3f}%, give or take {doubt:.3f}%."
    if mean > doubt:
        return "it earns more than luck explains." + said
    return ("drop it: it is losing money." if mean <= 0 else "not proven: the profit may still be luck.") + said


def status_markdown(state: dict, firm: TradingFirm, profile: str) -> str:
    m, start = firm.compliance.metrics(), firm.cfg.broker.starting_cash
    equity = [start] + [e for _, e in state["daily_equity"]]
    today = [t for t in firm.compliance.trades if t.exit_ts.date().isoformat() == state["last_session"]]
    lines = [
        f"# Paper trading record: day trading {', '.join(FUNDS)} ({profile})", "",
        f"Simulated money. Rules frozen since {state['started']}. Updated through {state['last_session']}, "
        f"session {m['trading_days']}. Everything is sold by each close.", "",
        "| | Bot | SPY, simply held |", "|---|---|---|",
        f"| Value of ${start:,.0f} | ${equity[-1]:,.0f} | ${state['benchmark_equity'][-1]:,.0f} |",
        f"| Return after costs | {m['return_pct']:+.2f}% | {m['benchmark_return_pct']:+.2f}% |",
        f"| Worst drop | {m['max_drawdown_pct']:.2f}% | {m['benchmark_max_drawdown_pct']:.2f}% |", "",
        "**Verdict: " + verdict([(b / a - 1) * 100 for a, b in zip(equity, equity[1:])]) + "**", "",
        *gate_table(firm.compliance.gate()), "", f"## Trades on {state['last_session']} ({len(today)})", ""]
    if today:
        lines += ["| Fund | | Shares | In | Out | Profit |", "|---|---|---|---|---|---|"]
        lines += [f"| {t.symbol} | {'buy' if t.direction > 0 else 'short'} | {t.qty} | {t.entry_ts:%H:%M} at "
                  f"{t.entry_price:.2f} | {t.exit_ts:%H:%M} at {t.exit_price:.2f} | ${t.pnl:+,.0f} |" for t in today]
    else:
        lines += ["None."]
    return "\n".join([*lines, "", "Taxes, currency costs and interest on cash are not included.", ""])


def main(argv: list[str] | None = None, client: AlpacaClient | None = None, today: date | None = None) -> int:
    p = argparse.ArgumentParser(description="Advance the forward paper test of the day-trading desk (simulated money).")
    p.add_argument("--dir", default="paper_record", help="folder holding the record, one per profile")
    p.add_argument("--profile", required=True, choices=sorted(PROFILES))
    args = p.parse_args(argv)
    cfg, folder = FirmConfig.for_profile(args.profile, STRATEGY), Path(args.dir)
    path = folder / "state.json"
    state = json.loads(path.read_text()) if path.exists() else None
    if state is None and folder.exists() and any(folder.glob("*.csv")):
        print(f"{folder} has a record but no state.json; refusing to start over it", file=sys.stderr)
        return 4
    end = (today or datetime.now(NY).date()) - timedelta(days=1)     # completed sessions only
    base = date.fromisoformat(state["last_session"]) if state else end
    try:
        sessions = fetch(client or AlpacaClient(), base - timedelta(days=HISTORY_DAYS), end)
        if state and sessions and sessions[-1][0] <= base:
            print(f"Nothing new since {base}.")
            return 0
        state, firm = advance(state, sessions, cfg)
    except (AlpacaError, DataQualityError) as e:
        print(f"Paper run stopped, record unchanged: {e}", file=sys.stderr)
        return 1
    write_files(folder, state, firm.compliance.trades, status_markdown(state, firm, args.profile))
    m = firm.compliance.metrics()
    print(f"{state['last_session']}: bot {m['return_pct']:+.2f}%, SPY {m['benchmark_return_pct']:+.2f}%, "
          f"{m['trades']} trades in {m['trading_days']} sessions")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
