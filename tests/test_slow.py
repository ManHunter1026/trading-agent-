from datetime import datetime, timedelta

import pytest

from tradingfirm.agents.data_desk import DataDesk
from tradingfirm.bus import MessageBus
from tradingfirm.config import PROFILES, FirmConfig, StrategyConfig
from tradingfirm.data import SyntheticFeed
from tradingfirm.firm import TradingFirm
from tradingfirm.models import Bar, Snapshot
from tradingfirm.agents.slow_analysts import (DailyTrendAnalyst, GapFadeAnalyst,
                                              NoiseBreakoutAnalyst, WideRangeAnalyst)

T0 = datetime(2024, 1, 2, 9, 59)


def snap(price, **kw):
    base = dict(symbol="X", ts=T0, bar=Bar("X", T0, price, price, price, price, 1), closes=(price,),
                day_bars=30, session_len=390, vwap=100.0, atr=0.1, opening_high=101.0,
                opening_low=99.0, day_open=100.0, prev_close=100.0, day_atr=2.0,
                typical_move=0.01, trend_mean=98.0)
    return Snapshot(**{**base, **kw})


def vote(cls, s):
    got = []
    bus = MessageBus()
    bus.subscribe("signal", got.append)
    cls(bus, StrategyConfig())._on_snapshot(s)
    return got[0].direction if got else 0


def test_analyst_votes():
    assert [vote(NoiseBreakoutAnalyst, snap(p)) for p in (101.5, 100.5, 98.5)] == [1, 0, -1]
    assert [vote(WideRangeAnalyst, snap(p)) for p in (101.5, 100.5, 98.5)] == [1, 0, -1]
    assert vote(WideRangeAnalyst, snap(101.5, vwap=102.0)) == 0
    assert vote(DailyTrendAnalyst, snap(100)) == 1
    assert vote(DailyTrendAnalyst, snap(100, trend_mean=103.0)) == -1
    assert vote(GapFadeAnalyst, snap(101, day_open=101.0)) == -1
    assert vote(GapFadeAnalyst, snap(99.5, day_open=101.0)) == 0      # gap already closed
    assert vote(GapFadeAnalyst, snap(100.1, day_open=100.1)) == 0     # gap too small
    assert vote(DailyTrendAnalyst, snap(100, decision_point=False)) == 0
    assert vote(DailyTrendAnalyst, snap(100, day_atr=None)) == 0


def test_daily_context_uses_only_completed_sessions():
    bus, snaps = MessageBus(), []
    bus.subscribe("snapshot", snaps.append)
    desk = DataDesk(bus, StrategyConfig(daily_lookback=2, trend_days=2, decision_every_bars=2))
    for d, close in enumerate((101.0, 103.0, 500.0)):
        desk.start_session(2)
        ts = datetime(2024, 1, 2 + d, 9, 30)
        desk.on_bar(Bar("X", ts, 100, 100, 100, 100, 1))
        desk.on_bar(Bar("X", ts + timedelta(minutes=1), 100, close, 100, close, 1))
    assert snaps[3].day_atr is None and snaps[3].prev_close == 101
    last = snaps[5]
    assert last.decision_point and not snaps[4].decision_point
    assert last.prev_close == 103 and last.trend_mean == 102
    assert last.day_atr == pytest.approx((1 + 3) / 2)         # today's 400 move is not in it
    assert last.typical_move == pytest.approx((0.01 + 0.03) / 2)


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_slow_firm_trades_once_per_symbol_per_day_and_holds(profile):
    firm = TradingFirm(FirmConfig.for_profile(profile, "slow"))
    m = firm.run(SyntheticFeed(["AAA", "BBB", "CCC"], days=30, seed=2))
    trades = firm.compliance.trades
    assert trades and not firm.broker.positions
    keys = [(t.symbol, t.entry_ts.date()) for t in trades]
    assert len(keys) == len(set(keys))
    assert all((t.entry_ts.hour, t.entry_ts.minute) >= (10, 0) and t.entry_ts.minute % 30 == 0
               and (t.entry_ts.hour, t.entry_ts.minute) <= (14, 0) for t in trades)
    assert "target" not in m["exit_reasons"] and m["exit_reasons"]["eod_flat"] > 0
    if profile == "india_lrs":
        assert all(t.direction == 1 for t in trades)


def test_profile_rules_and_strategy_presets_do_not_leak():
    cfg = FirmConfig.for_profile("india_lrs", "slow")
    assert cfg.risk.cash_account and not cfg.risk.allow_short
    cfg.strategy.analyst_weights["gap_fade"] = 9.0
    assert "gap_fade" not in FirmConfig.for_profile("uk_us", "slow").strategy.analyst_weights
    assert FirmConfig.for_profile("uk_us") == FirmConfig()
    with pytest.raises(KeyError):
        FirmConfig.for_profile("uk_us", "warp")


def test_unknown_analyst_is_an_error():
    cfg = FirmConfig()
    cfg.strategy.analyst_weights = {"astrology": 1.0}
    with pytest.raises(ValueError):
        TradingFirm(cfg)
