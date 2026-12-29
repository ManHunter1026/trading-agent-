"""The learned Forecast desk: sound arithmetic, no wild guesses, and it learns what the team really earns."""
import json
import random

import pytest

from test_inplay import DAYS, TODAY, UP, bars, busy, market, trade_day        # noqa: F401 (market is a fixture)
from tradingfirm.config import FirmConfig, InPlayConfig
from tradingfirm.inplay import learn
from tradingfirm.inplay.desks import MARKET, Morning, meeting
from tradingfirm.inplay.firm import InPlayFirm
from tradingfirm.inplay.forecast import Model, features
from tradingfirm.inplay.scout import Candidate


def term(name, weight, mean=0.0, sd=1.0, low=-3.0, high=3.0, usual=0.0):
    return {"name": name, "weight": weight, "mean": mean, "sd": sd, "low": low, "high": high, "usual": usual}


def test_forecast_is_a_weighted_sum_that_never_extrapolates():
    m = Model({"base": 5.0, "terms": [term("gap_atr", 10, mean=1, sd=2)]})
    assert m.predict({"gap_atr": 2.0}) == 5 + 10 * (2 - 1) / 2
    assert m.predict({"gap_atr": 99.0}) == m.predict({"gap_atr": 3.0})          # far beyond anything seen
    assert m.predict({"gap_atr": None}) == m.predict({}) == m.predict({"gap_atr": 0.0})


@pytest.mark.parametrize("bad", [{"weight": float("nan")}, {"sd": 0.0}, {"high": float("inf")}])
def test_a_damaged_model_is_refused(bad):
    with pytest.raises(ValueError, match="unusable"):
        Model({"base": 0.0, "terms": [{**term("gap_atr", 1), **bad}]})


def test_direction_matters_only_for_the_facts_that_say_so():
    c = Candidate("A", TODAY, 1, 5.0, [100, 101, 99, 100.5, 1], {"atr": 2.0}, 1,
                  {"gap_atr": 0.5, "relative_volume": 5.0, "premarket_volume": None})
    up = features(c)
    c.direction = -1
    down = features(c)
    assert (up["buy"], up["buy*gap_atr"], down["buy*gap_atr"]) == (1.0, 0.5, 0.0)
    assert up["relative_volume"] == down["relative_volume"] and up["premarket_volume"] is None


# ---- learning ------------------------------------------------------------------------
def invented(n, effect, seed=1):
    rng, out = random.Random(seed), []
    for i in range(n):
        a, b = rng.gauss(0, 1), rng.gauss(0, 1)
        out.append((f"day{i // 20}", {"a": a, "b": b if i % 3 else None, "rare": 1.0 if i % 4 == 0 else None},
                    effect * a + rng.gauss(0, 100)))
    return out


def test_learns_a_real_effect_and_little_from_noise():
    real, noise = learn.fit(invented(4000, 20), 0.1), learn.fit(invented(4000, 0), 0.1)
    w = {t["name"]: t["weight"] for t in real["terms"]}
    assert 15 < w["a"] < 21 and abs(w["b"]) < 5
    assert all(abs(t["weight"]) < 5 for t in noise["terms"])
    assert "rare" not in w                                          # known for too few trades
    assert learn.fit(invented(4000, 20), 10)["terms"][0]["weight"] < 3           # caution holds it back


def test_caution_is_chosen_by_forecasting_days_left_out():
    assert learn.fit(invented(4000, 60))["caution"] <= 0.1                 # a strong effect: trust it
    assert learn.fit(invented(4000, 0))["caution"] >= 1                    # only noise: trust nothing


def test_too_little_history_is_refused():
    with pytest.raises(ValueError, match="too few"):
        learn.fit(invented(50, 20), 0.1)


def test_equation_solver():
    assert learn.solve([[0, 2, 1], [1, 1, 0], [2, 0, 5]], [7, 3, 17]) == pytest.approx([1, 2, 3])


@pytest.mark.parametrize("path, sym", [(UP + [101] * 385, "AAA"), (UP + [101, 97, 96] + [98] * 382, "AAA")])
def test_lessons_equal_what_the_team_would_really_earn(market, path, sym):
    """Same stock, same day: once through the whole team, once through the learner."""
    busy(sym)(market)
    cfg = FirmConfig.for_profile("uk_us", "inplay")
    cfg.guard.kill_switch_file = ""
    firm = InPlayFirm(cfg)
    trade_day(firm, market, path, sym, spreads={sym: 0.05})
    (trade,) = firm.compliance.trades
    morning = Morning(TODAY, {sym: bars(path), MARKET: bars([100] * 390)}, {}, {sym: 0.05})
    from test_inplay import scout_for
    (c,) = [c for c in scout_for(market).rank(TODAY) if c.symbol == sym]
    for desk in meeting(cfg.inplay):
        desk.review(c, morning)
    assert c.objections == []
    alone = learn.trade_alone(c, morning.minutes[sym], 0.05, cfg)
    assert alone == pytest.approx(trade.pnl / (trade.qty * trade.entry_price) * 1e4, rel=1e-6)


def team(tmp_path, terms, base=0.0, **inplay):
    path = tmp_path / "model.json"
    path.write_text(json.dumps({"base": base, "terms": terms}))
    cfg = FirmConfig.for_profile("uk_us", "inplay")
    cfg.guard.kill_switch_file = ""
    cfg.inplay.forecast = str(path)
    for k, v in inplay.items():
        setattr(cfg.inplay, k, v)
    return InPlayFirm(cfg)


def choose(firm, market, spreads=("AAA", "BBB", "CCC")):
    from test_inplay import scout_for
    minutes = {s: bars(UP + [101] * 385) for s in ("AAA", "BBB", "CCC", MARKET)}
    morning = Morning(TODAY, minutes, {}, {s: 0.05 for s in spreads})
    return [c.symbol for c in firm.decide(scout_for(market, funds={MARKET}).rank(TODAY), morning)]


def test_team_trades_the_best_forecasts_and_skips_expected_losers(market, tmp_path):
    for sym, factor in (("AAA", 9), ("BBB", 3), ("CCC", 5)):
        busy(sym, factor)(market)
    calm_is_good = [term("relative_volume", -10, mean=1.4, low=0, high=5)]          # log of 3x, 5x, 9x: 1.1, 1.6, 2.2
    assert choose(team(tmp_path, calm_is_good), market) == ["BBB"]
    assert choose(team(tmp_path, calm_is_good, base=100), market) == ["BBB", "CCC", "AAA"]
    assert choose(team(tmp_path, calm_is_good, base=100, picks=2), market) == ["BBB", "CCC"]
    assert choose(team(tmp_path, calm_is_good, base=100), market, spreads=("AAA",)) == ["AAA"]    # no gap, no trade


def test_command_reports_too_little_history(market, tmp_path, capsys):
    busy("AAA")(market)
    market.save("daily/2021", {})
    market.save("splits/2021", {"splits": {}, "renamed": []})
    market.save("funds", [])
    market.save(f"minutes/{TODAY}", {"AAA": bars(UP + [101] * 385), MARKET: bars([100] * 390)})
    market.save(f"spreads/{TODAY}", {"AAA": 0.02})
    out = tmp_path / "m.json"
    assert learn.main(["--start", DAYS[0], "--end", DAYS[-1], "--dir", str(market.root), "--out", str(out)]) == 4
    assert "too few" in capsys.readouterr().err and not out.exists()
