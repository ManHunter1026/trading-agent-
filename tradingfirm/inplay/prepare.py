"""Download everything the stocks-in-play team needs for a range of dates.

    python3 -m tradingfirm.inplay.prepare --start 2021-01-04 --end 2023-12-29

Safe to stop and restart: finished pieces are kept. Three years take about an hour on
Alpaca's free plan, which allows 200 requests a minute.
"""
from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from pathlib import Path

from ..config import InPlayConfig
from ..data.alpaca import AlpacaClient, RateLimit
from .market_data import MARKET, MarketData, Store
from .outside_data import Web, download_all, download_funds
from .scout import Scout, open_scout, wanted_openings

FIRST_DAY = date(2020, 11, 1)       # ticker discovery always covers the same span
_scout: Scout | None = None


def _start_worker(root: str, cfg: InPlayConfig, first: int, last: int) -> None:
    global _scout
    _scout = open_scout(Store(root), cfg, first, last)


def _wanted(days: list[str]) -> dict[str, list[str]]:
    return wanted_openings(_scout, days)


def _ranked(days: list[str]) -> dict[str, list[str]]:
    return {d: [c.symbol for c in _scout.rank(d)] for d in days}


def prepare(root: str, start: date, end: date, cfg: InPlayConfig, workers: int = 2,     # about 2 GB each
            per_minute: int = 185) -> None:
    store = Store(root)
    if not store.has("funds"):
        download_funds(Web(), store)
    data = MarketData(AlpacaClient(limit=RateLimit(per_minute)), store, cfg)
    tickers = data.tickers(FIRST_DAY, end)
    for year in range(start.year - 1, end.year + 1):
        data.download_splits(year)
        data.download_daily(tickers, year)
    days = [r[0] for year in range(start.year, end.year + 1) for r in store.load(f"daily/{year}")[MARKET]
            if start.isoformat() <= r[0] <= end.isoformat()]
    # Consecutive blocks, one per process: ranking reuses the previous days' openings.
    blocks = [days[i:i + 64] for i in range(0, len(days), 64)]
    with ProcessPoolExecutor(workers, initializer=_start_worker,
                             initargs=(root, cfg, start.year, end.year)) as pool:
        wanted: dict[str, set[str]] = {}
        for part in pool.map(_wanted, blocks):
            for d, names in part.items():
                wanted.setdefault(d, set()).update(names)
        data.download_openings({d: sorted(s) for d, s in wanted.items()})
        ranked: dict[str, list[str]] = {}
        for part in pool.map(_ranked, blocks):
            ranked.update(part)
    in_play = {d: names for d, names in ranked.items() if names}
    data.download_minutes(in_play)
    data.download_spreads(in_play)
    everyday = [r[0] for year in range(start.year - 1, end.year + 1)
                for r in store.load(f"daily/{year}")[MARKET] if r[0] <= end.isoformat()]
    before = everyday.index(days[0])
    download_all(store, everyday[max(0, before - cfg.lookback - 1):], in_play,
                 lambda line: print(line, file=sys.stderr, flush=True))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--start", type=date.fromisoformat, required=True)
    p.add_argument("--end", type=date.fromisoformat, required=True)
    p.add_argument("--dir", default="data/inplay", help="where to keep the data")
    p.add_argument("--per-minute", type=int, default=185, help="requests a minute (free plan: up to 200)")
    a = p.parse_args(argv)
    prepare(str(Path(a.dir)), a.start, a.end, InPlayConfig(), per_minute=a.per_minute)
    print("Everything is downloaded.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
