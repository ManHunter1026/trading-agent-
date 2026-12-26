import io
import json
import urllib.error
import urllib.parse
from datetime import date, datetime, time

import pytest

from tradingfirm.config import FirmConfig
from tradingfirm.data import CSVFeed
from tradingfirm.data.alpaca import AlpacaClient, AlpacaError, download_csv, session_close
from tradingfirm.firm import TradingFirm


class FakeAlpaca:
    """Stands in for urllib.request.urlopen; serves pages of bars."""

    def __init__(self, pages):
        self.pages = list(pages)
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        page = self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return io.BytesIO(json.dumps(page).encode())


def raw(t, price):
    return {"t": t, "o": price, "h": price + 0.1, "l": price - 0.1, "c": price, "v": 500}


def test_converts_utc_to_new_york_drops_extended_hours_and_paginates():
    fake = FakeAlpaca([
        {"bars": {"AAPL": [raw("2025-01-02T14:29:00Z", 1),     # 09:29 ET pre-market
                           raw("2025-01-02T14:30:00Z", 2)]},   # 09:30 ET open
         "next_page_token": "abc"},
        {"bars": {"AAPL": [raw("2025-01-02T20:59:00Z", 3),     # 15:59 ET
                           raw("2025-01-02T21:00:00Z", 4)]},   # 16:00 ET after hours
         "next_page_token": None},
    ])
    client = AlpacaClient("id", "secret", opener=fake)
    bars = list(client.iter_bars(["AAPL"], date(2025, 1, 2), date(2025, 1, 2)))
    assert [(b.ts, b.close) for b in bars] == [
        (datetime(2025, 1, 2, 9, 30), 2.0), (datetime(2025, 1, 2, 15, 59), 3.0)]

    first, second = fake.requests
    assert first.get_header("Apca-api-key-id") == "id"
    assert first.get_header("Apca-api-secret-key") == "secret"
    q = urllib.parse.parse_qs(urllib.parse.urlparse(second.full_url).query)
    assert q["page_token"] == ["abc"] and q["feed"] == ["sip"] and q["timeframe"] == ["1Min"]


def test_daylight_saving_time_is_handled():
    fake = FakeAlpaca([{"bars": {"X": [raw("2025-07-01T13:30:00Z", 5)]}}])   # EDT: 09:30
    bars = list(AlpacaClient("i", "s", opener=fake).iter_bars(["X"], date(2025, 7, 1), date(2025, 7, 1)))
    assert bars[0].ts == datetime(2025, 7, 1, 9, 30)


@pytest.mark.parametrize("day, close", [
    (date(2026, 11, 27), time(13)),    # day after Thanksgiving
    (date(2024, 11, 29), time(13)),    # ... latest possible date
    (date(2029, 11, 23), time(13)),    # ... earliest possible date
    (date(2026, 11, 20), time(16)),    # ordinary November Friday
    (date(2024, 11, 22), time(16)),    # Friday before Thanksgiving week
    (date(2026, 12, 24), time(13)),    # Christmas Eve, Thursday
    (date(2025, 7, 3), time(13)),      # July 3, Thursday
    (date(2026, 7, 2), time(16)),      # July 3 2026 is the observed holiday; July 2 is full
    (date(2026, 12, 23), time(16)),
])
def test_session_close(day, close):
    assert session_close(day) == close


def test_early_close_drops_after_hours_bars():
    fake = FakeAlpaca([{"bars": {"X": [raw("2026-11-27T17:59:00Z", 1),       # 12:59 ET
                                       raw("2026-11-27T18:00:00Z", 2)]}}])   # 13:00 ET, closed
    bars = list(AlpacaClient("i", "s", opener=fake).iter_bars(["X"], date(2026, 11, 27), date(2026, 11, 27)))
    assert [b.ts for b in bars] == [datetime(2026, 11, 27, 12, 59)]


def test_missing_keys_are_not_sent(monkeypatch):
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    fake = FakeAlpaca([{"bars": {}}])
    list(AlpacaClient(opener=fake).iter_bars(["X"], date(2025, 1, 2), date(2025, 1, 2)))
    assert not fake.requests[0].has_header("Apca-api-key-id")


def test_auth_failure_is_a_clear_error():
    err = urllib.error.HTTPError("u", 403, "Forbidden", {}, io.BytesIO(b'{"message":"forbidden"}'))
    with pytest.raises(AlpacaError, match="403"):
        list(AlpacaClient("i", "s", opener=FakeAlpaca([err])).iter_bars(
            ["X"], date(2025, 1, 2), date(2025, 1, 2)))


def test_rate_limit_is_retried(monkeypatch):
    monkeypatch.setattr("tradingfirm.data.alpaca._time.sleep", lambda s: None)
    err = urllib.error.HTTPError("u", 429, "Too Many", {}, io.BytesIO(b""))
    fake = FakeAlpaca([err, {"bars": {"X": [raw("2025-01-02T14:30:00Z", 9)]}}])
    bars = list(AlpacaClient("i", "s", opener=fake).iter_bars(["X"], date(2025, 1, 2), date(2025, 1, 2)))
    assert len(bars) == 1


def test_download_then_replay_through_the_firm(tmp_path):
    def day_bars(day):
        # 2 symbols x 120 minutes from 09:30 ET (14:30 UTC in January); MSFT skips odd minutes
        bars = {"AAPL": [], "MSFT": []}
        for m in range(120):
            h, mm = divmod(14 * 60 + 30 + m, 60)
            t = f"{day}T{h:02d}:{mm:02d}:00Z"
            bars["AAPL"].append(raw(t, 100 + (m % 7) * 0.05))
            if m % 2 == 0:
                bars["MSFT"].append(raw(t, 200 - (m % 5) * 0.1))
        return {"bars": bars}

    # download_csv fetches month by month: Jan then Feb
    fake = FakeAlpaca([day_bars("2025-01-02"), day_bars("2025-02-03")])
    out = tmp_path / "bars.csv"
    rows = download_csv(AlpacaClient("i", "s", opener=fake), ["AAPL", "MSFT"],
                        date(2025, 1, 1), date(2025, 2, 28), out)
    assert rows == 2 * (120 + 60)

    sessions = list(CSVFeed(out))
    assert [d for d, _ in sessions] == [date(2025, 1, 2), date(2025, 2, 3)]
    assert len(sessions[0][1]) == 120 and len(sessions[0][1][1]) == 1   # MSFT gap handled

    assert [d for d, _ in CSVFeed(out, start=date(2025, 2, 1))] == [date(2025, 2, 3)]

    firm = TradingFirm(FirmConfig())
    m = firm.run(CSVFeed(out))
    assert m["trading_days"] == 2 and not firm.broker.positions
