import math
import random
from datetime import date, datetime, time, timedelta

import pytest

from tradingfirm.config import FirmConfig
from tradingfirm.data.alpaca import AlpacaClient, download_csv
from tradingfirm.data.universes import UNIVERSES
from tradingfirm.data.validation import DataQualityError, valid_symbol
from tradingfirm.models import Bar
from tradingfirm.run import main
from tradingfirm.swing import SIGNALS, DailyDataDesk, RankingDesk, SwingFirm
from tradingfirm.bus import MessageBus

from test_alpaca import FakeAlpaca, raw


def sessions(n=420, syms=30, seed=1, edit=None):
    """Random daily bars for S00..; `edit(i, bars)` may change a day's bars."""
    rng = random.Random(seed)
    price = {f"S{k:02d}": 50.0 + k for k in range(syms)}
    d, out = date(2020, 1, 1), []
    while len(out) < n:
        d += timedelta(days=1)
        if d.weekday() >= 5:
            continue
        bars = {}
        for k, s in enumerate(price):
            o = price[s] * math.exp(rng.gauss(0, 0.005))
            c = price[s] = o * math.exp(rng.gauss((k - syms / 2) * 0.0001, 0.012))
            bars[s] = Bar(s, datetime.combine(d, time(9, 30)), o, max(o, c) * 1.002, min(o, c) * 0.998, c, 1000)
        if edit:
            edit(len(out), bars)
        out.append((d, [bars]))
    return out


def swing(**kw):
    cfg = FirmConfig.for_profile("india_lrs", "swing")
    cfg.swing.market_filter = False          # keep the synthetic runs invested
    for k, v in kw.items():
        setattr(cfg.swing, k, v)
    return cfg


def test_holds_overnight_never_borrows_never_shorts_and_books_reconcile():
    firm = SwingFirm(swing(holdings=8, keep_rank=14, max_position_pct=20))
    low_cash, most = [0.0], [0]

    def check(day, f):
        low_cash[0] = min(low_cash[0], f.broker.cash)
        most[0] = max(most[0], len(f.broker.positions))
        assert all(p.qty > 0 for p in f.broker.positions.values())
    m = firm.run(sessions(), check)
    assert low_cash[0] == 0.0 and most[0] == 8
    assert max((t.exit_ts - t.entry_ts).days for t in firm.compliance.trades) > 20
    assert not firm.broker.positions
    assert m["net_pnl"] == pytest.approx(sum(t.pnl for t in firm.compliance.trades), abs=1e-6)


def test_decisions_do_not_depend_on_the_future():
    def fills(data):
        got = []
        firm = SwingFirm(swing(holdings=8, keep_rank=14))
        firm.bus.subscribe("fill", lambda f: f.reason != "end_of_test" and got.append((f.ts, f.symbol, f.side, f.qty)))
        firm.run(data)
        return got
    full = sessions(420)
    cut = full[:350]
    end = cut[-1][0]
    assert fills(cut) == [f for f in fills(full) if f[0].date() <= end]


def test_warm_up_is_not_traded_or_scored():
    data = sessions(320)
    firm = SwingFirm(swing(), trade_from=data[300][0])
    m = firm.run(data)
    assert m["trading_days"] == 20
    assert min(t.entry_ts.date() for t in firm.compliance.trades) == data[301][0]


def test_delisted_holding_is_closed_and_overnight_gap_fills_at_the_open():
    held = {}

    def edit(i, bars):
        if i > 300 and held:
            bars.pop(held["gone"], None)
            if i == 303 and (b := bars.get(held["gap"])):
                bars[b.symbol] = Bar(b.symbol, b.ts, 5, 5, 5, 5, 1)
    probe = SwingFirm(swing())
    for d, (bars,) in sessions(301):
        probe.run_day(d, bars)
    held["gone"], held["gap"] = sorted(probe.broker.positions)[:2]
    firm = SwingFirm(swing())
    firm.run(sessions(330, edit=edit))
    by = {(t.symbol, t.exit_reason): t for t in firm.compliance.trades}
    assert (held["gone"], "delisted") in by
    assert by[held["gap"], "stop"].exit_price == pytest.approx(5, rel=0.001)


def test_drawdown_brake_sells_everything_and_stays_out():
    def crash(i, bars):
        if i >= 300:
            for s, b in list(bars.items()):
                k = 0.7
                bars[s] = Bar(s, b.ts, b.open * k, b.high * k, b.low * k, b.close * k, 1)
    firm = SwingFirm(swing(disaster_stop_pct=90))
    firm.run(sessions(400, edit=crash))
    assert firm.portfolio.halted
    assert max(t.exit_ts for t in firm.compliance.trades).date() < sessions(303)[-1][0]


def test_ranking_and_market_filter():
    bus = MessageBus()
    desk = DailyDataDesk(bus)
    up, down = [100 * 1.001 ** i for i in range(253)], [100 * 0.999 ** i for i in range(253)]
    desk.closes.update(UP=up, DOWN=down)
    desk.missing.update(UP=0, DOWN=0)
    cfg = swing(signal_weights={"momentum_12_1": 1.0}, market_filter=False).swing
    assert RankingDesk(bus, cfg, desk).rank() == ["UP", "DOWN"]
    cfg.signal_weights = {"steady_trend": 1.0}
    assert RankingDesk(bus, cfg, desk).rank() == ["UP"]          # DOWN is below its trend
    cfg.market_filter, desk.market = True, down
    assert not RankingDesk(bus, cfg, desk).market_ok()
    assert SIGNALS["momentum_12_1"](up) == pytest.approx(1.001 ** 231 - 1)
    cfg.signal_weights = {"nope": 1.0}
    with pytest.raises(ValueError):
        RankingDesk(bus, cfg, desk)


def test_intraday_data_is_refused():
    day, (bars,) = sessions(1)[0]
    with pytest.raises(DataQualityError):
        SwingFirm(swing()).run([(day, [bars, bars])])


def test_daily_download_and_universe():
    fake = FakeAlpaca([{"bars": {"FB": [raw("2016-01-04T05:00:00Z", 9), raw("2016-07-05T04:00:00Z", 9)]}}])
    bars = list(AlpacaClient("i", "s", opener=fake).iter_bars(
        ["FB"], date(2016, 1, 4), date(2016, 7, 5), timeframe="1Day", asof=date(2016, 1, 4)))
    assert [b.ts for b in bars] == [datetime(2016, 1, 4, 9, 30), datetime(2016, 7, 5, 9, 30)]
    assert "asof=2016-01-04" in fake.requests[0].full_url and "timeframe=1Day" in fake.requests[0].full_url
    names = UNIVERSES["sp100_2016"]
    assert 50 <= len(names) == len(set(names)) <= 100 and all(map(valid_symbol, names))


def test_reused_ticker_is_cut_at_the_last_real_session(tmp_path):
    fake = FakeAlpaca([{"bars": {"MON": [raw("2018-06-06T04:00:00Z", 9), raw("2018-06-07T04:00:00Z", 5)]}}])
    rows = download_csv(AlpacaClient("i", "s", opener=fake), ["MON"], date(2018, 6, 1), date(2018, 6, 30),
                        tmp_path / "d.csv", timeframe="1Day", last_session={"MON": date(2018, 6, 6)})
    assert rows == 1


def test_oversized_winner_is_trimmed():
    firm = SwingFirm(swing(holdings=8, keep_rank=30, max_position_pct=13))
    firm.run(sessions())
    trims = [t for t in firm.compliance.trades if t.exit_reason.startswith("trim")]
    assert trims and all(t.qty > 0 for t in trims)


def test_cli_rejects_swing_without_daily_data():
    with pytest.raises(SystemExit):
        main(["--strategy", "swing"])
