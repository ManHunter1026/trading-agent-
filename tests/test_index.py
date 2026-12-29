"""The index strategy: SPY and QQQ, following unusually large moves of the day."""
import csv
from datetime import date, datetime, timedelta

import pytest

from tradingfirm.agents.portfolio_manager import PortfolioManager
from tradingfirm.agents.slow_analysts import NoiseAreaAnalyst
from tradingfirm.bus import MessageBus
from tradingfirm.config import FirmConfig, StrategyConfig
from tradingfirm.firm import TradingFirm
from tradingfirm.models import Bar, Position, Signal, Snapshot
from tradingfirm.run import main

NOON = datetime(2022, 3, 1, 11, 59)


def snap(price, vwap=100.0, move=0.01, prev=100.0, day_open=100.0):
    return Snapshot(symbol="SPY", ts=NOON, bar=Bar("SPY", NOON, price, price, price, price, 1), closes=(price,),
                    day_bars=150, session_len=390, vwap=vwap, atr=1.0, opening_high=None, opening_low=None,
                    decision_point=True, day_open=day_open, prev_close=prev, day_atr=2.0, typical_move=move,
                    trend_mean=None)


@pytest.mark.parametrize("kwargs, direction", [
    (dict(price=101.1), 1),                          # above the usual move and the average price
    (dict(price=100.9), 0),                          # an ordinary move
    (dict(price=101.1, vwap=101.2), 0),              # a large move, but already fading
    (dict(price=98.9), -1),
    (dict(price=98.9, vwap=98.8), 0),
    (dict(price=101.1, prev=102.0), 0),              # after a gap down, the gap must be made good first
    (dict(price=98.9, prev=98.0), 0),
])
def test_noise_area_follows_only_unusual_moves(kwargs, direction):
    signal = NoiseAreaAnalyst(MessageBus(), StrategyConfig()).analyze(snap(**kwargs))
    assert (signal.direction if signal else 0) == direction


def test_noise_area_needs_two_weeks_of_history():
    assert NoiseAreaAnalyst(MessageBus(), StrategyConfig()).analyze(snap(105, move=None)) is None


@pytest.mark.parametrize("leaves_early", [True, False])
def test_position_is_closed_once_the_signal_ends_only_if_asked(leaves_early):
    bus = MessageBus()
    pm = PortfolioManager(bus, StrategyConfig(analyst_weights={"noise_area": 1.0}, entry_threshold=1.0,
                                              exit_threshold=1.0, exit_when_signal_ends=leaves_early))
    held = {"SPY": Position("SPY", 10, 100.0, NOON)}
    bus.publish("snapshot", snap(101.1), "test")
    bus.publish("signal", Signal("SPY", NOON, 1, 1.0, "noise_area", "strong"), "test")
    assert pm.decide(held, set()) == []              # still in force: stay
    bus.publish("snapshot", snap(100.5), "test")
    assert [p.action for p in pm.decide(held, set())] == (["exit"] if leaves_early else [])


def quiet():
    """Barely moves at the half hours, but has a normal daily range of 1.5% in between."""
    path = [100 * (1 + 0.0002 * (m % 2)) for m in range(390)]
    path[200], path[201] = 101.0, 99.5
    return path


def climb(start=100.0):
    return [start + m * 0.02 for m in range(390)]


def session(day, paths):
    start = datetime(day.year, day.month, day.day, 9, 30)
    return day, [{s: Bar(s, start + timedelta(minutes=m), p[m], p[m] + .01, p[m] - .01, p[m], 1000)
                  for s, p in paths.items()} for m in range(390)]


def two_weeks_then(*paths):
    paths = [quiet()] * 14 + list(paths)
    return [session(date(2022, 3, 1) + timedelta(days=i), {"SPY": p, "QQQ": quiet()}) for i, p in enumerate(paths)]


def run(feed, profile="uk_us", trade_from=None):
    firm = TradingFirm(FirmConfig.for_profile(profile, "index"))
    firm.run(feed, None, trade_from)
    return firm


def test_rides_a_strong_day_from_ten_until_the_close():
    (trade,) = run(two_weeks_then(climb())).compliance.trades
    assert (trade.symbol, trade.direction, trade.entry_ts.time().isoformat()) == ("SPY", 1, "10:00:00")
    assert trade.exit_reason == "eod_flat" and trade.pnl > 0
    assert trade.qty * trade.entry_price == pytest.approx(50_000, rel=0.01)     # half the account per fund


def test_leaves_within_half_an_hour_when_the_move_fades():
    fades = [100 + m * 0.02 for m in range(95)] + [100.0] * 295
    (trade,) = run(two_weeks_then(fades)).compliance.trades
    assert trade.exit_ts.time().isoformat() == "11:30:00" and trade.exit_reason.startswith("exit: signal ended")


def test_long_only_account_sits_out_falling_days():
    falls = [100 - m * 0.02 for m in range(390)]
    assert run(two_weeks_then(falls), "india_lrs").compliance.trades == []
    assert [t.direction for t in run(two_weeks_then(falls)).compliance.trades] == [-1]


def test_a_crash_between_two_checks_hits_the_safety_stop():
    crash = [100 + m * 0.02 for m in range(40)] + [90.0] * 350
    (trade,) = run(two_weeks_then(crash)).compliance.trades
    assert trade.exit_reason == "stop" and trade.exit_ts.time().isoformat() == "10:10:00"


def test_earlier_days_can_be_watched_without_trading():
    feed = two_weeks_then(climb(), climb(107.8))
    everything, later = run(feed), run(feed, trade_from=feed[-1][0])
    assert len(everything.compliance.trades) == 2 and everything.compliance.metrics()["trading_days"] == 16
    assert len(later.compliance.trades) == 1 and later.compliance.metrics()["trading_days"] == 1
    a, b = everything.compliance.trades[-1], later.compliance.trades[-1]
    assert (a.entry_price, a.exit_price) == (b.entry_price, b.exit_price)          # same decision either way


def test_command_line(tmp_path, capsys):
    path = tmp_path / "bars.csv"
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow("symbol timestamp open high low close volume".split())
        for _, steps in two_weeks_then(climb()):
            w.writerows([b.symbol, b.ts.isoformat(), b.open, b.high, b.low, b.close, b.volume]
                        for bars in steps for b in bars.values())
    args = ["--strategy", "index", "--csv", str(path), "--out", str(tmp_path / "out")]
    assert main([*args, "--trade-from", "2022-03-15"]) == 0
    assert "Index momentum" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main(["--strategy", "fast", "--csv", str(path), "--trade-from", "2022-03-15"])
