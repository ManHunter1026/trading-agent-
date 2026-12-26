"""Download historical 1-minute bars from Alpaca into a CSV for replay.

    python -m tradingfirm.download --symbols AAPL,MSFT,NVDA --start 2025-01-01 --end 2025-12-31
    python -m tradingfirm.run --csv data/bars.csv --start 2025-01-01 --end 2025-09-30   # tune here
    python -m tradingfirm.run --csv data/bars.csv --start 2025-10-01                    # judge here
"""
from __future__ import annotations

import argparse
import sys
from datetime import date

from .data.universes import LAST_SESSION, UNIVERSES
from .data.alpaca import AlpacaClient, AlpacaError, download_csv


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Download Alpaca 1-minute bars to CSV.")
    p.add_argument("--symbols", default="AAPL,MSFT,NVDA,AMZN,TSLA",
                   help=f"comma list, or a named list: {', '.join(UNIVERSES)}")
    p.add_argument("--timeframe", default="1Min", choices=["1Min", "1Day"])
    p.add_argument("--asof", type=date.fromisoformat,
                   help="read tickers as they were on this date (for renamed companies)")
    p.add_argument("--start", required=True, type=date.fromisoformat)
    p.add_argument("--end", required=True, type=date.fromisoformat)
    p.add_argument("--feed", default="sip", choices=["sip", "iex"])
    p.add_argument("--out", default="data/bars.csv")
    args = p.parse_args(argv)
    if args.end < args.start:
        p.error("--end is before --start")

    symbols = list(UNIVERSES.get(args.symbols, ())) or [
        s.strip().upper() for s in args.symbols.split(",") if s.strip()]

    def progress(a, b, n):
        print(f"  {a} .. {b}: {n:,} bars", file=sys.stderr)

    try:
        rows = download_csv(AlpacaClient(), symbols, args.start, args.end, args.out,
                            args.feed, progress, args.timeframe, args.asof,
                            LAST_SESSION.get(args.symbols))
    except AlpacaError as e:
        print(f"Download failed: {e}", file=sys.stderr)
        return 1
    print(f"Wrote {rows:,} bars for {len(symbols)} symbols to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
