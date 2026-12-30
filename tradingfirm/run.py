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
from .config import PROFILES, STRATEGIES, FirmConfig
from .data.alpaca import manifest_path_for
from .data.validation import DataQualityError
from .security import csv_safe, make_private, private_dir, sha256_file
from .data import CSVFeed, SyntheticFeed
from .firm import TradingFirm
from .inplay.firm import InPlayFirm
from .swing import SwingFirm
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
              "sharpe_annualized", "final_equity", "benchmark_return_pct",
              "benchmark_max_drawdown_pct"):
        if k in metrics:
            print(f"  {k:<18} {_fmt(metrics[k])}")
    print(f"  {'exit_reasons':<18} {metrics['exit_reasons']}")
    print("\n=== Live-trading gate (compliance) ===")
    for c in gate.checks:
        mark = "PASS" if c.passed else "FAIL"
        print(f"  [{mark}] {c.name:<17} {_fmt(c.value):>12}  needs {c.comparison} {_fmt(c.threshold)}")
    print(f"\n  Live trading: {'ELIGIBLE (human sign-off still required)' if gate.passed else 'LOCKED - paper trading only'}\n")


def write_reports(out: Path, firm: TradingFirm, metrics: dict, gate: GateResult, args,
                  data_info: dict | None = None) -> None:
    private_dir(out)
    summary = {
        "run_at": datetime.now().isoformat(timespec="seconds"),
        "mode": "paper",
        "args": vars(args),
        "metrics": {k: (None if isinstance(v, float) and math.isinf(v) else v)
                    for k, v in metrics.items()},
        "gate": {"passed": gate.passed, "checks": [asdict(c) for c in gate.checks]},
        "config": firm.cfg.to_dict(),
        "data": data_info or {"source": "synthetic", "seed": args.seed},
        "guard_rejects": firm.bus.counts.get("guard_reject", 0),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    with (out / "trades.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["symbol", "direction", "qty", "entry_ts", "entry_price",
                    "exit_ts", "exit_price", "pnl", "exit_reason"])
        for t in firm.compliance.trades:
            w.writerow([csv_safe(t.symbol), t.direction, t.qty, t.entry_ts, f"{t.entry_price:.4f}",
                        t.exit_ts, f"{t.exit_price:.4f}", f"{t.pnl:.2f}", csv_safe(t.exit_reason)])
    for name in ("summary.json", "trades.csv", "journal.jsonl"):
        if (out / name).exists():
            make_private(out / name)


def verify_data_file(path: Path) -> dict:
    """Fingerprint the data being replayed; if it came with a download manifest,
    refuse it when the file no longer matches (edited, corrupted or swapped)."""
    if not path.is_file():
        raise DataQualityError(f"data file not found: {path}")
    digest = sha256_file(path)
    info = {"source": "csv", "path": str(path), "sha256": digest}
    manifest = manifest_path_for(path)
    if manifest.exists():
        expected = json.loads(manifest.read_text()).get("sha256")
        if expected != digest:
            raise DataQualityError(
                f"{path} does not match its download manifest (file changed since download). "
                "Re-download it, or delete the manifest if you changed it on purpose.")
        info["manifest"] = "verified"
    else:
        info["manifest"] = "none"
    return info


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
    p.add_argument("--strategy", default="fast", choices=sorted(STRATEGIES),
                   help="trading style (default fast)")
    p.add_argument("--trade-from", type=date.fromisoformat,
                   help="swing and index: earlier dates build price history but are not traded or scored")
    p.add_argument("--benchmark", help="swing only: daily bars of SPY (one symbol) to judge the bot against")
    p.add_argument("--data-dir", default="data/inplay",
                   help="inplay only: folder filled by python3 -m tradingfirm.inplay.prepare")
    p.add_argument("--config", help="JSON config overrides (see config.py)")
    p.add_argument("--out", default="reports", help="directory for run reports")
    p.add_argument("--live", action="store_true",
                   help="request live trading (refused unless the gate has passed)")
    p.add_argument("--track-record", help="summary.json of a paper run to check for --live")
    args = p.parse_args(argv)
    swing, inplay = args.strategy == "swing", args.strategy == "inplay"
    if own := {"closing": "paper_close", "bargains": "paper_bargains", "daymodel": "paper_daymodel"}.get(args.strategy):
        p.error(f"the {args.strategy} desk has its own program: python3 -m tradingfirm.{own}")
    if inplay and (args.csv or args.symbols):
        p.error("--strategy inplay picks its own stocks from --data-dir")
    if swing and not args.csv:
        p.error("--strategy swing needs --csv with daily bars")
    if args.benchmark and not swing:
        p.error("--benchmark only works with --strategy swing")
    if args.trade_from and not (swing or args.strategy == "index"):
        p.error("--trade-from only works with --strategy swing or index")

    cfg = (FirmConfig.load(args.config, args.profile, args.strategy) if args.config
           else FirmConfig.for_profile(args.profile, args.strategy))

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
    if not symbols and args.strategy == "index":
        symbols = list(STRATEGIES["index"]["symbols"])
    if not symbols and not args.csv:
        symbols = ["AAPL", "MSFT", "NVDA", "AMZN", "TSLA"]
    feed = None if inplay else CSVFeed(args.csv, symbols, args.start, args.end) if args.csv \
        else SyntheticFeed(symbols, args.days, args.seed)

    data_info = benchmark = None
    if args.csv:
        try:
            data_info = verify_data_file(Path(args.csv))
            if args.benchmark:
                data_info["benchmark"] = verify_data_file(Path(args.benchmark))
                benchmark = {}
                for day, (bars, *more) in CSVFeed(args.benchmark):
                    if more or len(bars) != 1:
                        raise DataQualityError("--benchmark needs daily bars of a single symbol")
                    benchmark[day] = next(iter(bars.values()))
        except DataQualityError as e:
            print(f"Refusing to run: {e}", file=sys.stderr)
            return 4

    run_dir = Path(args.out) / datetime.now().strftime("paper_%Y%m%d_%H%M%S")
    private_dir(Path(args.out))
    private_dir(run_dir)
    journal = run_dir / "journal.jsonl"
    if not inplay:
        firm = SwingFirm(cfg, journal, args.trade_from, benchmark) if swing else TradingFirm(cfg, journal)

    def progress(day, f):
        print(f"  {day}  equity ${f.broker.equity():>12,.2f}  trades {len(f.compliance.trades):>4}",
              file=sys.stderr)

    source = args.data_dir if inplay else f"CSV {args.csv}" if args.csv else f"synthetic, {args.days} days"
    print(f"Paper trading {'the stocks in play' if inplay else ', '.join(symbols) or 'all symbols'} ({source})",
          file=sys.stderr)
    try:
        if inplay:
            firm = InPlayFirm.replay(cfg, args.data_dir, args.start, args.end, journal, progress)
            metrics, data_info = firm.compliance.metrics(), {
                "source": "inplay", "path": args.data_dir, "sha256": firm.data_fingerprint}
        else:
            metrics = firm.run(feed, progress) if swing else firm.run(feed, progress, args.trade_from)
    except DataQualityError as e:
        print(f"Refusing to trade: {e}", file=sys.stderr)
        return 4
    if args.csv and feed.rejected:
        print(f"  Data check: skipped {sum(feed.rejected.values())} bad rows {feed.rejected}",
              file=sys.stderr)
        data_info["rejected_rows"] = feed.rejected
    gate = firm.compliance.gate()
    print_report(firm, metrics, gate, args.profile)
    write_reports(run_dir, firm, metrics, gate, args, data_info)
    print(f"Reports written to {run_dir}/ (summary.json, trades.csv, journal.jsonl)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
