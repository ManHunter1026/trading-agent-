"""Facts from sources other than the broker. All are free, official and need no key:

  Cboe          VIX, the market's fear index            (daily, since 1990)
  FINRA         share of volume sold short, per stock   (daily, published each evening)
  SEC           company filings with the exact time     (8-K = important company news)
  Nasdaq Trader which tickers are funds, not companies

Everything handed out for a day was public before that day's open.
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import os
import re
import time as _time
import urllib.error
import urllib.request
import zipfile
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from statistics import fmean, median

from ..data.alpaca import RateLimit, _default_opener
from .market_data import Store

VIX_URL = "https://cdn-api.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
VIX_3_MONTHS_URL = VIX_URL.replace("VIX_", "VIX3M_")
SHORT_URL = "https://cdn.finra.org/equity/regsho/daily/CNMSshvol{day}.txt"
FUNDS_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqtraded.txt"
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_INDEX_URL = "https://www.sec.gov/Archives/edgar/full-index/{year}/QTR{quarter}/form.gz"
SEC_FILING_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{flat}/{number}-index.htm"
SEC_REPORTS_URL = "https://www.sec.gov/files/dera/financial-statement-data-sets/{year}q{quarter}.zip"
MAX_BYTES = 250_000_000
AGENT = "research-data-client/1.0"                # says nothing about you or this project
SEC_CONTACT = "SEC_CONTACT_EMAIL"                 # environment variable, sent to sec.gov only


class SourceUnavailable(RuntimeError):
    """The source did not answer properly. Desks treat its facts as unknown."""


class Web:
    """Plain downloads over https, politely rate limited."""

    def __init__(self, per_minute: float = 300, opener: Callable | None = None, tries: int = 3,
                 agent: str = AGENT):
        self._limit, self._open, self._tries = RateLimit(per_minute), opener or _default_opener(), tries
        self._agent = agent

    def fetch(self, url: str) -> bytes:
        if not url.startswith("https://"):
            raise ValueError("https only")
        problem = "no answer"
        for attempt in range(self._tries):
            self._limit.wait()
            try:
                with self._open(urllib.request.Request(url, headers={"User-Agent": self._agent}), timeout=60) as r:
                    data = r.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise SourceUnavailable(f"{url}: larger than expected")
                return data
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    raise SourceUnavailable(f"{url}: not found") from None
                problem = f"HTTP {e.code}"
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                problem = type(e).__name__
            _time.sleep(2 ** attempt)
        raise SourceUnavailable(f"{url}: {problem}")


def sec_web(per_minute: float = 480, opener: Callable | None = None) -> Web:
    """The SEC allows 600 requests a minute, but only from programs that name a contact."""
    contact = os.environ.get(SEC_CONTACT, "").strip()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", contact):
        raise SourceUnavailable(f"the SEC wants a contact address; put one you are happy to give them in {SEC_CONTACT}")
    return Web(per_minute, opener, agent=f"{AGENT} {contact}")


# ---- reading the files -------------------------------------------------------------
def parse_vix(text: str) -> list[list]:
    """[[date, close], ...] oldest first."""
    rows = []
    for r in csv.DictReader(io.StringIO(text)):
        m, d, y = r["DATE"].split("/")
        rows.append([f"{y}-{m}-{d}", float(r["CLOSE"])])
    if len(rows) < 1000 or rows != sorted(rows) or not all(5 < c < 200 for _, c in rows):
        raise SourceUnavailable("the VIX file does not look right")
    return rows


def parse_short_volume(text: str) -> dict[str, float]:
    """symbol -> share of off-exchange volume that was sold short."""
    out = {}
    for line in text.splitlines()[1:]:
        parts = line.split("|")
        if len(parts) >= 5 and float(parts[4] or 0) >= 10_000:
            out[parts[1].replace("/", ".")] = round(float(parts[2]) / float(parts[4]), 4)
    return out


def parse_funds(text: str) -> list[str]:
    """Everything that is not a company: funds, exchange-traded notes and test symbols."""
    rows = csv.DictReader(io.StringIO(text), delimiter="|")
    return sorted({r["Symbol"] for r in rows if r.get("ETF") == "Y" or r.get("Test Issue") == "Y"
                   or re.search(r"\bETNs?\b|Exchange[- ]Traded Note", r.get("Security Name") or "")})


def parse_companies(text: str) -> list[str]:
    """Every listed company: ordinary tickers in the directory that are not funds."""
    funds = set(parse_funds(text))
    rows = csv.DictReader(io.StringIO(text), delimiter="|")
    return sorted({r["Symbol"] for r in rows if re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?", r["Symbol"] or "")} - funds)


_FILING = re.compile(r"^8-K(?:/A)?\s+.*?\s(\d{1,10})\s+(\d{4}-?\d{2}-?\d{2})\s+edgar/data/\d+/([\d-]{20})\.txt", re.M)


def parse_filing_index(text: str) -> list[tuple[int, str, str]]:
    """[(company number, date filed, filing number)] for every 8-K in a quarterly index."""
    out = []
    for cik, day, number in _FILING.findall(text):
        day = day.replace("-", "")
        out.append((int(cik), f"{day[:4]}-{day[4:6]}-{day[6:]}", number))
    return out


def parse_report_names(text: str) -> dict[str, int]:
    """ticker -> company number, from how companies name their reports (sivb-20221231.htm).
    Unlike the SEC's ticker list, this also covers companies that no longer exist."""
    out = {}
    for row in sorted(csv.DictReader(io.StringIO(text), delimiter="\t", quoting=csv.QUOTE_NONE),
                      key=lambda r: r["filed"]):
        name = re.match(r"([a-z]{1,5})-\d{8}", row["instance"] or "")
        if name:
            out[name[1].upper()] = int(row["cik"])
    return out


def parse_filing_page(html: str) -> tuple[str, list[str]]:
    """(New York time accepted, item numbers) from a filing's cover page."""
    when = re.search(r"Accepted</div>\s*<div class=\"info\">(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", html)
    if not when:
        raise SourceUnavailable("the filing page has no acceptance time")
    return when[1], sorted(set(re.findall(r"Item (\d\.\d\d)", html)))


# ---- handing out facts, day by day ---------------------------------------------------
class OutsideFacts:
    """Call it with a day; get only what was public before that day's open."""

    def __init__(self, store: Store, days: list[str], lookback: int = 14):
        self.store, self.days, self.lookback = store, days, lookback
        self.index = {d: i for i, d in enumerate(days)}
        self.vix = store.load("outside/vix") if store.has("outside/vix") else None
        self.filings = store.load("outside/filings") if store.has("outside/filings") else None
        self._short: dict[str, dict[str, float] | None] = {}

    def _short_day(self, day: str) -> dict[str, float] | None:
        if day not in self._short:
            name = f"outside/short/{day}"
            self._short[day] = self.store.load(name) if self.store.has(name) else None
            for old in list(self._short)[:-self.lookback - 5]:
                del self._short[old]
        return self._short[day]

    def __call__(self, day: str) -> dict:
        out, i = {}, self.index[day]
        if self.vix:
            k = bisect_left(self.vix, [day])                 # strictly before today
            if k >= 252 and self.vix[k - 1][0] >= self.days[i - 1]:
                out["vix"] = {"close": self.vix[k - 1][1], "median": median(c for _, c in self.vix[k - 252:k])}
        if i > self.lookback:
            past = [self._short_day(d) for d in self.days[i - self.lookback:i]]
            if all(past):
                usual = defaultdict(list)
                for shares in past:
                    for sym, share in shares.items():
                        usual[sym].append(share)
                out["short_share"] = {s: share - fmean(usual[s]) for s, share in past[-1].items()
                                      if len(usual[s]) >= self.lookback // 2}
        if self.filings is not None and i:
            since, until = f"{self.days[i - 1]} 16:00:00", f"{day} 09:30:00"
            out["filings"] = {sym: [",".join(items) or "8-K" for when, items in rows if since <= when < until]
                              for sym, rows in self.filings.items()}
        return out


# ---- downloading ---------------------------------------------------------------------
def download_vix(web: Web, store: Store) -> None:
    store.save("outside/vix", parse_vix(web.fetch(VIX_URL).decode()))


def download_funds(web: Web, store: Store) -> None:
    funds = parse_funds(web.fetch(FUNDS_URL).decode(errors="replace"))
    if len(funds) < 1000:
        raise SourceUnavailable("the Nasdaq directory does not look right")
    store.save("funds", funds)


def download_filings(web: Web, store: Store, wanted: dict[str, list[str]], days: list[str],
                     workers: int = 6) -> None:
    """Exact time and content of the 8-Ks filed around each day a stock was in play.
    `wanted`: day -> symbols. Adds to what is already stored."""
    today = {row["ticker"].replace("-", "."): int(row["cik_str"])
             for row in json.loads(web.fetch(SEC_TICKERS_URL)).values()}
    then: dict[str, dict[str, int]] = {}                     # year -> tickers as used that year
    for year in sorted({d[:4] for d in wanted}):
        then[year] = {}
        for quarter in (1, 2, 3, 4):
            try:
                packed = zipfile.ZipFile(io.BytesIO(web.fetch(SEC_REPORTS_URL.format(year=year, quarter=quarter))))
                then[year].update(parse_report_names(packed.read("sub.txt").decode("latin-1")))
            except SourceUnavailable:
                pass                                         # a quarter that is not published yet
    index = {d: i for i, d in enumerate(days)}
    needed: dict[int, set[str]] = defaultdict(set)           # company -> dates of interest
    companies: dict[str, set[int]] = defaultdict(set)        # a ticker can change hands
    for day, names in wanted.items():
        for sym in names:
            if cik := then[day[:4]].get(sym) or today.get(sym):
                needed[cik] |= {day, days[index[day] - 1]}
                companies[sym].add(cik)
    todo: dict[int, set[str]] = defaultdict(set)
    for year, quarter in sorted({(int(d[:4]), (int(d[5:7]) + 2) // 3) for ds in needed.values() for d in ds}):
        text = gzip.decompress(web.fetch(SEC_INDEX_URL.format(year=year, quarter=quarter)))
        for cik, filed, number in parse_filing_index(text.decode("latin-1")):
            # Weekend filings carry the next business day's date, evening ones sometimes, too
            if filed in needed.get(cik, ()):
                todo[cik].add(number)
    known = store.load("outside/filing_pages") if store.has("outside/filing_pages") else {}

    def page(job: tuple[int, str]) -> None:
        cik, number = job
        if number not in known:
            html = web.fetch(SEC_FILING_URL.format(cik=cik, flat=number.replace("-", ""), number=number))
            known[number] = parse_filing_page(html.decode(errors="replace"))
    try:
        with ThreadPoolExecutor(workers) as pool:
            list(pool.map(page, [(cik, n) for cik, ns in todo.items() for n in sorted(ns)]))
    finally:
        store.save("outside/filing_pages", known)            # keep progress if interrupted
    store.save("outside/filings", {sym: sorted(known[n] for cik in ciks for n in todo.get(cik, ()))
                                   for sym, ciks in companies.items()})


def download_short_volume(web: Web, store: Store, days: Iterable[str], workers: int = 6) -> list[str]:
    """Returns the days FINRA had nothing for."""
    def one(day: str) -> str | None:
        name = f"outside/short/{day}"
        if store.has(name):
            return None
        try:
            store.save(name, parse_short_volume(web.fetch(SHORT_URL.format(day=day.replace("-", ""))).decode()))
        except SourceUnavailable:
            return day
        return None
    (store.root / "outside" / "short").mkdir(parents=True, exist_ok=True)
    todo = [d for d in days if not store.has(f"outside/short/{d}")]
    if todo and all(one(d) for d in todo[:3]):              # do not hammer a source that is down
        raise SourceUnavailable("FINRA has no files for these days")
    with ThreadPoolExecutor(workers) as pool:
        return [d for d in pool.map(one, todo[3:]) if d]


def download_all(store: Store, days: list[str], wanted: dict[str, list[str]], report: Callable[[str], None]) -> None:
    """Every outside source for these days. One that is down is reported and skipped: its
    facts stay unknown, and a team that needs them will not trade."""
    jobs = {"VIX (Cboe)": lambda: download_vix(Web(), store),
            "short selling (FINRA)": lambda: download_short_volume(Web(), store, days),
            "company filings (SEC)": lambda: download_filings(sec_web(), store, wanted, days)}
    for name, job in jobs.items():
        try:
            job()
            report(f"  {name}: done")
        except SourceUnavailable as e:
            report(f"  {name}: skipped, {e}")
