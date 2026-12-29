"""Forward paper test of the frozen swing strategy. Simulated money only: this module
reads market data and never talks to a broker's trading API.

    python3 -m tradingfirm.paper --dir paper_record

Run it once a day, any time after New York midnight. It processes every completed session
since the last run (so a missed day is caught up with the same decisions), then rewrites
the record in --dir:

    state.json   the account: positions, cash, waiting orders, trades, daily equity
    STATUS.md    how it is doing against SPY and the live-trading gate
    daily.csv, trades.csv

Two rules keep the test honest. The past is append-only: finished days are never
recalculated. And the rules are frozen: if the settings or the stock list differ from the
ones the record started with, it refuses to continue.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import itertools
import json
import math
import sys
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path

from .config import PROFILES, FirmConfig
from .data.alpaca import NY, AlpacaClient, AlpacaError
from .data.feeds import Session
from .data.universes import LAST_SESSION, UNIVERSES
from .data.validation import DataQualityError
from .models import Bar, GateResult, Order, Position, Side, Trade
from .swing import SwingFirm

UNIVERSE, UNIVERSE_ASOF, BENCHMARK = "sp100_2016", date(2016, 1, 4), "SPY"
HISTORY_DAYS = 450         # calendar days of prices behind every run (needs 253 sessions)
RETIRE_AFTER = 30          # sessions without trading: gone for good, even if the ticker returns
VERSION = 1


# ---- data -----------------------------------------------------------------
def fetch(client: AlpacaClient, start: date, end: date) -> tuple[list[Session], dict[date, Bar]]:
    """Daily bars for the universe, plus the benchmark's by date."""
    last = LAST_SESSION.get(UNIVERSE, {})
    symbols = [s for s in UNIVERSES[UNIVERSE] if last.get(s, date.max) >= start]
    days: dict[date, dict[str, Bar]] = defaultdict(dict)
    for bar in client.iter_bars([*symbols, BENCHMARK], start, end, timeframe="1Day", asof=UNIVERSE_ASOF):
        if start <= bar.ts.date() <= min(end, last.get(bar.symbol, date.max)):
            days[bar.ts.date()][bar.symbol] = bar
    bench = {d: bars.pop(BENCHMARK) for d, bars in days.items() if BENCHMARK in bars}
    sessions = [(d, [dict(sorted(days[d].items()))]) for d in sorted(days) if days[d]]
    return sessions, bench


def check_complete(sessions: list[Session], bench: dict[date, Bar], after: date | None) -> None:
    """Refuse to trade on a half-delivered day: a wrong day can't be undone later."""
    previous = None
    for day, (bars,) in sessions:
        if after is None or day > after:
            if day not in bench:
                raise DataQualityError(f"no {BENCHMARK} price for {day}; try again later")
            if previous and len(bars) < 0.9 * previous:
                raise DataQualityError(f"only {len(bars)} stocks for {day}, expected about "
                                       f"{previous}; try again later")
        previous = len(bars)


# ---- saved state ----------------------------------------------------------
def fingerprint(cfg: FirmConfig) -> str:
    """Hash of everything that decides what the strategy does."""
    rules = {k: v for k, v in cfg.to_dict().items() if k in ("broker", "swing", "guard", "gate")}
    rules["universe"] = UNIVERSES[UNIVERSE]
    return hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest()


def save_state(firm: SwingFirm, meta: dict) -> dict:
    b, p, c = firm.broker, firm.portfolio, firm.compliance
    held = set(b.positions) | {o.symbol for o in b.pending}
    return {
        **meta, "version": VERSION, "last_session": c.daily_equity[-1][0].isoformat(),
        "cash": b.cash, "next_order_id": next(b._ids),
        "positions": [asdict(x) for x in b.positions.values()],
        "pending": [{**asdict(o), "side": o.side.value} for o in b.pending],
        "last_price": {s: b.last_price[s] for s in sorted(held)},
        "wishlist": p.wishlist, "peak": p.peak, "halted": p.halted, "period": list(firm._period or ()),
        "benchmark_equity": c.benchmark_equity,
        "daily_equity": [[d.isoformat(), e] for d, e in c.daily_equity],
        "trades": [asdict(t) for t in c.trades],
    }


def restore(firm: SwingFirm, state: dict) -> None:
    ts = datetime.fromisoformat
    b, p, c = firm.broker, firm.portfolio, firm.compliance
    b.cash, b._ids = state["cash"], itertools.count(state["next_order_id"])
    b.positions = {x["symbol"]: Position(**{**x, "entry_ts": ts(x["entry_ts"])}) for x in state["positions"]}
    b.pending = [Order(**{**o, "side": Side(o["side"]), "ts": ts(o["ts"])}) for o in state["pending"]]
    b.last_price = dict(state["last_price"])
    p.wishlist, p.peak, p.halted = list(state["wishlist"]), state["peak"], state["halted"]
    firm._period = tuple(state["period"]) or None
    c.daily_equity = [(date.fromisoformat(d), e) for d, e in state["daily_equity"]]
    c.equity_curve = [e for _, e in c.daily_equity]
    c.benchmark_equity = list(state["benchmark_equity"])
    c.trades.extend(Trade(**{**t, "entry_ts": ts(t["entry_ts"]), "exit_ts": ts(t["exit_ts"])})
                    for t in state["trades"])


def apply_corporate_actions(firm: SwingFirm, sessions: list[Session], last: date) -> list[str]:
    """Prices are split- and dividend-adjusted, so an event since the last run re-scales
    past prices. Compare the price we stored with today's version of that same price and
    re-scale the holding to match. Its value never changes: a split changes the share
    count, a dividend arrives as cash."""
    b, notes = firm.broker, []
    now: dict[str, float] = {}
    for day, (bars,) in sessions:
        if day <= last:
            now.update({s: bar.close for s, bar in bars.items()})
    for sym, old in list(b.last_price.items()):
        new = now.get(sym)
        if new is None or new == old:
            continue
        f = new / old
        # Dividends and splits lower past prices. A small rise is only a data correction.
        share_f = 1.0 if 1 < f < 1.05 else f
        b.last_price[sym] = new
        if pos := b.positions.get(sym):
            exact = pos.qty / share_f
            pos.qty = max(math.floor(exact + 1e-6), 1)
            b.cash += (exact - pos.qty) * new
            pos.avg_price *= share_f
        for item in [x for x in (pos, *(o for o in b.pending if o.symbol == sym)) if x]:
            item.stop = item.stop * share_f if item.stop else item.stop
        for o in [o for o in b.pending if o.symbol == sym]:
            full_exit = pos and o.side == Side.SELL and o.reason != "trim: position too large"
            o.qty = pos.qty if full_exit else max(math.floor(o.qty / share_f + 1e-6), 1)
        if abs(share_f - 1) > 1e-3:
            notes.append(f"{sym}: past prices re-scaled by {share_f:.4f} (split or dividend)")
    return notes


def advance(state: dict | None, sessions: list[Session], bench: dict[date, Bar],
            cfg: FirmConfig) -> tuple[dict, SwingFirm, list[str]]:
    """Process every session after the saved one. A new record starts at the latest
    completed session, never earlier: a forward test cannot be backdated."""
    if state is None:
        last = sessions[-2][0]
        meta = {"started": sessions[-1][0].isoformat(), "fingerprint": fingerprint(cfg), "retired": []}
    else:
        if state.get("version") != VERSION:
            raise DataQualityError("this record was written by a different version of the paper runner")
        if state["fingerprint"] != fingerprint(cfg):
            raise DataQualityError("the strategy settings changed since this record started. "
                                   "Restore them, or start a new record in an empty folder.")
        last = date.fromisoformat(state["last_session"])
        meta = {k: state[k] for k in ("started", "fingerprint", "retired")}
        if last not in {d for d, _ in sessions}:
            raise DataQualityError(f"price history does not include the last processed day, {last}")
    check_complete(sessions, bench, last)

    firm = SwingFirm(cfg, benchmark=bench)
    retired = set(meta["retired"])
    for day, (bars,) in sessions:
        if day <= last:
            firm.data_desk.on_day({s: b for s, b in bars.items() if s not in retired})
    notes = []
    if state:
        restore(firm, state)
        notes = apply_corporate_actions(firm, sessions, last)
    for day, (bars,) in sessions:
        if day > last:
            firm.run_day(day, {s: b for s, b in bars.items() if s not in retired})
            retired |= {s for s, n in firm.data_desk.missing.items() if n >= RETIRE_AFTER}
    meta["retired"] = sorted(retired)
    return save_state(firm, meta), firm, notes


# ---- report ---------------------------------------------------------------
def status_markdown(state: dict, firm: SwingFirm, cfg: FirmConfig) -> str:
    m, gate, b = firm.compliance.metrics(), firm.compliance.gate(), firm.broker
    days, need = m["trading_days"], cfg.gate.min_trading_days
    equity = b.equity()
    lead = m["return_pct"] - m["benchmark_return_pct"]
    out = [
        "# Paper trading record", "",
        f"Simulated money. Strategy frozen since {state['started']}. "
        f"Updated through {state['last_session']}, session {days} of at least {need}.", "",
        "| | Bot | SPY |", "|---|---|---|",
        f"| Value of $100,000 | ${equity:,.0f} | ${firm.compliance.benchmark_equity[-1]:,.0f} |"
        if cfg.broker.starting_cash == 100_000 else f"| Value | ${equity:,.0f} | |",
        f"| Return after costs | {m['return_pct']:+.2f}% | {m['benchmark_return_pct']:+.2f}% |",
        f"| Worst drop | {m['max_drawdown_pct']:.2f}% | {m['benchmark_max_drawdown_pct']:.2f}% |", "",
        f"The bot is {'ahead of' if lead > 0 else 'behind'} SPY by {abs(lead):.2f} percentage points."
        if lead else "The bot and SPY are level.", ""]
    if firm.portfolio.halted:
        out += ["**HALTED:** the loss limit or the kill switch was triggered. It will not trade again.", ""]
    if days < need:
        out += [f"**Verdict: too early.** Judge it after {need} sessions (about a year).", ""]
    else:
        keep = lead > 0 or m["max_drawdown_pct"] < m["benchmark_max_drawdown_pct"]
        out += ["**Verdict: " + ("worth a closer look." if keep else
                "drop it: it trails SPY and its worst drop is no smaller.") + "**", ""]
    out += [*gate_table(gate), "", f"## Holdings ({len(b.positions)})", "", f"Cash: ${b.cash:,.0f}", ""]
    if b.positions:
        out += ["| Stock | Shares | Value | Gain |", "|---|---|---|---|"]
        out += [f"| {s} | {p.qty} | ${p.qty * b.last_price[s]:,.0f} | {b.last_price[s] / p.avg_price - 1:+.1%} |"
                for s, p in sorted(b.positions.items())]
    out += ["", f"## Orders for the next open ({len(b.pending)})", ""]
    out += [f"- {o.side.value} {o.qty} {o.symbol} ({o.reason})" for o in b.pending] or ["None."]
    out += ["", "Tickers are as of 2016 (for example FB is Meta and PCLN is Booking). "
            "Taxes, currency costs and interest on cash are not included.", ""]
    return "\n".join(out)


def gate_table(gate: GateResult) -> list[str]:
    return ["## Live-trading gate", "", "| Check | Now | Needs | |", "|---|---|---|---|",
            *(f"| {c.name} | {c.value:,.2f} | {c.comparison} {c.threshold:,.2f} | {'✅' if c.passed else '❌'} |"
              for c in gate.checks),
            "", f"Live trading: **{'eligible, human sign-off required' if gate.passed else 'locked'}**"]


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(text)
    tmp.replace(path)


def write_files(folder: Path, state: dict, trades: list[Trade], status: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    _write(folder / "STATUS.md", status)
    with (folder / "daily.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "bot", "spy"])
        w.writerows([d, f"{e:.2f}", f"{s:.2f}"] for (d, e), s in
                    zip(state["daily_equity"], state["benchmark_equity"]))
    with (folder / "trades.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["symbol", "direction", "qty", "entry_ts", "entry_price", "exit_ts", "exit_price", "pnl",
                    "exit_reason"])
        w.writerows([t.symbol, t.direction, t.qty, t.entry_ts, f"{t.entry_price:.4f}", t.exit_ts,
                     f"{t.exit_price:.4f}", f"{t.pnl:.2f}", t.exit_reason] for t in trades)
    _write(folder / "state.json", json.dumps(state, indent=1, default=str))    # last: it marks the day done


def main(argv: list[str] | None = None, client: AlpacaClient | None = None, today: date | None = None) -> int:
    p = argparse.ArgumentParser(description="Advance the forward paper test (simulated money).")
    p.add_argument("--dir", default="paper_record", help="folder holding the record")
    p.add_argument("--profile", default="india_lrs", choices=sorted(PROFILES),
                   help="both profiles trade this strategy identically")
    args = p.parse_args(argv)
    cfg = FirmConfig.for_profile(args.profile, "swing")
    folder = Path(args.dir)
    path = folder / "state.json"
    state = json.loads(path.read_text()) if path.exists() else None
    if state is None and folder.exists() and any(folder.glob("*.csv")):
        print(f"{folder} has a record but no state.json; refusing to start over it", file=sys.stderr)
        return 4

    end = (today or datetime.now(NY).date()) - timedelta(days=1)     # completed sessions only
    base = date.fromisoformat(state["last_session"]) if state else end
    try:
        sessions, bench = fetch(client or AlpacaClient(), base - timedelta(days=HISTORY_DAYS), end)
        if len(sessions) < 2:
            raise DataQualityError("Alpaca returned almost no price history")
        if state and sessions[-1][0] <= base:
            print(f"Nothing new since {base}.")
            return 0
        state, firm, notes = advance(state, sessions, bench, cfg)
    except (AlpacaError, DataQualityError) as e:
        print(f"Paper run stopped, record unchanged: {e}", file=sys.stderr)
        return 1
    write_files(folder, state, firm.compliance.trades, status_markdown(state, firm, cfg))
    for n in notes:
        print(n)
    m = firm.compliance.metrics()
    print(f"{state['last_session']}: bot {m['return_pct']:+.2f}%, SPY {m['benchmark_return_pct']:+.2f}%, "
          f"{len(firm.broker.positions)} holdings, {len(firm.broker.pending)} orders waiting")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
