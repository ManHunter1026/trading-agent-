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
import json
import os
import time as _time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from ..models import Bar

DATA_URL = "https://data.alpaca.markets/v2/stocks/bars"
NY = ZoneInfo("America/New_York")
REGULAR_OPEN, REGULAR_CLOSE, EARLY_CLOSE = time(9, 30), time(16, 0), time(13, 0)
CSV_HEADER = ["symbol", "timestamp", "open", "high", "low", "close", "volume"]


class AlpacaError(RuntimeError):
    pass


def session_close(day: date) -> time:
    """Regular-session close in New York time, from the NYSE's standing 13:00 rules:
    July 3, the day after Thanksgiving, and Christmas Eve. On a Friday, July 3 and
    Dec 24 are the observed holiday (market shut), so only Mon-Thu are half days.
    One-off unscheduled early closes are not covered."""
    md = (day.month, day.day)
    if md in ((7, 3), (12, 24)) and day.weekday() <= 3:
        return EARLY_CLOSE
    # Thanksgiving is the 4th Thursday (22nd-28th), so the Friday after is the 23rd-29th.
    if day.month == 11 and day.weekday() == 4 and 23 <= day.day <= 29:
        return EARLY_CLOSE
    return REGULAR_CLOSE


def to_session_bar(symbol: str, raw: dict) -> Bar | None:
    """Alpaca bar (UTC) -> Bar in naive New York time; None outside regular hours."""
    ts = datetime.fromisoformat(raw["t"].replace("Z", "+00:00")).astimezone(NY)
    if not (REGULAR_OPEN <= ts.time() < session_close(ts.date())):
        return None
    return Bar(symbol, ts.replace(tzinfo=None), float(raw["o"]), float(raw["h"]),
               float(raw["l"]), float(raw["c"]), float(raw["v"]))


class AlpacaClient:
    def __init__(self, key_id: str | None = None, secret: str | None = None,
                 base_url: str = DATA_URL, opener=None, max_retries: int = 5):
        self.key_id = key_id if key_id is not None else os.environ.get("APCA_API_KEY_ID")
        self.secret = secret if secret is not None else os.environ.get("APCA_API_SECRET_KEY")
        self.base_url = base_url
        self._open = opener or urllib.request.urlopen
        self.max_retries = max_retries

    def _get(self, params: dict) -> dict:
        url = f"{self.base_url}?{urllib.parse.urlencode(params)}"
        headers = {"Accept": "application/json"}
        if self.key_id:
            headers["APCA-API-KEY-ID"] = self.key_id
        if self.secret:
            headers["APCA-API-SECRET-KEY"] = self.secret
        for attempt in range(self.max_retries):
            try:
                with self._open(urllib.request.Request(url, headers=headers), timeout=60) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="replace")[:300]
                if e.code == 429 or e.code >= 500:          # rate limited / server hiccup
                    _time.sleep(min(2 ** attempt, 30))
                    continue
                if e.code in (401, 403):
                    raise AlpacaError(
                        f"Alpaca refused the request ({e.code}): check the API key ID and "
                        f"secret, and that your plan allows this feed. {body}") from e
                raise AlpacaError(f"Alpaca HTTP {e.code}: {body}") from e
        raise AlpacaError(f"gave up after {self.max_retries} retries (rate limit or server errors)")

    def iter_bars(self, symbols: list[str], start: date, end: date,
                  feed: str = "sip", adjustment: str = "all") -> Iterator[Bar]:
        """1-minute regular-session bars for [start, end], following pagination.
        adjustment="all" adjusts for splits and dividends."""
        params = {
            "symbols": ",".join(symbols),
            "timeframe": "1Min",
            "start": datetime.combine(start, time(0), timezone.utc).isoformat().replace("+00:00", "Z"),
            "end": datetime.combine(end + timedelta(days=1), time(0), timezone.utc)
                           .isoformat().replace("+00:00", "Z"),
            "limit": 10_000,
            "adjustment": adjustment,
            "feed": feed,
            "sort": "asc",
        }
        while True:
            page = self._get(params)
            for sym, bars in (page.get("bars") or {}).items():
                for raw in bars:
                    bar = to_session_bar(sym, raw)
                    if bar is not None:
                        yield bar
            token = page.get("next_page_token")
            if not token:
                return
            params["page_token"] = token


def download_csv(client: AlpacaClient, symbols: list[str], start: date, end: date,
                 out: str | Path, feed: str = "sip", progress=None) -> int:
    """Fetch bars and write them to `out` (CSVFeed format). Returns rows written.
    Fetches one month at a time so a failure loses at most a month of work."""
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".part")
    rows = 0
    with tmp.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(CSV_HEADER)
        chunk_start = start
        while chunk_start <= end:
            nxt = (chunk_start.replace(day=1) + timedelta(days=32)).replace(day=1)
            chunk_end = min(end, nxt - timedelta(days=1))
            bars = sorted(client.iter_bars(symbols, chunk_start, chunk_end, feed),
                          key=lambda b: (b.ts, b.symbol))
            for b in bars:
                w.writerow([b.symbol, b.ts.isoformat(), b.open, b.high, b.low, b.close, b.volume])
            rows += len(bars)
            if progress:
                progress(chunk_start, chunk_end, len(bars))
            chunk_start = chunk_end + timedelta(days=1)
    tmp.replace(out)
    return rows
