"""The stocks-in-play team: no peeking at the future, honest fills, and safe behaviour."""
import gzip
import io
import json
import zipfile
from datetime import date, timedelta

import pytest

from tradingfirm.config import FirmConfig, InPlayConfig
from tradingfirm.data.alpaca import RateLimit
from tradingfirm.inplay.desks import MARKET, Morning
from tradingfirm.inplay.firm import InPlayFirm
from tradingfirm.inplay.market_data import DailyBook, Store
from tradingfirm.inplay.outside_data import (OutsideFacts, SourceUnavailable, download_filings, parse_filing_page,
                                             parse_funds, parse_short_volume, parse_vix)
from tradingfirm.inplay.scout import Scout, wanted_openings


def weekdays(n, start=date(2022, 1, 3)):
    days, d = [], start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d += timedelta(days=1)
    return days


DAYS = weekdays(40)
TODAY = DAYS[30]


@pytest.fixture
def market(tmp_path):
    """Three quiet stocks and SPY: $100, a $2 daily range, 2M shares, 50k in the first 5 minutes."""
    store = Store(tmp_path / "data")
    names = [MARKET, "AAA", "BBB", "CCC"]
    store.save("daily/2022", {s: [[d, 100, 101, 99, 100, 2_000_000] for d in DAYS] for s in names})
    store.save("splits/2022", {"splits": {}, "renamed": []})
    for d in DAYS:
        store.save(f"openings/{d}", {s: [100, 100.5, 99.8, 100.4, 50_000] for s in names})
    return store


def scout_for(store, funds=(), **cfg):
    c = InPlayConfig(**cfg)
    return Scout(DailyBook(store, [2022], c), store, c, set(funds))


def change(store, name, edit):
    data = store.load(name)
    edit(data)
    store.save(name, data)


def busy(sym, factor=5, day=TODAY):
    return lambda store: change(store, f"openings/{day}",
                                lambda o: o[sym].__setitem__(4, 50_000 * factor))


# ---- finding the stocks -----------------------------------------------------------
def test_scout_ranks_by_unusual_opening_volume(market):
    busy("BBB", 5)(market)
    busy("CCC", 3)(market)
    ranked = scout_for(market).rank(TODAY)
    assert [(c.symbol, round(c.relative_volume, 2)) for c in ranked[:2]] == [("BBB", 5.0), ("CCC", 3.0)]


def test_scout_cannot_see_today_or_later(market):
    before = scout_for(market).rank(TODAY)

    def rewrite(daily):
        for rows in daily.values():
            for r in rows:
                if r[0] >= TODAY:                    # today's full-day bar is the future at 9:35
                    r[1:] = [500, 900, 1, 700, 9e9]
    change(market, "daily/2022", rewrite)
    change(market, f"openings/{DAYS[31]}", lambda o: [v.__setitem__(4, 1) for v in o.values()])
    assert scout_for(market).rank(TODAY) == before


def test_scout_skips_illiquid_cheap_and_quiet_stocks_and_funds(market):
    def edit(daily):
        for r in daily["AAA"]:
            r[5] = 900_000                           # too few shares
        for r in daily["BBB"]:
            r[2], r[3] = 100.2, 99.8                 # hardly moves
    change(market, "daily/2022", edit)
    assert [c.symbol for c in scout_for(market, funds=[MARKET]).rank(TODAY)] == ["CCC"]
    change(market, f"openings/{TODAY}", lambda o: o["CCC"].__setitem__(0, 4.99))
    assert scout_for(market, funds=[MARKET]).rank(TODAY) == []


def test_reused_ticker_is_judged_by_who_had_it_that_day(market):
    market.save("splits/2022", {"splits": {}, "renamed": [[DAYS[35], "AAA", "NEW"]]})
    scout = scout_for(market, funds=["AAA"])          # a fund TODAY, but a company until day 35
    assert not scout.is_fund("AAA", TODAY) and scout.is_fund("AAA", DAYS[36])


def test_split_creates_no_fake_signal(market):
    split_day = DAYS[28]

    def edit(daily):
        for r in daily["AAA"]:
            if r[0] >= split_day:                    # 10-for-1: a tenth of the price, 10x the shares
                r[1:] = [10, 10.1, 9.9, 10, 20_000_000]
    change(market, "daily/2022", edit)
    for d in DAYS[28:]:
        change(market, f"openings/{d}", lambda o: o.update(AAA=[10, 10.05, 9.98, 10.04, 500_000]))
    market.save("splits/2022", {"splits": {"AAA": [[split_day, 10]]}, "renamed": []})
    found = {c.symbol: c for c in scout_for(market, min_atr=0.1).rank(TODAY)}["AAA"]
    assert found.relative_volume == pytest.approx(1) and found.atr == pytest.approx(0.2)
    assert found.stats["avg_volume"] == pytest.approx(20_000_000)


def test_download_list_covers_every_opening_the_ranking_needs(market):
    wanted = wanted_openings(scout_for(market), [TODAY])
    assert sorted(wanted) == DAYS[16:31] and all("AAA" in names for names in wanted.values())


def test_store_files_are_private_and_round_trip(tmp_path):
    store = Store(tmp_path / "x")
    store.save("daily/2022", {"A": [1]})
    assert store.load("daily/2022") == {"A": [1]}
    assert oct(store.path("daily/2022").stat().st_mode)[-3:] == "600"


# ---- trading the day ----------------------------------------------------------------
def firm(**inplay):
    cfg = FirmConfig()
    cfg.broker.slippage_bps = cfg.broker.commission_per_share = 0.0
    cfg.guard.kill_switch_file = ""
    for k, v in {"picks": 5, **inplay}.items():
        setattr(cfg.inplay, k, v)
    return InPlayFirm(cfg)


def bars(path, start=0):
    """One-minute bars that open where the last one closed."""
    rows, last = [], path[0]
    for m, p in enumerate(path, start):
        rows.append([m, last, max(last, p), min(last, p), p, 10_000])
        last = p
    return rows


UP = [100, 100.2, 100.5, 100.4, 100.4]        # the opening range tops out at 100.5


def trade_day(f, market, path, sym="AAA", outside=None, spreads=None, day=TODAY):
    busy(sym)(market)
    ranked = [c for c in scout_for(market, funds=[MARKET]).rank(day) if c.symbol == sym]
    f.run_day(day, ranked, Morning(day, {sym: bars(path)}, outside or {}, spreads or {}))
    return f.compliance.trades


def test_buys_only_after_the_breakout_and_is_flat_by_the_close(market):
    f = firm(stop_atr=0.5)
    (t,) = trade_day(f, market, UP + [100.3, 100.45, 101, 102] + [103] * 381)
    assert (t.direction, t.entry_price, t.exit_price, t.exit_reason) == (1, 100.5, 103, "close")
    assert (t.entry_ts.hour, t.entry_ts.minute) == (9, 37)
    assert not f.broker.positions and not f.broker.pending


def test_no_breakout_no_trade(market):
    f = firm()
    assert trade_day(f, market, UP + [100.2] * 385) == [] and not f.broker.pending


def test_jump_past_the_trigger_fills_at_the_worse_price_and_the_stop_follows_the_fill(market):
    f = firm(stop_atr=0.5)                             # ATR is $2, so the stop is $1 away
    day = bars(UP + [100.3] * 385)
    day[6] = [6, 101.5, 101.6, 101.4, 101.5, 10_000]   # opens above the 100.5 trigger
    day[7] = [7, 101.0, 101.0, 100.4, 100.6, 10_000]   # through the 100.5 stop
    busy("AAA")(market)
    f.run_day(TODAY, scout_for(market, funds=[MARKET]).rank(TODAY)[:1], Morning(TODAY, {"AAA": day}))
    (t,) = f.compliance.trades
    assert (t.entry_price, t.exit_price, t.exit_reason) == (101.5, 100.5, "stop")


def test_stop_in_the_entry_minute_costs_the_stop_not_the_earlier_open(market):
    f = firm(stop_atr=0.1)                             # stop $0.20 below the 100.5 trigger
    (t,) = trade_day(f, market, UP + [100.0, 100.6] + [103] * 383)
    assert (t.entry_price, t.exit_price, t.exit_reason) == (100.5, 100.3, "stop")


def test_each_stock_pays_its_own_bid_ask_gap(market):
    f = firm(stop_atr=0)
    f.cfg.broker.slippage_spreads = 0.5
    (t,) = trade_day(f, market, UP + [101] + [103] * 384, spreads={"AAA": 0.10})
    assert t.entry_price == pytest.approx(100.55)
    assert t.exit_price == pytest.approx(103 - 0.05 * (389 / 5) ** -0.34)      # gaps are narrower by the close
    unknown = firm(stop_atr=0)
    unknown.cfg.broker.slippage_spreads = 0.5
    (t,) = trade_day(unknown, market, UP + [101] + [103] * 384)
    assert t.entry_price == pytest.approx(100.5 + 0.5 * 0.002 * 100.5)     # assumed wide, not free


def test_shorts_need_a_down_candle_and_respect_the_short_sale_rule(market):
    down = lambda o: o.update(AAA=[100, 100.2, 99.5, 99.6, 250_000])
    path = [100, 99.8, 99.5, 99.6, 99.6] + [99.0] + [98] * 384
    change(market, f"openings/{TODAY}", down)
    ranked = lambda: scout_for(market, funds=[MARKET]).rank(TODAY)[:1]
    f = firm(stop_atr=0)
    f.run_day(TODAY, ranked(), Morning(TODAY, {"AAA": bars(path)}))
    assert [(t.direction, t.entry_price, t.exit_price) for t in f.compliance.trades] == [(-1, 99.5, 98)]

    f = firm(stop_atr=0)                               # yesterday it fell more than 10%
    change(market, "daily/2022", lambda d: d["AAA"][29].__setitem__(3, 89))
    f.run_day(TODAY, ranked(), Morning(TODAY, {"AAA": bars(path)}))
    assert f.compliance.trades == []

    cfg = FirmConfig.for_profile("india_lrs")          # this account may never short
    cfg.guard.kill_switch_file = ""
    f = InPlayFirm(cfg)
    f.run_day(TODAY, ranked(), Morning(TODAY, {"AAA": bars(path)}))
    assert f.compliance.trades == []


def test_a_missing_or_failing_fact_blocks_the_trade(market):
    winner = UP + [101] * 385
    assert trade_day(firm(limits={"vix": [None, 30]}), market, winner) == []
    vix = {"vix": {"close": 20.0, "median": 18.0}}
    assert len(trade_day(firm(limits={"vix": [None, 30]}), market, winner, outside=vix)) == 1
    assert trade_day(firm(limits={"vix": [None, 15]}), market, winner, outside=vix) == []
    assert trade_day(firm(limits={"spread_bps": [None, 10]}), market, winner, spreads={"AAA": 0.5}) == []


def test_position_size_respects_slot_risk_and_volume(market):
    busy("AAA")(market)
    c = scout_for(market, funds=[MARKET]).rank(TODAY)[0]
    c.direction = 1
    f = firm(stop_atr=0.5)                             # 5 slots of $20k, 2% held back
    assert f.risk.size(c) == int(19_600 / 100.5)
    f.cfg.risk.risk_per_trade_pct = 0.1                # $100 at risk with a $1 stop
    assert f.risk.size(c) == 100
    f.cfg.inplay.max_volume_share_pct = 0.01           # 0.01% of 250k shares
    assert f.risk.size(c) == 25


def test_bad_day_sends_everyone_home(market):
    f = firm(stop_atr=0, picks=1)
    f.cfg.risk.max_position_pct = f.cfg.guard.max_order_notional_pct = 100
    (t,) = trade_day(f, market, UP + [100.6] + [97] * 384)
    assert t.exit_reason == "sent_home" and f.risk.halted and not f.broker.positions
    assert f.broker.equity() > 96_000                  # stopped near the 2% limit, not at the close


def test_kill_switch_file_stops_the_team(market, tmp_path):
    f = firm(stop_atr=0)
    f.cfg.guard.kill_switch_file = str(tmp_path / "KILL_SWITCH")
    (tmp_path / "KILL_SWITCH").touch()
    assert trade_day(f, market, UP + [101] * 385) == [] and f.compliance.daily_equity


def test_early_close_day_is_flat_by_one_pm(market):
    friday = "2022-11-25"
    f = firm(stop_atr=0)
    busy("AAA")(market)
    ranked = scout_for(market, funds=[MARKET]).rank(TODAY)[:1]
    f.run_day(friday, ranked, Morning(friday, {"AAA": bars(UP + [101] * 385)}))
    (t,) = f.compliance.trades
    assert (t.exit_ts.hour, t.exit_ts.minute) == (12, 59)


# ---- outside sources ------------------------------------------------------------------
def test_outside_facts_are_only_what_was_public_before_the_open(tmp_path):
    store = Store(tmp_path / "d")
    old = weekdays(300, date(2020, 11, 2))
    store.save("outside/vix", [[d, 20.0] for d in old if d < DAYS[0]]
               + [[d, 30.0 + i] for i, d in enumerate(DAYS)])
    store.save("outside/filings", {"AAA": [[f"{DAYS[29]} 15:59:59", ["1.01"]], [f"{DAYS[29]} 16:05:00", ["2.02"]],
                                           [f"{TODAY} 09:29:59", []], [f"{TODAY} 09:30:00", ["5.02"]]]})
    for i, d in enumerate(DAYS):
        store.save(f"outside/short/{d}", {"AAA": 0.6 if i >= 29 else 0.4})
    facts = OutsideFacts(store, DAYS)(TODAY)
    assert facts["vix"]["close"] == 59.0                                 # yesterday's close
    assert facts["filings"]["AAA"] == ["2.02", "8-K"]                    # after 16:00, before 9:30
    assert facts["short_share"]["AAA"] == pytest.approx(0.6 - (0.4 * 13 + 0.6) / 14)


def test_sec_filings_end_to_end(tmp_path):
    index = ("Form Type   Company Name   CIK   Date Filed  File Name\n"
             "8-K         AAA CORP       111   2022-02-14  edgar/data/111/0000000111-22-000001.txt\n"
             "8-K         AAA CORP       111   2022-03-01  edgar/data/111/0000000111-22-000002.txt\n"
             "10-Q        AAA CORP       111   2022-02-14  edgar/data/111/0000000111-22-000003.txt\n"
             "8-K         GONE INC       222   2022-02-14  edgar/data/222/0000000222-22-000001.txt\n")
    asked = []

    class FakeWeb:
        def fetch(self, url):
            asked.append(url)
            if url.endswith("company_tickers.json"):
                return b'{"0": {"cik_str": 111, "ticker": "AAA", "title": "AAA CORP"}}'
            if url.endswith("form.gz"):
                return gzip.compress(index.encode())
            if url.endswith("2022q1.zip"):
                packed = io.BytesIO()
                with zipfile.ZipFile(packed, "w") as z:
                    z.writestr("sub.txt", "adsh\tcik\tfiled\tinstance\nx\t222\t20220210\tgone-20211231_htm.xml\n")
                return packed.getvalue()
            if url.endswith(".zip"):
                raise SourceUnavailable("not published")
            return (b'<div class="infoHead">Accepted</div><div class="info">2022-02-14 07:01:00</div>'
                    b'Item 2.02: Results')
    store = Store(tmp_path / "d")
    download_filings(FakeWeb(), store, {TODAY: ["AAA", "GONE", "WHO"]}, DAYS)
    assert TODAY == "2022-02-14" and sum("-index.htm" in u for u in asked) == 2    # only what matters
    facts = OutsideFacts(store, DAYS)(TODAY)
    # GONE has since vanished but is still found; WHO is unknown, which is not the same as "no news"
    assert facts["filings"] == {"AAA": ["2.02"], "GONE": ["2.02"]}


def test_outside_facts_missing_stay_unknown(tmp_path):
    assert OutsideFacts(Store(tmp_path / "d"), DAYS)(TODAY) == {}


def test_outside_files_are_checked():
    with pytest.raises(SourceUnavailable):
        parse_vix("DATE,OPEN,HIGH,LOW,CLOSE\n01/02/2020,1,1,1,12.5\n")
    assert parse_short_volume("Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market\n"
                              "20230103|BRK/B|50000|0|100000|Q\n20230103|TINY|1|0|2|Q\n") == {"BRK.B": 0.5}
    assert parse_funds("Symbol|Security Name|ETF|Test Issue\nSPY|SPDR|Y|N\nAAPL|Apple Inc.|N|N\nZZZT|x|N|Y\n"
                       "VXX|iPath Series B S&P 500 VIX ETN|N|N\nTEN|Tenneco|N|N\n") == ["SPY", "VXX", "ZZZT"]
    page = ('<div class="infoHead">Accepted</div>\n <div class="info">2023-02-02 16:30:33</div>'
            'Item 2.02: Results of Operations<br>Item 9.01: Exhibits')
    assert parse_filing_page(page) == ("2023-02-02 16:30:33", ["2.02", "9.01"])
    with pytest.raises(SourceUnavailable):
        parse_filing_page("<html>Undeclared automated tool</html>")


def test_rate_limit_spaces_requests_out():
    limit = RateLimit(6000)                             # one every 10 ms
    import time
    start = time.monotonic()
    for _ in range(6):
        limit.wait()
    assert time.monotonic() - start >= 0.045


# ---- the whole thing, through the normal command ------------------------------------------
def test_run_command_replays_the_store_and_refuses_gaps(market, tmp_path, capsys):
    from tradingfirm.run import main
    for d in DAYS[29:32]:
        busy("AAA", day=d)(market)
        market.save(f"minutes/{d}", {"AAA": bars(UP + [101] * 385), MARKET: bars([100] * 390)})
        market.save(f"spreads/{d}", {"AAA": 0.02})
    args = ["--strategy", "inplay", "--data-dir", str(market.root), "--out", str(tmp_path / "out")]
    market.save("daily/2021", {})
    market.save("splits/2021", {"splits": {}, "renamed": []})
    assert main(args) == 4 and "no list of funds" in capsys.readouterr().err
    market.save("funds", [])
    assert main(args) == 0
    out = capsys.readouterr().out
    assert "scout  " in out and "LOCKED" in out
    (report,) = (tmp_path / "out").glob("*/trades.csv")
    assert report.read_text().count("AAA") == 3
    assert len(json.loads(report.with_name("summary.json").read_text())["data"]["sha256"]) == 64
    market.path(f"minutes/{DAYS[30]}").unlink()
    assert main(args) == 4 and "1 trading days are missing" in capsys.readouterr().err


# ---- downloading ----------------------------------------------------------------------------
class FakeAlpaca:
    """Answers one symbol per page, and records what was asked."""

    def __init__(self):
        self.asked = []

    def get(self, path, params):
        self.asked.append((path, dict(params)))
        if path == "v1/corporate-actions":
            return {"corporate_actions": {"forward_splits": [{"symbol": "AAA", "ex_date": "2022-03-01",
                                                              "new_rate": 4, "old_rate": 1}],
                                          "name_changes": [{"process_date": "2022-06-09", "old_symbol": "FB",
                                                            "new_symbol": "META"}]}}
        known = [s for s in ("AAA", "ZZZ", "SPY") if s in params["symbols"].split(",")]
        i = int(params.get("page_token", 0))
        more = {"next_page_token": str(i + 1)} if i + 1 < len(known) else {}
        if i >= len(known):
            return {}
        sym = known[i]
        if path.endswith("quotes"):
            return {"quotes": {sym: [{"bp": 10, "ap": 10.02}, {"bp": 0, "ap": 11}, {"bp": 10, "ap": 10.04},
                                     {"bp": 10, "ap": 10.06}]}, **more}
        volume = 8_000_000 if sym != "ZZZ" else 100
        bar = {"o": 10, "h": 11, "l": 9, "c": 10.5, "v": volume}
        broken = {"o": 10, "h": 9, "l": 11, "c": 10.5, "v": 5}
        return {"bars": {"NOT_ASKED": [], sym: [{"t": "2022-02-14T14:30:00Z", **bar}, {"t": "2022-02-14T14:31:00Z", **broken}]},
                **more}


def test_download_stages(tmp_path):
    from tradingfirm.inplay.market_data import MarketData
    fake, store = FakeAlpaca(), Store(tmp_path / "d")
    data = MarketData(fake, store, InPlayConfig(), workers=2)
    assert data.tickers(date(2022, 1, 1), date(2022, 12, 31)) == ["AAA", "SPY"]     # ZZZ never trades much
    data.download_daily(["AAA", "SPY"], 2022)
    assert store.load("daily/2022")["AAA"] == [["2022-02-14", 10, 11, 9, 10.5, 8_000_000]]    # bad bar dropped
    data.download_splits(2022)
    assert store.load("splits/2022") == {"splits": {"AAA": [["2022-03-01", 4.0]]},
                                         "renamed": [["2022-06-09", "FB", "META"]]}
    data.download_openings({TODAY: ["AAA"]})
    assert store.load(f"openings/{TODAY}") == {"AAA": [10, 11, 9, 10.5, 8_000_000]}
    data.download_minutes({TODAY: ["AAA"]})
    assert sorted(store.load(f"minutes/{TODAY}")) == ["AAA", "SPY"]
    assert store.load(f"minutes/{TODAY}")["SPY"] == [[0, 10, 11, 9, 10.5, 8_000_000]]    # SPY always comes along
    data.download_spreads({TODAY: ["AAA"]})
    assert store.load(f"spreads/{TODAY}") == {"AAA": 0.04}
    opening = [p for path, p in fake.asked if p.get("timeframe") == "5Min"][0]
    assert (opening["start"], opening["end"]) == ("2022-02-14T14:30:00Z", "2022-02-14T14:34:00Z")
    assert all(p["asof"] == "-" and p.get("adjustment", "raw") == "raw" for path, p in fake.asked if "bars" in path)
    asked = len(fake.asked)
    data.download_daily(["AAA"], 2022)
    data.download_splits(2022)
    data.download_minutes({TODAY: ["AAA"]})
    assert len(fake.asked) == asked                                                  # nothing is fetched twice


def test_the_current_year_is_refreshed_and_never_asks_for_the_last_minutes(tmp_path):
    from datetime import datetime, timezone
    from tradingfirm.inplay.market_data import MarketData
    fake = FakeAlpaca()
    data = MarketData(fake, Store(tmp_path / "d"), InPlayConfig(), 1, lambda: datetime(2022, 2, 20, 12, 0, tzinfo=timezone.utc))
    for _ in range(2):
        data.download_daily(["AAA"], 2022)
        data.download_splits(2022)
    assert len(fake.asked) == 4
    assert {p["end"] for path, p in fake.asked if "bars" in path} == {"2022-02-20T11:40:00Z"}


def test_connection_cut_off_mid_reply_is_retried(monkeypatch):
    import http.client
    from tradingfirm.data import alpaca
    monkeypatch.setattr(alpaca._time, "sleep", lambda s: None)
    replies = [http.client.IncompleteRead(b"x"), b"\x1f\x8bbroken", gzip.compress(b'{"ok": 1}')]

    def opener(request, timeout):
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return io.BytesIO(reply)
    assert alpaca.AlpacaClient("k" * 10, "s" * 10, opener=opener).get("v2/x", {}) == {"ok": 1}


def test_outside_web_client_is_https_only_limited_and_sends_no_keys(monkeypatch):
    import urllib.error
    from tradingfirm.inplay import outside_data as o
    monkeypatch.setenv("APCA_API_KEY_ID", "not-a-real-key-id")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "not-a-real-secret")
    monkeypatch.setattr(o._time, "sleep", lambda s: None)
    sent, replies = [], [urllib.error.HTTPError("https://x", 503, "busy", {}, None), io.BytesIO(b"hello")]

    def opener(request, timeout):
        sent.append(str(request.header_items()))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply
    web = o.Web(per_minute=60_000, opener=opener)
    assert web.fetch("https://www.sec.gov/x") == b"hello"
    assert not any("not-a-real" in s for s in sent)
    with pytest.raises(ValueError):
        web.fetch("http://www.sec.gov/x")
    replies[:] = [urllib.error.HTTPError("https://x", 404, "gone", {}, None)]
    with pytest.raises(SourceUnavailable, match="not found"):
        web.fetch("https://cdn.finra.org/x")
    monkeypatch.setattr(o, "MAX_BYTES", 3)
    replies[:] = [io.BytesIO(b"hello")]
    with pytest.raises(SourceUnavailable, match="larger"):
        web.fetch("https://cdn.finra.org/x")


def test_only_the_sec_gets_a_contact_and_only_one_the_owner_chose(monkeypatch):
    from tradingfirm.inplay import outside_data as o
    sent = []

    def opener(request, timeout):
        sent.append(request.get_header("User-agent"))
        return io.BytesIO(b"x")
    monkeypatch.delenv(o.SEC_CONTACT, raising=False)
    with pytest.raises(SourceUnavailable, match=o.SEC_CONTACT):
        o.sec_web()
    monkeypatch.setenv(o.SEC_CONTACT, "someone@example.com")
    o.sec_web(60_000, opener).fetch("https://www.sec.gov/x")
    o.Web(60_000, opener).fetch("https://cdn.finra.org/x")
    assert sent == [f"{o.AGENT} someone@example.com", o.AGENT]
    monkeypatch.setenv(o.SEC_CONTACT, "not an address")
    with pytest.raises(SourceUnavailable) as problem:
        o.sec_web()
    assert "not an address" not in str(problem.value)                 # never echoed into a log


def test_a_source_that_is_down_is_skipped_quickly_and_reported(tmp_path, monkeypatch):
    from tradingfirm.inplay import outside_data as o
    asked = []

    class Down:
        def __init__(self, *a, **k):
            pass

        def fetch(self, url):
            asked.append(url)
            raise SourceUnavailable("refused")
    monkeypatch.setattr(o, "Web", Down)
    monkeypatch.setenv(o.SEC_CONTACT, "someone@example.com")
    lines = []
    o.download_all(Store(tmp_path / "d"), DAYS, {TODAY: ["AAA"]}, lines.append)
    assert len(lines) == 3 and all("skipped" in line for line in lines)
    assert len(asked) == 5                              # one VIX, three FINRA days, one SEC: then it gives up
