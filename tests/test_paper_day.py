"""The daily paper run of the day-trading desk: same results as one long run, and an honest record."""
import json
import random
from datetime import date, timedelta

import pytest

from test_index import session
from tradingfirm import paper_day
from tradingfirm.config import FirmConfig
from tradingfirm.data.validation import DataQualityError
from tradingfirm.firm import TradingFirm


def cfg(profile="uk_us"):
    c = FirmConfig.for_profile(profile, "index")
    c.guard.kill_switch_file = ""
    return c


def market(n, seed=3):
    """Days that wander, each with its own drift, so the desk trades both ways."""
    rng, day, out = random.Random(seed), date(2022, 1, 3), []
    price = {"SPY": 400.0, "QQQ": 300.0}
    while len(out) < n:
        if day.weekday() < 5:
            paths = {}
            for sym in price:
                drift, path = rng.gauss(0, 0.00004), [price[sym]]
                for _ in range(389):
                    path.append(path[-1] * (1 + drift + rng.gauss(0, 0.0003)))
                paths[sym], price[sym] = path, path[-1]
            out.append(session(day, paths))
        day += timedelta(days=1)
    return out


DATA = market(45)


def through_json(state):
    return json.loads(json.dumps(state, default=str))


@pytest.mark.parametrize("chunks", [[1] * 20, [2, 5, 1, 12]])
def test_daily_runs_match_one_continuous_run(chunks):
    whole = TradingFirm(cfg())
    whole.run(DATA, trade_from=DATA[24][0])
    state, _ = paper_day.advance(None, DATA[:25], cfg())
    n = 25
    for c in chunks:
        n += c
        state, firm = paper_day.advance(through_json(state), DATA[max(0, n - c - 20):n], cfg())
    a, b = whole.compliance, firm.compliance
    assert n == 45 and state["started"] == DATA[24][0].isoformat()
    assert len(a.trades) > 10 and {t.direction for t in a.trades} == {1, -1}
    assert [(t.symbol, t.qty, t.exit_ts, t.pnl) for t in a.trades] == [(t.symbol, t.qty, t.exit_ts, t.pnl) for t in b.trades]
    assert b.daily_equity == a.daily_equity
    assert b.metrics()["max_drawdown_pct"] == pytest.approx(a.metrics()["max_drawdown_pct"])
    held = DATA[44][1][-1]["SPY"].close / DATA[23][1][-1]["SPY"].close
    assert state["benchmark_equity"][-1] == pytest.approx(100_000 * held)


def test_refuses_changed_rules_thin_days_and_short_history():
    state, _ = paper_day.advance(None, DATA[:25], cfg())
    changed = cfg()
    changed.strategy.daily_lookback = 10
    with pytest.raises(DataQualityError, match="settings changed"):
        paper_day.advance(state, DATA[:26], changed)
    day, steps = DATA[25]
    thin = [{s: b for s, b in bars.items() if s != "QQQ" or i < 300} for i, bars in enumerate(steps)]
    with pytest.raises(DataQualityError, match="300 of 390 minutes of QQQ"):
        paper_day.advance(state, [*DATA[:25], (day, thin)], cfg())
    with pytest.raises(DataQualityError, match="not enough price history"):
        paper_day.advance(state, DATA[15:26], cfg())


def test_squeezed_curve_keeps_worst_drop_peak_and_end():
    curve = [100, 120, 90, 110, 130, 125]
    assert paper_day.squeeze(curve, 100) == [120, 90, 130, 125]
    assert paper_day.squeeze([101, 102], 100) == [100, 100, 102, 102]          # never dropped


def test_verdict_needs_time_and_more_than_luck():
    assert "too early" in paper_day.verdict([1.0] * 50)
    assert "more than luck" in paper_day.verdict([0.1, 0.3] * 100)
    assert "not proven" in paper_day.verdict([1.0, -0.99] * 100)
    assert "drop it" in paper_day.verdict([0.9, -1.0] * 100)


class FakeClient:
    def iter_bars(self, symbols, start, end):
        assert symbols == ["SPY", "QQQ"]
        for day, steps in DATA:
            if start <= day <= end:
                for bars in steps:
                    yield from bars.values()


def test_command_line_is_idempotent_and_uses_completed_days_only(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    folder, client = tmp_path / "record", FakeClient()
    run = lambda today: paper_day.main(["--profile", "india_lrs", "--dir", str(folder)], client, today)  # noqa: E731
    assert run(DATA[30][0]) == 0
    state = json.loads((folder / "state.json").read_text())
    assert state["started"] == DATA[29][0].isoformat()                          # today is not finished yet
    status = (folder / "STATUS.md").read_text()
    assert "too early" in status and "locked" in status and "india_lrs" in status
    before = (folder / "state.json").read_bytes()
    assert run(DATA[30][0]) == 0 and "Nothing new" in capsys.readouterr().out
    assert (folder / "state.json").read_bytes() == before
    assert run(DATA[33][0]) == 0
    assert len((folder / "daily.csv").read_text().splitlines()) == 1 + 4
    (folder / "state.json").unlink()
    assert run(DATA[33][0]) == 4                                                # never restarts over a record
