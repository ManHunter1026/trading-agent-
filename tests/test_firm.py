from datetime import datetime

import pytest

from tradingfirm.agents.compliance import compute_metrics, evaluate_gate
from tradingfirm.brokers import LiveBroker, LiveTradingBlocked, PaperBroker
from tradingfirm.bus import MessageBus
from tradingfirm.config import BrokerConfig, FirmConfig, GateConfig, RiskConfig
from tradingfirm.agents.risk_manager import RiskManager
from tradingfirm.data import SyntheticFeed
from tradingfirm.firm import TradingFirm
from tradingfirm.models import Bar, Order, Proposal, Side, Trade

T0 = datetime(2026, 1, 5, 9, 30)


def bar(o, h, l, c, sym="X", ts=T0):
    return Bar(sym, ts, o, h, l, c, 1000)


def frictionless():
    return PaperBroker(BrokerConfig(starting_cash=100_000, commission_per_share=0, slippage_bps=0))


def test_market_order_fills_at_next_bar_open_and_pnl_is_exact():
    b = PaperBroker(BrokerConfig(starting_cash=100_000, commission_per_share=0.01, slippage_bps=0))
    b.submit(Order("X", Side.BUY, 10, T0))
    fills, _ = b.process_bar(bar(100, 101, 99, 100.5))
    assert fills[0].price == 100
    b.submit(Order("X", Side.SELL, 10, T0))
    _, trades = b.process_bar(bar(110, 111, 109, 110))
    assert trades[0].pnl == pytest.approx(100 - 0.1 - 0.1)
    assert b.equity() == pytest.approx(100_000 + 99.8)
    assert not b.positions


def test_stop_wins_when_bar_touches_both_stop_and_target():
    b = frictionless()
    b.submit(Order("X", Side.BUY, 10, T0, stop=95, target=105))
    b.process_bar(bar(100, 100, 100, 100))
    _, trades = b.process_bar(bar(100, 106, 94, 100))
    assert trades[0].exit_reason == "stop" and trades[0].exit_price == 95


def test_short_target_and_gap_through_stop_fills_at_open():
    b = frictionless()
    b.submit(Order("X", Side.SELL, 10, T0, stop=105, target=95))
    b.process_bar(bar(100, 100, 100, 100))
    _, trades = b.process_bar(bar(94, 94, 93, 93))
    assert trades[0].exit_reason == "target" and trades[0].pnl == pytest.approx(60)

    b.submit(Order("X", Side.SELL, 10, T0, stop=105, target=95))
    b.process_bar(bar(100, 100, 100, 100))
    _, trades = b.process_bar(bar(108, 109, 107, 108))      # gapped over the stop
    assert trades[0].exit_price == 108 and trades[0].pnl == pytest.approx(-80)


def test_risk_sizes_by_stop_distance_and_caps_notional():
    bus = MessageBus()
    b = frictionless()
    risk = RiskManager(bus, RiskConfig(risk_per_trade_pct=0.5, max_position_pct=20), b)
    risk.start_session(390)
    d = risk.review(Proposal("X", T0, "enter", 1, 0.8, 100.0, stop=99.0, target=102.0))
    assert d.approved and d.qty == 200                       # $500 risk / $1 stop
    d = risk.review(Proposal("Y", T0, "enter", 1, 0.8, 100.0, stop=99.9, target=100.2))
    assert d.qty == 200                                      # capped at 20% notional, not 5000


def test_risk_blocks_entries_near_close_and_when_halted():
    bus = MessageBus()
    risk = RiskManager(bus, RiskConfig(), frictionless())
    risk.start_session(390)
    p = Proposal("X", T0, "enter", 1, 0.8, 100.0, stop=99.0, target=102.0)
    risk.set_clock(380)
    assert not risk.review(p).approved
    risk.set_clock(10)
    risk.halted = True
    assert not risk.review(p).approved


def _trade(pnl):
    return Trade("X", 1, 1, 100, 100 + pnl, T0, T0, pnl, "target")


def test_gate_requires_every_criterion():
    cfg = GateConfig(min_win_rate=0.95, min_trades=20, min_trading_days=1)
    days = [(T0.date(), 101_000.0)]
    good = [_trade(10)] * 19 + [_trade(-5)]
    m = compute_metrics(good, [100_000, 101_000], days, 100_000)
    assert m["win_rate"] == 0.95 and evaluate_gate(m, cfg).passed

    # 95% win rate but one huge loss: accuracy alone must not unlock live trading
    bad = [_trade(10)] * 19 + [_trade(-1000)]
    m = compute_metrics(bad, [100_000, 99_190], days, 100_000)
    gate = evaluate_gate(m, cfg)
    assert m["win_rate"] == 0.95 and not gate.passed
    assert {"profit_factor", "expectancy"} <= {c.name for c in gate.failures()}


def test_live_broker_refuses_without_passed_gate(monkeypatch):
    m = compute_metrics([], [], [], 100_000)
    with pytest.raises(LiveTradingBlocked):
        LiveBroker(evaluate_gate(m, GateConfig()))


def test_firm_end_to_end_is_flat_each_night_and_deterministic():
    def run():
        firm = TradingFirm(FirmConfig())
        return firm, firm.run(SyntheticFeed(["AAA", "BBB"], days=3, seed=1))
    firm, m1 = run()
    _, m2 = run()
    assert m1 == m2
    assert m1["trading_days"] == 3 and m1["trades"] > 0
    assert not firm.broker.positions and not firm.broker.pending
    assert firm.bus.counts["order"] == firm.bus.counts["order_submitted"]
    # books reconcile: equity change == sum of trade P&L
    assert m1["net_pnl"] == pytest.approx(sum(t.pnl for t in firm.compliance.trades), abs=1e-6)
