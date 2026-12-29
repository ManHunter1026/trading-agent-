"""Point-in-time price data for the stocks-in-play team.

The hard part of testing this strategy fairly is knowing which stocks existed and how
heavily they traded on each past morning, including those that later went bust. Broker
symbol lists leave many of those out, so tickers are discovered from the price data
itself: every possible 1-4 letter ticker is looked up, under the name it had that day.

Stages, each cached on disk so an interrupted download resumes where it stopped:
  tickers   every ticker that was ever busy enough to matter
  daily     raw daily bars for those (never adjusted for FUTURE splits, which would leak)
  openings  the first 5-minute bar of every eligible stock, every day
  minutes   1-minute bars, 04:00 to the close, for the stocks with the most unusual openings
"""
from __future__ import annotations

import gzip
import hashlib
import itertools
import json
import string
import sys
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
from functools import cached_property
from pathlib import Path
from statistics import median

from ..config import InPlayConfig
from ..data.alpaca import NY, REGULAR_OPEN, AlpacaClient, session_close
from ..security import make_private, private_dir, sha256_file

Row = list            # [key, open, high, low, close, volume]
MARKET = "SPY"        # always downloaded: gives the trading calendar and the market's direction


def _good(r: Row) -> bool:
    _, o, h, l, c, v = r
    return 0 < l <= min(o, c) and max(o, c) <= h < 1e6 and v >= 0


def utc(day: date, at: time) -> str:
    return datetime.combine(day, at, NY).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    """Small gzip-JSON files under one private folder."""

    def __init__(self, root: str | Path):
        self.root = private_dir(root)

    def path(self, name: str) -> Path:
        return self.root / f"{name}.json.gz"

    def has(self, name: str) -> bool:
        return self.path(name).exists()

    def fingerprint(self, names: Iterable[str]) -> str:
        """One hash over these files, so a result can be traced to the exact data behind it."""
        h = hashlib.sha256()
        for name in sorted(names):
            if self.has(name):
                h.update(f"{name}:{sha256_file(self.path(name))}\n".encode())
        return h.hexdigest()

    def load(self, name: str):
        with gzip.open(self.path(name), "rt") as f:
            return json.load(f)

    def save(self, name: str, data) -> None:
        path = self.path(name)
        path.parent.mkdir(exist_ok=True)
        tmp = path.with_suffix(".part")
        with gzip.open(tmp, "wt", compresslevel=4) as f:
            json.dump(data, f, separators=(",", ":"))
        make_private(tmp)
        tmp.replace(path)


class MarketData:
    def __init__(self, client: AlpacaClient, store: Store, cfg: InPlayConfig, workers: int = 8,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.client, self.store, self.cfg, self.workers, self.now = client, store, cfg, workers, now

    # ---- requests ------------------------------------------------------------
    def bars(self, symbols: Iterable[str], start: str, end: str, timeframe: str) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = defaultdict(list)
        asked = set(symbols)                     # anything else in a reply is ignored
        params = {"symbols": ",".join(sorted(asked)), "timeframe": timeframe, "start": start, "end": end,
                  "limit": 10_000, "feed": "sip", "adjustment": "raw",
                  "asof": "-"}                   # the ticker as printed that day, no renaming
        while True:
            page = self.client.get("v2/stocks/bars", params)
            for sym, rows in (page.get("bars") or {}).items():
                if sym in asked:
                    out[sym] += rows
            if not page.get("next_page_token"):
                return out
            params["page_token"] = page["next_page_token"]

    def _parallel(self, work: Callable, items: list, label: str) -> list:
        done = []
        with ThreadPoolExecutor(self.workers) as pool:
            for i, result in enumerate(pool.map(work, items), 1):
                done.append(result)
                if i % 50 == 0 or i == len(items):
                    print(f"  {label}: {i}/{len(items)}", file=sys.stderr, flush=True)
        return done

    # ---- stage 1: which tickers existed ----------------------------------------
    def tickers(self, start: date, end: date, extra: Iterable[str] = ()) -> list[str]:
        name = f"tickers_{start.year}_{end.year}"
        if not self.store.has(name):
            letters = ["".join(t) for n in range(1, 5)
                       for t in itertools.product(string.ascii_uppercase, repeat=n)]
            every = letters + sorted(set(extra) - set(letters))
            chunks = [every[i:i + 4000] for i in range(0, len(every), 4000)]
            # A 14-day average of N shares needs at least 7N in one of the two months it spans.
            floor = 7 * self.cfg.min_avg_volume

            def busy(chunk):
                found = self.bars(chunk, utc(start, time(0)), utc(end, time(23)), "1Month")
                return [s for s, rows in found.items()
                        if any(b["v"] >= floor and b["h"] >= self.cfg.min_price for b in rows)]
            self.store.save(name, sorted({s for part in self._parallel(busy, chunks, "tickers")
                                          for s in part} | {MARKET}))
        return self.store.load(name)

    # ---- stage 2: daily bars and splits -----------------------------------------
    def _have_year(self, name: str, year: int) -> bool:
        """A finished year is downloaded once; the current one is refreshed every time."""
        return self.store.has(f"{name}/{year}") and year < self.now().year

    def download_daily(self, tickers: list[str], year: int) -> None:
        if self._have_year("daily", year):
            return
        # The free plan does not give out the most recent 15 minutes
        end = min(datetime(year, 12, 31, 23, tzinfo=timezone.utc), self.now() - timedelta(minutes=20))
        chunks = [tickers[i:i + 160] for i in range(0, len(tickers), 160)]

        def fetch(chunk):
            got = self.bars(chunk, f"{year}-01-01T00:00:00Z", end.strftime("%Y-%m-%dT%H:%M:%SZ"), "1Day")
            rows = {s: [[b["t"][:10], b["o"], b["h"], b["l"], b["c"], b["v"]] for b in bars]
                    for s, bars in got.items()}
            return {s: [r for r in rs if _good(r)] for s, rs in rows.items()}
        merged = {}
        for part in self._parallel(fetch, chunks, f"daily {year}"):
            merged.update(part)
        self.store.save(f"daily/{year}", merged)

    def download_splits(self, year: int) -> None:
        if self._have_year("splits", year):
            return
        out, params = defaultdict(list), {"types": "forward_split,reverse_split,name_change", "limit": 1000,
                                          "start": f"{year}-01-01", "end": f"{year}-12-31"}
        names = []
        while True:
            page = self.client.get("v1/corporate-actions", params)
            acts = page.get("corporate_actions") or {}
            for kind in ("forward_splits", "reverse_splits"):
                for a in acts.get(kind, []):
                    if a.get("old_rate") and a.get("new_rate"):
                        out[a["symbol"]].append([a["ex_date"], a["new_rate"] / a["old_rate"]])
            names += [[a["process_date"], a["old_symbol"], a["new_symbol"]] for a in acts.get("name_changes", [])]
            if not page.get("next_page_token"):
                break
            params["page_token"] = page["next_page_token"]
        self.store.save(f"splits/{year}", {"splits": out, "renamed": names})

    # ---- stages 3 and 4 ---------------------------------------------------------
    def download_openings(self, wanted: dict[str, list[str]]) -> None:
        """`wanted`: day -> symbols. One small file per day."""
        width = self.cfg.range_minutes

        def fetch(day: str):
            d = date.fromisoformat(day)
            syms = wanted[day]
            got: dict[str, Row] = {}
            for i in range(0, len(syms), 2500):
                found = self.bars(syms[i:i + 2500], utc(d, REGULAR_OPEN),
                                  utc(d, time(9, 30 + width - 1)), f"{width}Min")
                for s, bars in found.items():
                    row = [0, *(bars[0][k] for k in "ohlcv")]
                    if _good(row):
                        got[s] = row[1:]
            self.store.save(f"openings/{day}", got)
        self._parallel(fetch, [d for d in sorted(wanted) if not self.store.has(f"openings/{d}")], "openings")

    def download_minutes(self, wanted: dict[str, list[str]]) -> None:
        def fetch(day: str):
            d = date.fromisoformat(day)
            close = session_close(d)
            opened = datetime.combine(d, REGULAR_OPEN, NY).astimezone(timezone.utc)
            zero = opened.hour * 60 + opened.minute
            last = (datetime.combine(d, close) - timedelta(minutes=1)).time()
            got = {}
            for s, bars in self.bars(sorted({*wanted[day], MARKET}), utc(d, time(4)), utc(d, last), "1Min").items():
                rows = [[int(b["t"][11:13]) * 60 + int(b["t"][14:16]) - zero, *(b[k] for k in "ohlcv")]
                        for b in bars]
                got[s] = [r for r in rows if _good(r)]
            self.store.save(f"minutes/{day}", got)
        self._parallel(fetch, [d for d in sorted(wanted) if not self.store.has(f"minutes/{d}")], "minutes")

    def download_spreads(self, wanted: dict[str, list[str]], seconds: int = 10) -> None:
        """The usual gap between ask and bid in the last seconds before the decision."""
        def fetch(day: str):
            end = datetime.combine(date.fromisoformat(day), REGULAR_OPEN, NY) \
                + timedelta(minutes=self.cfg.range_minutes)
            params = {"symbols": ",".join(sorted(wanted[day])), "limit": 10_000, "feed": "sip", "asof": "-",
                      "start": (end - timedelta(seconds=seconds)).isoformat(), "end": end.isoformat()}
            gaps: dict[str, list[float]] = defaultdict(list)
            while True:
                page = self.client.get("v2/stocks/quotes", params)
                for sym, quotes in (page.get("quotes") or {}).items():
                    if sym in wanted[day]:
                        gaps[sym] += [q["ap"] - q["bp"] for q in quotes if 0 < q["bp"] < q["ap"]]
                if not page.get("next_page_token"):
                    break
                params["page_token"] = page["next_page_token"]
            self.store.save(f"spreads/{day}", {s: round(median(g), 4) for s, g in gaps.items() if g})
        self._parallel(fetch, [d for d in sorted(wanted) if not self.store.has(f"spreads/{d}")], "spreads")


class DailyBook:
    """Daily history with the statistics known BEFORE each day's open."""

    def __init__(self, store: Store, years: Iterable[int], cfg: InPlayConfig):
        self.cfg = cfg
        self.rows: dict[str, list[Row]] = defaultdict(list)
        self.splits: dict[str, dict[str, float]] = defaultdict(dict)
        self.renamed: list[list[str]] = []
        for y in years:
            for s, rows in store.load(f"daily/{y}").items():
                self.rows[s] += rows
            extra = store.load(f"splits/{y}")
            for s, items in extra["splits"].items():
                self.splits[s].update({d: f for d, f in items})
            self.renamed += extra["renamed"]
        self.days = [r[0] for r in self.rows[MARKET]]
        self.day_index = {d: i for i, d in enumerate(self.days)}
        self.dates = {s: [r[0] for r in rows] for s, rows in self.rows.items()}

    @cached_property
    def screen(self) -> dict[str, list[str]]:
        """day -> tickers worth a closer look that morning. Cheap running sums over every
        stock; `eligible` then does the exact check."""
        cfg, n, out = self.cfg, self.cfg.lookback, defaultdict(list)
        for sym, rows in self.rows.items():
            cuts = sorted(self.splits.get(sym) or ())
            volume = ranges = 0.0
            spans = [0.0]
            for i in range(1, len(rows)):
                prev, r = rows[i - 1][4], rows[i]
                spans.append(max(r[2], prev) - min(r[3], prev))
                volume += r[5]
                ranges += spans[i]
                if i > n:
                    volume -= rows[i - n][5]
                    ranges -= spans[i - n]
                if i < n:
                    continue
                k = self.day_index.get(r[0])
                if k is None or k + 1 == len(self.days):
                    continue
                split = cuts and any(rows[i - n][0] <= c <= self.days[k + 1] for c in cuts)
                if split or (volume >= n * cfg.min_avg_volume and ranges >= n * cfg.min_atr * 0.999
                             and r[4] >= cfg.min_price / 2):
                    out[self.days[k + 1]].append(sym)
        return out

    def split_factor(self, sym: str, since: str, until: str) -> float:
        """New shares per old share for splits after `since`, up to and including `until`."""
        factor = 1.0
        for day, f in (self.splits.get(sym) or {}).items():
            if since < day <= until:
                factor *= f
        return factor

    def before(self, sym: str, day: str, n: int) -> list[Row] | None:
        """The last n daily bars before `day`, in today's share terms; None if history is short,
        or stale (a different company may have used the ticker before a gap)."""
        dates = self.dates.get(sym)
        if not dates:
            return None
        i = bisect_left(dates, day)
        k = bisect_left(self.days, day)
        if i < n or k < n + 5 or dates[i - n] < self.days[k - n - 5]:
            return None
        rows, factor, out = self.rows[sym], 1.0, []
        cuts = self.splits.get(sym) or {}
        if day in cuts:
            factor *= cuts[day]
        for r in reversed(rows[i - n:i]):
            out.append([r[0], r[1] / factor, r[2] / factor, r[3] / factor, r[4] / factor, r[5] * factor]
                       if factor != 1 else r)
            if r[0] in cuts:
                factor *= cuts[r[0]]
        return out[::-1]

    def on(self, sym: str, day: str) -> Row | None:
        dates = self.dates.get(sym, [])
        i = bisect_left(dates, day)
        return self.rows[sym][i] if i < len(dates) and dates[i] == day else None

    def stats(self, sym: str, day: str) -> dict | None:
        """Average volume, average true range and previous close, or None if not known."""
        n = self.cfg.lookback
        past = self.before(sym, day, n + 1)
        if past is None:
            return None
        ranges = [max(r[2], p[4]) - min(r[3], p[4]) for p, r in zip(past, past[1:])]
        return {"avg_volume": sum(r[5] for r in past[1:]) / n, "atr": sum(ranges) / n,
                "prev_close": past[-1][4], "prev_day": past[-1][0],
                "week_return": past[-1][4] / past[-6][4] - 1,
                "month_high": max(r[2] for r in past[1:]), "month_low": min(r[3] for r in past[1:]),
                # Yesterday fell 10%: the short-sale rule still applies today
                "restricted": past[-1][3] <= 0.9 * past[-2][4]}

    def eligible(self, sym: str, day: str) -> dict | None:
        st = self.stats(sym, day)
        c = self.cfg
        if st and st["avg_volume"] >= c.min_avg_volume and st["atr"] >= c.min_atr \
                and st["prev_close"] >= c.min_price / 2:      # the real price test uses today's open
            return st
        return None
