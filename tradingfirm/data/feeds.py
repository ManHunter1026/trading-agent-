"""Market data sources. A feed yields one trading session at a time:
(date, steps) where each step maps symbol -> Bar for one timestamp."""
from __future__ import annotations

import csv
import math
import random
from collections import defaultdict
from collections.abc import Iterator
from datetime import date, datetime, time, timedelta
from pathlib import Path

from ..models import Bar
from .validation import DataQualityError, bar_problem

REQUIRED_COLUMNS = ("symbol", "timestamp", "open", "high", "low", "close")

Session = tuple[date, list[dict[str, Bar]]]

SESSION_OPEN = time(9, 30)
BARS_PER_SESSION = 390  # 09:30-16:00 in 1-minute bars


class SyntheticFeed:
    """Random-walk intraday bars with a random trend/chop regime per symbol per day.
    Good for exercising the plumbing; it says nothing about real-market edge."""

    def __init__(self, symbols: list[str], days: int, seed: int = 0,
                 start: date = date(2026, 1, 5), bars_per_session: int = BARS_PER_SESSION):
        self.symbols = symbols
        self.days = days
        self.rng = random.Random(seed)
        self.start = start
        self.bars_per_session = bars_per_session

    def _trading_days(self) -> Iterator[date]:
        d, n = self.start, 0
        while n < self.days:
            if d.weekday() < 5:
                yield d
                n += 1
            d += timedelta(days=1)

    def __iter__(self) -> Iterator[Session]:
        rng = self.rng
        last_close = {s: rng.uniform(20, 300) for s in self.symbols}
        for day in self._trading_days():
            paths: dict[str, list[Bar]] = {}
            for sym in self.symbols:
                vol = rng.uniform(0.0006, 0.0018)             # per-minute volatility
                drift = rng.gauss(0, 0.00003) if rng.random() < 0.5 else 0.0  # ~1%/day trend at most days
                price = last_close[sym] * math.exp(rng.gauss(0, 0.008))  # overnight gap
                bars = []
                ts = datetime.combine(day, SESSION_OPEN)
                for _ in range(self.bars_per_session):
                    o = price
                    c = o * math.exp(drift + rng.gauss(0, vol))
                    h = max(o, c) * math.exp(abs(rng.gauss(0, vol / 2)))
                    lo = min(o, c) * math.exp(-abs(rng.gauss(0, vol / 2)))
                    bars.append(Bar(sym, ts, round(o, 4), round(h, 4), round(lo, 4),
                                    round(c, 4), float(rng.randint(1_000, 50_000))))
                    price = c
                    ts += timedelta(minutes=1)
                paths[sym] = bars
                last_close[sym] = price
            steps = [{s: paths[s][i] for s in self.symbols} for i in range(self.bars_per_session)]
            yield day, steps


class CSVFeed:
    """Intraday bars from a CSV with columns: symbol,timestamp,open,high,low,close,volume
    (timestamp in ISO format, e.g. 2026-01-05T09:30:00). Use this to replay real data.

    Every row is validated. Bad rows (unparseable, impossible prices, bad symbols,
    duplicates) are skipped and counted in `self.rejected`; if more than
    `max_bad_fraction` of the rows are bad, the file is refused outright."""

    def __init__(self, path: str | Path, symbols: list[str] | None = None,
                 start: date | None = None, end: date | None = None,
                 max_bad_fraction: float = 0.01):
        self.path = Path(path)
        self.symbols = symbols
        self.start = start          # inclusive date filters, for in-/out-of-sample splits
        self.end = end
        self.max_bad_fraction = max_bad_fraction
        self.rejected: dict[str, int] = {}
        self.rows_read = 0

    def _reject(self, reason: str) -> None:
        self.rejected[reason] = self.rejected.get(reason, 0) + 1

    def __iter__(self) -> Iterator[Session]:
        self.rejected, self.rows_read = {}, 0
        by_day: dict[date, dict[datetime, dict[str, Bar]]] = defaultdict(lambda: defaultdict(dict))
        with self.path.open(newline="") as f:
            reader = csv.DictReader(f)
            missing = set(REQUIRED_COLUMNS) - set(reader.fieldnames or [])
            if missing:
                raise DataQualityError(f"{self.path} is missing columns: {sorted(missing)}")
            for row in reader:
                self.rows_read += 1
                try:
                    sym = row["symbol"].strip().upper()
                    ts = datetime.fromisoformat(row["timestamp"].strip())
                    bar = Bar(sym, ts, float(row["open"]), float(row["high"]), float(row["low"]),
                              float(row["close"]), float(row.get("volume") or 0))
                except (ValueError, TypeError, AttributeError):
                    self._reject("unparseable row")
                    continue
                if self.symbols and sym not in self.symbols:
                    continue
                if (self.start and ts.date() < self.start) or (self.end and ts.date() > self.end):
                    continue
                problem = bar_problem(bar)
                if problem:
                    self._reject(problem)
                    continue
                step = by_day[ts.date()][ts]
                if sym in step:
                    self._reject("duplicate bar")
                    continue
                step[sym] = bar
        bad = sum(self.rejected.values())
        if self.rows_read and bad / self.rows_read > self.max_bad_fraction:
            raise DataQualityError(
                f"{bad} of {self.rows_read} rows in {self.path} failed validation "
                f"({self.rejected}); refusing to trade on this file")
        for day in sorted(by_day):
            stamps = by_day[day]
            yield day, [stamps[ts] for ts in sorted(stamps)]
