"""Command-line entry point.

    python -m tradingfirm.run --days 30 --symbols AAPL,MSFT,NVDA
    python -m tradingfirm.run --csv bars.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

from .brokers import LiveBroker, LiveTradingBlocked
from .config import PROFILES, FirmConfig
from .data import CSVFeed, SyntheticFeed
from .firm import TradingFirm
from .models import GateResult


def _fmt(v) -> str:
    if isinstance(v, float):
        return "inf" if math.isinf(v) else f"{v:,.4f}" if abs(v) < 10 else f"{v:,.2f}"
    return str(v)


def print_report(firm: TradingFirm, metrics: dict, gate: GateResult, profile: str = "") -> None:
    if profile:
        print(f"\n=== Account profile: {profile} ===\n  {PROFILES[profile]['description']}")
    print("\n=== Desks ===")
    for d in firm.desks:
        print(f"  {d.name:<17} {d.role}")
    print("\n=== Bus traffic ===")
    print("  " + ", ".join(f"{k}={v}" for k, v in sorted(firm.bus.counts.items())))
    print("\n=== Paper track record ===")
    for k in ("trading_days", "trades", "wins", "losses", "win_rate", "avg_win", "avg_loss",
              "profit_factor", "expectancy", "net_pnl", "return_pct", "max_drawdown_pct",
              "sharpe_annualized", "final_equity"):
        print(f"  {k:<18} {_fmt(metrics[k])}")
    print(f"  {'exit_reasons':<18} {metrics['exit_reasons']}")
    print("\n=== Live-trading gate (compliance) ===")
    for c in gate.checks:
        mark = "PASS" if c.passed else "FAIL"
        print(f"  [{mark}] {c.name:<17} {_fmt(c.value):>12}  needs {c.comparison} {_fmt(c.threshold)}")
    print(f"\n  Live trading: {'ELIGIBLE (human sign-off still required)' if gate.passed else 'LOCKED - paper trading only'}\n")


def write_reports(out: Path, firm: TradingFirm, metrics: dict, gate: GateResult, args) -> None:
    out.mkdir(parents=True, exist_ok=True)
    summary = {
        "run_at": datetime.now().isoformat(timespec="seconds"),
        "mode": "paper",
        "args": vars(args),
        "metrics": {k: (None if isinstance(v, float) and math.isinf(v) else v)
                    for k, v in metrics.items()},
        "gate": {"passed": gate.passed, "checks": [asdict(c) for c in gate.checks]},
        "config": firm.cfg.to_dict(),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    with (out / "trades.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["symbol", "direction", "qty", "entry_ts", "entry_price",
                    "exit_ts", "exit_price", "pnl", "exit_reason"])
        for t in firm.compliance.trades:
            w.writerow([t.symbol, t.direction, t.qty, t.entry_ts, f"{t.entry_price:.4f}",
                        t.exit_ts, f"{t.exit_price:.4f}", f"{t.pnl:.2f}", t.exit_reason])


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Run the multi-agent day-trading firm (paper).")
    p.add_argument("--symbols", default=None,
                   help="comma list (default: AAPL,MSFT,NVDA,AMZN,TSLA; with --csv, every symbol in the file)")
    p.add_argument("--days", type=int, default=30, help="sessions to simulate (synthetic feed)")
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--csv", help="replay intraday bars from this CSV instead of synthetic data")
    p.add_argument("--start", type=date.fromisoformat, help="first date to replay (CSV)")
    p.add_argument("--end", type=date.fromisoformat, help="last date to replay (CSV)")
    p.add_argument("--profile", default="uk_us", choices=sorted(PROFILES),
                   help="account profile: what the account may do (default uk_us)")
    p.add_argument("--config", help="JSON config overrides (see config.py)")
    p.add_argument("--out", default="reports", help="directory for run reports")
    p.add_argument("--live", action="store_true",
                   help="request live trading (refused unless the gate has passed)")
    p.add_argument("--track-record", help="summary.json of a paper run to check for --live")
    args = p.parse_args(argv)

    cfg = (FirmConfig.load(args.config, args.profile) if args.config
           else FirmConfig.for_profile(args.profile))

    if args.live:
        if not args.track_record:
            print("--live needs --track-record pointing at a paper run's summary.json")
            return 2
        rec = json.loads(Path(args.track_record).read_text())
        from .models import GateCheck
        gate = GateResult(rec["gate"]["passed"],
                          tuple(GateCheck(**c) for c in rec["gate"]["checks"]))
        try:
            LiveBroker(gate)
        except (LiveTradingBlocked, NotImplementedError) as e:
            print(f"Live trading refused: {e}")
            return 3

    symbols = [s.strip().upper() for s in (args.symbols or "").split(",") if s.strip()]
    if not symbols and not args.csv:
        symbols = ["AAPL", "MSFT", "NVDA", "AMZN", "TSLA"]
    feed = CSVFeed(args.csv, symbols, args.start, args.end) if args.csv \
        else SyntheticFeed(symbols, args.days, args.seed)

    run_dir = Path(args.out) / datetime.now().strftime("paper_%Y%m%d_%H%M%S")
    run_dir.mkdir(parents=True, exist_ok=True)
    firm = TradingFirm(cfg, journal_path=run_dir / "journal.jsonl")

    def progress(day, f):
        print(f"  {day}  equity ${f.broker.equity():>12,.2f}  trades {len(f.compliance.trades):>4}",
              file=sys.stderr)

    print(f"Paper trading {', '.join(symbols) or 'all symbols'} ({'CSV ' + args.csv if args.csv else f'synthetic, {args.days} days'})",
          file=sys.stderr)
    metrics = firm.run(feed, on_day=progress)
    gate = firm.compliance.gate()
    print_report(firm, metrics, gate, args.profile)
    write_reports(run_dir, firm, metrics, gate, args)
    print(f"Reports written to {run_dir}/ (summary.json, trades.csv, journal.jsonl)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
