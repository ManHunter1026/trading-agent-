"""Historical intraday bars from Alpaca's market-data API (v2).

Downloads are written to a CSV in the same format CSVFeed reads, so a dataset
is fetched once and every backtest after that replays the identical file
(repeatable results, no API calls, no rate limits).

Auth: Alpaca expects two headers, APCA-API-KEY-ID and APCA-API-SECRET-KEY.
They are read from the environment variables of the same name
(APCA_API_KEY_ID / APCA_API_SECRET_KEY). Any header that is not set is simply
not sent, which lets a proxy that injects stored credentials supply it instead.

Feeds: "sip" is the consolidated tape (all US exchanges). Alpaca's free plan
allows historical SIP bars except the most recent 15 minutes. "iex" is a
single exchange - a small slice of volume - and is a fallback only.
"""
from __future__ import annotations

import csv
import http.client
import json
import os
import threading
import time as _time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Iterator
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from ..models import Bar
from ..security import make_private, private_dir, redact, sha256_file
from .validation import bar_problem

DATA_URL = "https://data.alpaca.markets/v2/stocks/bars"
NY = ZoneInfo("America/New_York")
REGULAR_OPEN, REGULAR_CLOSE, EARLY_CLOSE = time(9, 30), time(16, 0), time(13, 0)
CSV_HEADER = ["symbol", "timestamp", "open", "high", "low", "close", "volume"]
ALLOWED_HOSTS = {"data.alpaca.markets"}
OFFICIAL = {"o": "OQ", "c": "6M"}      # letters on the prints that set the official opening and closing price
MAX_RESPONSE_BYTES = 50 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would re-send our API-key headers to wherever a redirect points.
    Alpaca's data API never redirects, so treat any redirect as an error."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _default_opener():
    return urllib.request.build_opener(_NoRedirect).open


class AlpacaError(RuntimeError):
    pass


def session_close(day: date) -> time:
    """Regular-session close in New York time. NYSE/Nasdaq shut at 13:00 on the day
    after Thanksgiving, and on July 3 and December 24 when those fall Monday-Thursday
    (on a Friday they are the observed holiday, so there is no session at all).
    Follows the schedule used since 2013; one-off closures are not covered."""
    thanksgiving_friday = day.month == 11 and day.weekday() == 4 and 23 <= day.day <= 29
    holiday_eve = (day.month, day.day) in {(7, 3), (12, 24)} and day.weekday() <= 3
    return EARLY_CLOSE if thanksgiving_friday or holiday_eve else REGULAR_CLOSE


def to_daily_bar(symbol: str, raw: dict) -> Bar:
    """Alpaca daily bar (stamped midnight New York) -> Bar stamped at that day's open."""
    day = datetime.fromisoformat(raw["t"].replace("Z", "+00:00")).astimezone(NY).date()
    return Bar(symbol, datetime.combine(day, REGULAR_OPEN), float(raw["o"]), float(raw["h"]),
               float(raw["l"]), float(raw["c"]), float(raw["v"]))


def to_session_bar(symbol: str, raw: dict) -> Bar | None:
    """Alpaca bar (UTC) -> Bar in naive New York time; None outside regular hours."""
    ts = datetime.fromisoformat(raw["t"].replace("Z", "+00:00")).astimezone(NY)
    if not (REGULAR_OPEN <= ts.time() < session_close(ts.date())):
        return None
    return Bar(symbol, ts.replace(tzinfo=None), float(raw["o"]), float(raw["h"]),
               float(raw["l"]), float(raw["c"]), float(raw["v"]))


class RateLimit:
    """Spaces requests evenly across threads (Alpaca's free plan allows 200 a minute)."""

    def __init__(self, per_minute: float):
        self._gap, self._next, self._lock = 60 / per_minute, 0.0, threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = _time.monotonic()
            due = max(self._next, now)
            self._next = due + self._gap
        if due > now:
            _time.sleep(due - now)


class AlpacaClient:
    def __init__(self, key_id: str | None = None, secret: str | None = None,
                 base_url: str = DATA_URL, opener=None, max_retries: int = 5,
                 limit: RateLimit | None = None):
        self.key_id = key_id if key_id is not None else os.environ.get("APCA_API_KEY_ID")
        self.secret = secret if secret is not None else os.environ.get("APCA_API_SECRET_KEY")
        parsed = urllib.parse.urlparse(base_url)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
            raise ValueError(f"refusing to send Alpaca keys to {parsed.scheme}://{parsed.hostname}; "
                             f"allowed: https:// {sorted(ALLOWED_HOSTS)}")
        self.base_url = base_url
        self._open = opener or _default_opener()
        self.max_retries = max_retries
        self.limit = limit
        self.rejected_bars = 0

    def __repr__(self) -> str:          # never show keys in logs or tracebacks
        return f"AlpacaClient(base_url={self.base_url!r}, key_id={'set' if self.key_id else 'unset'})"

    def get(self, path: str, params: dict) -> dict:
        """Any other data endpoint, e.g. "v1/corporate-actions"."""
        return self._get(params, f"https://{urllib.parse.urlparse(self.base_url).hostname}/{path}")

    def _get(self, params: dict, url: str | None = None) -> dict:
        url = f"{url or self.base_url}?{urllib.parse.urlencode(params)}"
        headers = {"Accept": "application/json", "Accept-Encoding": "gzip"}
        if self.key_id:
            headers["APCA-API-KEY-ID"] = self.key_id
        if self.secret:
            headers["APCA-API-SECRET-KEY"] = self.secret
        for attempt in range(self.max_retries):
            if self.limit:
                self.limit.wait()
            try:
                with self._open(urllib.request.Request(url, headers=headers), timeout=60) as r:
                    raw = r.read(MAX_RESPONSE_BYTES + 1)
                if raw[:2] == b"\x1f\x8b":        # gzip; the size limit applies unpacked too
                    raw = zlib.decompressobj(31).decompress(raw, MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise AlpacaError("response larger than the safety limit; refusing it")
                try:
                    page = json.loads(raw)
                except ValueError as e:
                    raise AlpacaError("Alpaca returned something that is not JSON") from e
                if not isinstance(page, dict) or not isinstance(page.get("bars") or {}, dict):
                    raise AlpacaError("unexpected response shape from Alpaca")
                return page
            except urllib.error.HTTPError as e:
                body = redact(e.read().decode(errors="replace")[:300], (self.key_id, self.secret))
                if 300 <= e.code < 400:
                    raise AlpacaError(f"Alpaca answered with a redirect ({e.code}); not following it "
                                      "so the API keys are not sent elsewhere") from e
                if e.code == 429 or e.code >= 500:          # rate limited / server hiccup
                    _time.sleep(min(2 ** attempt, 30))
                    continue
                if e.code in (401, 403):
                    raise AlpacaError(
                        f"Alpaca refused the request ({e.code}): check the API key ID and "
                        f"secret, and that your plan allows this feed. {body}") from e
                raise AlpacaError(f"Alpaca HTTP {e.code}: {body}") from e
            except (urllib.error.URLError, http.client.HTTPException, zlib.error,
                    TimeoutError, ConnectionError):       # connection dropped or cut off mid-reply
                _time.sleep(min(2 ** attempt, 30))
        raise AlpacaError(f"gave up after {self.max_retries} retries (rate limit or server errors)")

    def closing_prices(self, symbols: list[str], start: date, end: date) -> dict[tuple[date, str], float]:
        """Official closing-auction prices, as traded that day (never adjusted). Use these for the close:
        the daily bar is wrong on some days (SPY on 2020-03-12 shows 255.24, the auction was 248.11)."""
        return self.auctions(symbols, start, end)["c"]

    def auctions(self, symbols: list[str], start: date, end: date, codes: dict[str, str] | None = None,
                 asof: date | None = None) -> dict[str, dict[tuple[date, str], float]]:
        """Auction prices as traded that day: {"o": opening, "c": closing}, each {(day, symbol): price}.
        `codes` keeps only prints marked with one of these letters, e.g. OFFICIAL. `asof`: the day the
        symbols are from, so that a company is still found after it changes its ticker."""
        return {kind: {key: price for key, (_, price) in found.items()}
                for kind, found in self.auction_prints(symbols, start, end, codes, asof).items()}

    def auction_prints(self, symbols: list[str], start: date, end: date, codes: dict[str, str] | None = None,
                       asof: date | None = None) -> dict[str, dict[tuple[date, str], tuple[float, float]]]:
        """The same as (shares, price)."""
        params = {"symbols": ",".join(symbols), "start": start.isoformat(), "end": end.isoformat(),
                  "limit": 10_000, "feed": "sip"}
        if asof:
            params["asof"] = asof.isoformat()
        wanted = set(symbols)
        best: dict[str, dict[tuple[date, str], tuple[float, float]]] = {"o": {}, "c": {}}
        while True:
            page = self.get("v2/stocks/auctions", params)
            try:
                for sym, days in (page.get("auctions") or {}).items():
                    for day in days:
                        for kind, found in best.items():
                            for print_ in day.get(kind) or []:     # several exchanges; the biggest is the official one
                                size, price = float(print_["s"]), float(print_["p"])
                                key = (date.fromisoformat(day["d"]), sym)
                                if (sym in wanted and price > 0 and size > found.get(key, (0.0, 0.0))[0]
                                        and (codes is None or (print_.get("c") or "-") in codes[kind])):
                                    found[key] = (size, price)
            except (AttributeError, KeyError, TypeError, ValueError) as e:
                raise AlpacaError("malformed auction prices from Alpaca") from e
            if not page.get("next_page_token"):
                return best
            params["page_token"] = page["next_page_token"]

    def window(self, symbols: list[str], day: date, start: time, end: time) -> dict[str, list[Bar]]:
        """5-minute bars that begin between two New York times of one day, also before and after hours."""
        utc = [datetime.combine(day, t, NY).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") for t in (start, end)]
        params = {"symbols": ",".join(symbols), "timeframe": "5Min", "start": utc[0], "end": utc[1], "limit": 10_000,
                  "adjustment": "raw", "feed": "sip", "sort": "asc"}
        wanted, out = set(symbols), {}
        while True:
            page = self._get(params)
            for sym, bars in (page.get("bars") or {}).items():
                for raw in bars if sym in wanted else ():
                    try:
                        ts = datetime.fromisoformat(raw["t"].replace("Z", "+00:00")).astimezone(NY).replace(tzinfo=None)
                        bar = Bar(sym, ts, *(float(raw[k]) for k in "ohlcv"))
                    except (KeyError, TypeError, ValueError) as e:
                        raise AlpacaError(f"malformed bar from Alpaca for {sym}") from e
                    if bar_problem(bar) is None:
                        out.setdefault(sym, []).append(bar)
            if not page.get("next_page_token"):
                return out
            params["page_token"] = page["next_page_token"]

    def iter_bars(self, symbols: list[str], start: date, end: date,
                  feed: str = "sip", adjustment: str = "all",
                  timeframe: str = "1Min", asof: date | None = None) -> Iterator[Bar]:
        """Regular-session bars (1Min or 1Day) for [start, end], following pagination.
        adjustment="all" adjusts for splits and dividends."""
        params = {
            "symbols": ",".join(symbols),
            "timeframe": timeframe,
            "start": datetime.combine(start, time(0), timezone.utc).isoformat().replace("+00:00", "Z"),
            "end": datetime.combine(end + timedelta(days=1), time(0), timezone.utc)
                           .isoformat().replace("+00:00", "Z"),
            "limit": 10_000,
            "adjustment": adjustment,
            "feed": feed,
            "sort": "asc",
        }
        if asof:
            params["asof"] = asof.isoformat()
        convert = to_daily_bar if timeframe == "1Day" else to_session_bar
        while True:
            page = self._get(params)
            for sym, bars in (page.get("bars") or {}).items():
                if sym not in symbols:
                    raise AlpacaError(f"Alpaca returned a symbol that was not requested: {sym[:12]!r}")
                for raw in bars:
                    try:
                        bar = convert(sym, raw)
                    except (KeyError, TypeError, ValueError) as e:
                        raise AlpacaError(f"malformed bar from Alpaca for {sym}") from e
                    if bar is not None and bar_problem(bar) is None:
                        yield bar
                    elif bar is not None:
                        self.rejected_bars += 1
            token = page.get("next_page_token")
            if not token:
                return
            params["page_token"] = token


def download_csv(client: AlpacaClient, symbols: list[str], start: date, end: date,
                 out: str | Path, feed: str = "sip", progress=None,
                 timeframe: str = "1Min", asof: date | None = None,
                 last_session: dict[str, date] | None = None) -> int:
    """Fetch bars and write them to `out` (CSVFeed format). Returns rows written.
    Fetches one month (daily bars: one year) at a time so a failure loses at most a month of work."""
    out = Path(out)
    if not out.parent.exists():          # only lock down a folder we create ourselves
        private_dir(out.parent)
    tmp = out.with_suffix(out.suffix + ".part")
    rows = 0
    with tmp.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(CSV_HEADER)
        chunk_start = start
        while chunk_start <= end:
            nxt = (date(chunk_start.year + 1, 1, 1) if timeframe == "1Day" else
                   (chunk_start.replace(day=1) + timedelta(days=32)).replace(day=1))
            chunk_end = min(end, nxt - timedelta(days=1))
            bars = sorted(client.iter_bars(symbols, chunk_start, chunk_end, feed,
                                           timeframe=timeframe, asof=asof),
                          key=lambda b: (b.ts, b.symbol))
            if last_session:                 # the ticker may since belong to someone else
                bars = [b for b in bars if b.ts.date() <= last_session.get(b.symbol, date.max)]
            for b in bars:
                w.writerow([b.symbol, b.ts.isoformat(), b.open, b.high, b.low, b.close, b.volume])
            rows += len(bars)
            if progress:
                progress(chunk_start, chunk_end, len(bars))
            chunk_start = chunk_end + timedelta(days=1)
    make_private(tmp)
    tmp.replace(out)
    manifest = {
        "source": "alpaca", "feed": feed, "symbols": symbols, "timeframe": timeframe,
        "asof": asof.isoformat() if asof else None,
        "start": start.isoformat(), "end": end.isoformat(), "rows": rows,
        "rejected_bars": client.rejected_bars,
        "sha256": sha256_file(out),
        "downloaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    manifest_path = manifest_path_for(out)
    manifest_path.write_text(json.dumps(manifest, indent=2))
    make_private(manifest_path)
    return rows


def manifest_path_for(csv_path: str | Path) -> Path:
    p = Path(csv_path)
    return p.with_name(p.name + ".manifest.json")
