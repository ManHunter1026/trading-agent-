import csv
import json
from dataclasses import replace
from datetime import datetime

import pytest

from tradingfirm import paper
from tradingfirm.agents.compliance import compute_metrics, evaluate_gate
from tradingfirm.config import FirmConfig
from tradingfirm.data.validation import DataQualityError
from tradingfirm.models import Bar, Order, Position, Side
from tradingfirm.swing import SwingFirm

from test_swing import sessions


def cfg():
    c = FirmConfig.for_profile("india_lrs", "swing")
    c.swing.market_filter = False
    c.swing.holdings, c.swing.keep_rank = 8, 12
    return c


def spy(data):
    return {d: replace(bars["S20"], symbol="SPY") for d, (bars,) in data}


def through_json(state):
    return json.loads(json.dumps(state, default=str))


@pytest.mark.parametrize("chunks", [[1] * 100, [3, 1, 40, 56], [100]])
def test_daily_runs_match_one_continuous_run(chunks):
    data = sessions(400)
    bench = spy(data)
    whole = SwingFirm(cfg(), trade_from=data[299][0], benchmark=bench)
    for d, (bars,) in data:
        whole.run_day(d, bars)

    state, firm, _ = paper.advance(None, data[:300], bench, cfg())
    n = 300
    for c in chunks:
        n += c
        state, firm, notes = paper.advance(through_json(state), data[n - c - 290:n], bench, cfg())
        assert notes == []
    assert n == 400 and state["started"] == data[299][0].isoformat()
    a, b = whole.compliance, firm.compliance
    assert [d for d, _ in a.daily_equity] == [d for d, _ in b.daily_equity]
    assert [e for _, e in b.daily_equity] == pytest.approx([e for _, e in a.daily_equity])
    assert b.benchmark_equity == pytest.approx(a.benchmark_equity)
    assert a.trades and [(t.symbol, t.qty, t.exit_ts) for t in a.trades] == \
        [(t.symbol, t.qty, t.exit_ts) for t in b.trades]


def rescaled(data, sym, factor, before):
    return [(d, [{s: (replace(b, open=b.open * factor, high=b.high * factor, low=b.low * factor,
                              close=b.close * factor) if s == sym and d <= before else b)
                  for s, b in bars.items()}]) for d, (bars,) in data]


@pytest.mark.parametrize("factor", [0.1, 0.99, 3.0, 1.001])
def test_split_or_dividend_never_changes_the_account_value(factor):
    data = sessions(320)
    state, firm, _ = paper.advance(None, data[:300], spy(data), cfg())
    state, firm, _ = paper.advance(through_json(state), data[:310], spy(data), cfg())
    sym, old = next(iter(firm.broker.positions.items()))
    before, stop = firm.broker.equity(), old.stop
    again = SwingFirm(cfg())
    paper.restore(again, through_json(state))
    paper.apply_corporate_actions(again, rescaled(data, sym, factor, data[309][0]), data[309][0])
    new = again.broker.positions[sym]
    shares = 1 if factor == 1.001 else factor
    # a small upward correction is taken at face value; everything else is value-neutral
    extra = old.qty * firm.broker.last_price[sym] * 0.001 if factor == 1.001 else 0
    assert again.broker.equity() == pytest.approx(before + extra)
    assert new.qty == pytest.approx(old.qty / shares, abs=1) and new.stop == pytest.approx(stop * shares)
    if factor == 0.99:
        assert again.broker.cash > firm.broker.cash              # the dividend


def test_waiting_orders_are_rescaled_too():
    firm = SwingFirm(cfg())
    t = datetime(2026, 1, 2, 9, 30)
    firm.broker.positions["A"] = Position("A", 10, 100.0, t, stop=75.0)
    firm.broker.pending = [Order("A", Side.SELL, 10, t, "dropped out of the ranking"),
                           Order("B", Side.BUY, 5, t, "entered the ranking", stop=30.0)]
    firm.broker.last_price = {"A": 100.0, "B": 40.0}
    bars = {s: Bar(s, t, p, p, p, p, 1) for s, p in (("A", 50.0), ("B", 10.0))}
    paper.apply_corporate_actions(firm, [(t.date(), [bars])], t.date())
    sell, buy = firm.broker.pending
    assert (sell.qty, buy.qty, buy.stop) == (20, 20, 7.5)


def test_refuses_changed_rules_and_partial_days():
    data = sessions(302)
    state, *_ = paper.advance(None, data[:300], spy(data), cfg())
    changed = cfg()
    changed.swing.holdings = 9
    with pytest.raises(DataQualityError, match="settings changed"):
        paper.advance(through_json(state), data, spy(data), changed)
    d, (bars,) = data[-1]
    with pytest.raises(DataQualityError, match="only 5 stocks"):
        paper.advance(through_json(state), [*data[:-1], (d, [dict(list(bars.items())[:5])])], spy(data), cfg())
    bench = spy(data)
    del bench[d]
    with pytest.raises(DataQualityError, match="SPY"):
        paper.advance(through_json(state), data, bench, cfg())


class FakeClient:
    def __init__(self, bars):
        self.bars = bars

    def iter_bars(self, symbols, start, end, timeframe, asof):
        assert timeframe == "1Day"
        return iter(b for b in self.bars if start <= b.ts.date() <= end)


def test_command_line_is_idempotent_and_uses_completed_days_only(tmp_path):
    data = sessions(310)
    client = FakeClient([b for d, (bars,) in data for b in (*bars.values(), spy([(d, [bars])])[d])])
    folder = tmp_path / "rec"

    def run(today):
        assert paper.main(["--dir", str(folder)], client, today) == 0
        return (folder / "state.json").read_text()
    first = run(data[300][0])                      # session 300 is still trading
    assert json.loads(first)["last_session"] == data[299][0].isoformat()
    assert run(data[300][0]) == first
    run(data[309][0])
    rows = list(csv.reader((folder / "daily.csv").open()))
    assert rows[0] == ["date", "bot", "spy"] and len(rows) == 1 + 10
    status = (folder / "STATUS.md").read_text()
    assert "too early" in status and "locked" in status
    (folder / "state.json").unlink()
    assert paper.main(["--dir", str(folder)], client, data[309][0]) == 4


def test_gate_must_beat_spy_and_fails_without_it():
    gate_cfg = FirmConfig.for_profile("uk_us", "swing").gate
    m = compute_metrics([], [], [], 100_000)
    m |= dict(trades=30, trading_days=300, profit_factor=2.0, expectancy=5.0, win_rate=0.5,
              return_pct=12.0, max_drawdown_pct=8.0)

    def failed(**bench):
        return {c.name for c in evaluate_gate({**m, **bench}, gate_cfg).failures()}
    assert failed(benchmark_return_pct=10.0, benchmark_max_drawdown_pct=9.0) == set()
    assert failed(benchmark_return_pct=13.0, benchmark_max_drawdown_pct=9.0) == {"lead_over_spy_pct"}
    assert failed(benchmark_return_pct=10.0, benchmark_max_drawdown_pct=8.0) == {"drop_below_spy_pct"}
    assert failed() == {"lead_over_spy_pct", "drop_below_spy_pct"}
    assert FirmConfig.for_profile("uk_us").gate.min_win_rate == 0.95      # intraday gate unchanged
