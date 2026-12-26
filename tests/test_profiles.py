from collections import defaultdict
from datetime import datetime

import pytest

from tradingfirm.agents.risk_manager import RiskManager
from tradingfirm.brokers import PaperBroker
from tradingfirm.bus import MessageBus
from tradingfirm.config import PROFILES, BrokerConfig, FirmConfig
from tradingfirm.data import SyntheticFeed
from tradingfirm.firm import TradingFirm
from tradingfirm.models import Proposal, Side

T0 = datetime(2026, 1, 5, 9, 45)


def risk_for(profile):
    broker = PaperBroker(BrokerConfig(starting_cash=100_000, commission_per_share=0, slippage_bps=0))
    risk = RiskManager(MessageBus(), FirmConfig.for_profile(profile).risk, broker)
    risk.start_session(390)
    return risk


def test_india_profile_rejects_shorts_but_uk_allows_them():
    short = Proposal("X", T0, "enter", -1, -0.8, 100.0, stop=101.0, target=98.0)
    assert not risk_for("india_lrs").review(short).approved
    assert risk_for("uk_us").review(short).approved


def test_cash_account_caps_a_days_buys_at_settled_cash():
    risk = risk_for("india_lrs")
    risk.cfg.max_open_positions = 10
    risk.cfg.max_gross_exposure_pct = 1_000          # isolate the settled-cash rule
    qtys = [risk.review(Proposal(s, T0, "enter", 1, 0.8, 100.0, stop=99.9, target=100.2)).qty
            for s in "ABCDEF"]
    assert qtys[:5] == [200] * 5                     # 20% notional cap each
    assert sum(qtys) * 100 <= 100_000 and qtys[5] == 0
    risk.start_session(390)                          # next day: budget resets
    assert risk.review(Proposal("G", T0, "enter", 1, 0.8, 100.0, stop=99.9, target=100.2)).approved


def test_unknown_profile_is_an_error():
    with pytest.raises(KeyError):
        FirmConfig.for_profile("mars")


def test_india_profile_end_to_end_never_shorts_or_overspends():
    firm = TradingFirm(FirmConfig.for_profile("india_lrs"))
    buys = defaultdict(float)
    firm.bus.subscribe("fill", lambda f: f.side == Side.BUY and buys.__setitem__(
        f.ts.date(), buys[f.ts.date()] + f.qty * f.price))
    firm.run(SyntheticFeed(["AAA", "BBB", "CCC"], days=5, seed=3))
    assert firm.compliance.trades and all(t.direction == 1 for t in firm.compliance.trades)
    start = firm.compliance.starting_equity
    # each day's buys stay within that morning's equity (plus slippage on the fill)
    mornings = [start] + [e for _, e in firm.compliance.daily_equity[:-1]]
    for (day, _), morning in zip(firm.compliance.daily_equity, mornings):
        assert buys[day] <= morning * 1.001


def test_every_profile_loads():
    for name in PROFILES:
        FirmConfig.for_profile(name)
