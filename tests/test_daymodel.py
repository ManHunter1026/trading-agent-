"""The day-model desk: facts known at 9:25 only, a model that answers as it was trained, and honest auction fills."""
import gzip
import json
import math
import random
from datetime import date, datetime, time, timedelta
from itertools import pairwise
from statistics import median, stdev

import pytest

from tradingfirm import daymodel, paper_auction, paper_daymodel
from tradingfirm.auction_desk import Session, Stock
from tradingfirm.config import DayModelConfig, FirmConfig
from tradingfirm.data.alpaca import OFFICIAL, AlpacaClient, session_close
from tradingfirm.data.holidays import is_session, sessions_left_in_month
from tradingfirm.data.validation import DataQualityError
from tradingfirm.daymodel import DayModelFirm, Model, Morning, Past, choose, market_facts, ranks, stock_facts
from tradingfirm.models import Bar
from tradingfirm.paper_daymodel import DAY_MODEL, DayModelMarket, became
from tradingfirm.run import main

MONDAY, TUESDAY, WEDNESDAY = date(2024, 6, 3), date(2024, 6, 4), date(2024, 6, 5)


def cfg(profile="india_lrs", **more):
    c = FirmConfig.for_profile(profile, "daymodel")
    c.guard.kill_switch_file = ""
    for key, value in more.items():
        setattr(c.daymodel, key, value)
    return c


# ---- facts ----------------------------------------------------------------
def test_facts_by_hand():
    rng = random.Random(1)
    nights, days = ([rng.gauss(0, 0.01) for _ in range(252)] for _ in range(2))
    totals = [(1 + n) * (1 + d) - 1 for n, d in zip(nights, days)]
    dollars = [rng.uniform(80, 120) for _ in range(252)]
    dollars[-30] = 1000.0                                                        # a big day, 30 sessions ago
    past = [Past(t, n, d, v / 10, v) for t, n, d, v in zip(totals, nights, days, dollars)]
    now = Morning(price=99.0, volume=5.0, basis=98.0, close=100.0, place=0.25, late=0.003, auction=-0.001,
                  open_share=0.02, close_share=0.1)
    f, move, log = stock_facts(past, now), stdev(totals[-21:]), [math.log1p(t) for t in totals]
    assert f["sigma"] == pytest.approx(move)
    assert f["night1"] == pytest.approx(nights[-1] / move) and f["day1"] == pytest.approx(days[-1] / move)
    assert f["all1"] == pytest.approx(totals[-1] / move)
    assert f["r2_5"] == pytest.approx(sum(log[-5:-1]) / move / 2)                # yesterday left out
    assert f["r5"] == pytest.approx(sum(log[-5:]) / move / 5 ** 0.5)
    assert f["r21"] == pytest.approx(sum(log[-21:]) / move / 21 ** 0.5)
    assert f["r63"] == pytest.approx(sum(log[-63:]) / move / 63 ** 0.5)
    assert f["r252"] == pytest.approx(sum(log[:-21]) / move / 231 ** 0.5)        # the last month left out
    assert f["nights21"] == pytest.approx(sum(math.log1p(n) for n in nights[-21:]) / move / 21 ** 0.5)
    assert f["days21"] == pytest.approx(sum(math.log1p(d) for d in days[-21:]) / move / 21 ** 0.5)
    assert f["nights63"] == pytest.approx(sum(math.log1p(n) for n in nights[-63:]) / move / 63 ** 0.5)
    assert f["calm"] == pytest.approx(math.sqrt(sum(r * r for r in log[-5:]) / 5 / (sum(r * r for r in log[-63:]) / 63)))
    path = [sum(log[:i + 1]) for i in range(252)]
    assert f["off_high"] == pytest.approx((path[-1] - max(path)) / move / 63 ** 0.5)
    assert f["vol1"] == pytest.approx(dollars[-1] / median(dollars[-22:-1]))     # against the 21 days before it
    assert f["vol5_63"] == pytest.approx(sum(dollars[-5:]) / 5 / (sum(dollars[-63:]) / 63))
    assert f["since_big"] == 30 and f["size"] == median(dollars[-21:]) and f["price"] == 100.0
    assert f["gap"] == pytest.approx((99 / 98 - 1) / move) and f["pre_vol"] == pytest.approx(5 / (median(dollars[-21:]) / 10))
    assert f["late1"] == pytest.approx(0.003 / move) and f["auction1"] == pytest.approx(-0.001 / move)
    assert (f["place1"], f["open_share1"], f["close_share1"]) == (0.25, 0.02, 0.1)
    assert market_facts(MONDAY, 20.0, 25.0, [0.001] * 30, 0.004) == pytest.approx(
        {"vix": 20, "curve": 0.8, "spy5": 0.005, "spy21": 0.021, "spy_gap": 0.004, "weekday": 0, "left": 18})


def test_missing_days_are_filled_in_fairly_or_not_at_all():
    nothing, now = Past(None, None, None, None, None), Morning(10, 500, 10, 10, None, None, None, None, None)
    past = [nothing] * 202 + [Past(0.01 * (-1) ** i, 0.001, None, 100, 1000) for i in range(50)]
    f = stock_facts(past, now)
    assert f["r252"] is f["r63"] is f["calm"] is f["vol5_63"] is f["days21"] is None                # too little is known
    assert f["place1"] is f["late1"] is f["open_share1"] is None and f["since_big"] == 63
    some = past[:-3] + [nothing, *past[-2:]]
    assert stock_facts(some, now)["nights21"] == pytest.approx(math.log1p(0.001) * 21 / f["sigma"] / 21 ** 0.5, rel=0.2)
    assert stock_facts([nothing] * 235 + past[-17:], now) == {}                                     # too new to compare
    assert stock_facts([Past(0.0001, 0, 0, 1, 1)] * 252, now) == {}                                 # does not move (a takeover)


def test_ranks_by_hand():
    values = {f"S{i:02}": float(i) for i in range(25)} | {"UNKNOWN": None, "A_TIE": 3.0}
    place = ranks(values)
    assert place["S00"] == pytest.approx(0.5 / 26 - 0.5) and place["S24"] == pytest.approx(0.5 - 0.5 / 26)
    assert place["A_TIE"] < place["S03"] < place["S04"] and "UNKNOWN" not in place
    assert ranks(dict.fromkeys("ABC", 1.0)) == {}


# ---- the model ------------------------------------------------------------
def test_trees_are_followed_to_the_right_answer():
    tree = [0, 0.1, [1, -0.2, 1.0, 2.0], [0, 0.3, 3.0, 4.0]]
    data = {"facts": ["a", "b"], "forests": 2, "trained": ["x", "y"], "trees": [tree, tree, 0.5], "examples": [[[0.1, 0], 2.25]]}
    model = Model(data)
    for x, answer in (([0.1, -0.2], 1.0), ([0.1, -0.1], 2.0), ([0.3, 9], 3.0), ([0.31, 0], 4.0)):
        assert model.predict(x) == pytest.approx((2 * answer + 0.5) / 2)
    with pytest.raises(ValueError, match="answers it should"):
        Model({**data, "examples": [[[0.1, 0], 2.3]]})


def test_the_shipped_model_fits_the_facts():
    model = Model.load(DayModelConfig().model)                                   # checks its own examples
    past = [Past(0.01 * (-1) ** i, 0.001, 0.001, 100, 1000) for i in range(252)]
    known = list(stock_facts(past, Morning(10, 500, 10, 10, 0.5, 0, 0, 0, 0))) + list(market_facts(MONDAY, 20, 22, [0.0] * 21, 0))
    assert sorted(known) == sorted(model.facts) and len(model.facts) == 33
    assert len(model.trees) == 2400 and model.forests == 6 and model.trained[1] < "2027"


def test_only_the_best_tenth_of_the_big_ones_is_chosen():
    model = Model({"facts": ["gap", "vix"], "forests": 1, "trained": [], "examples": [],
                   "trees": [[0, c / 100 - 0.5, 1.0, 0.0] for c in range(100)]})          # the lower the gap, the better
    stocks = {f"S{i:03}": {"gap": float(i)} for i in range(300)}
    big = {f"S{i:03}" for i in range(100, 300)}
    best = choose(stocks, {"vix": 20.0}, big, model, DayModelConfig())
    assert list(best) == [f"S{i}" for i in range(100, 120)]
    assert choose(stocks, {"vix": 20.0}, {f"S{i:03}" for i in range(49)}, model, DayModelConfig()) == {}


# ---- the desk -------------------------------------------------------------
def buy(day, prices, opened, closed, **more):
    return Session(day, {s: Stock(p) for s, p in prices.items()}, closed, opened, **more)


def test_buys_at_the_open_and_sells_the_same_day():
    firm, sent = DayModelFirm(cfg()), []
    firm.bus.subscribe("order", sent.append)
    names = [f"S{i}" for i in range(10)]
    prices = dict.fromkeys(names, 100.0)
    firm.run_day(buy(MONDAY, prices, dict.fromkeys(names[:9], 101.0), dict.fromkeys(names, 103.0)))
    assert not firm.broker.positions and not firm.broker.pending                 # S9 had no opening auction: no trade
    trades = firm.compliance.trades
    assert [t.symbol for t in trades] == names[:9] and {t.qty for t in trades} == {50}      # half the money, by the price at 9:25
    assert {(t.entry_ts.time(), t.exit_ts.time(), t.exit_reason) for t in trades} == {(time(9, 30), time(16), "close")}
    assert trades[0].pnl == pytest.approx(50 * (103 * 0.9999 - 101 * 1.0001 - 0.01))
    assert firm.broker.equity() == firm.broker.cash == pytest.approx(100_000 + sum(t.pnl for t in trades))
    assert {o.ts.time() for o in sent if o.side.name == "BUY"} == {time(9, 25)}
    firm.run_day(buy(date(2024, 11, 29), prices, prices, prices))                # the market shuts at 13:00
    assert firm.compliance.trades[-1].exit_ts.time() == time(13)


def test_never_needs_a_loan_and_waits_for_sales_to_settle():
    def two_days(profile, size=1.0):
        firm, cash = DayModelFirm(cfg(profile, size=size)), []
        firm.cfg.risk.cash_account = profile == "india_lrs"
        firm.bus.subscribe("fill", lambda fill: cash.append(firm.broker.cash))
        old, new = ([f"{x}{i}" for i in range(10)] for x in "AB")
        firm.run_day(buy(MONDAY, dict.fromkeys(old, 100.0), dict.fromkeys(old, 101.5), {}))      # all halted into the close
        settled = firm.broker.cash
        firm.run_day(buy(TUESDAY, dict.fromkeys(new, 1.0), dict.fromkeys(old, 101.5) | dict.fromkeys(new, 1.0), dict.fromkeys(new, 1.0)))
        assert min(cash) >= 0 and len(firm.broker.positions) == 0
        return settled, sum(t.qty * t.entry_price for t in firm.compliance.trades if t.symbol in new)
    settled, spent = two_days("india_lrs")
    assert settled < 2_000 and 0.9 * settled < spent < settled                   # Tuesday's sales pay on Wednesday
    settled, spent = two_days("uk_us")
    assert spent > 90_000
    settled, spent = two_days("india_lrs", size=0.4)                             # with enough left, it does not matter
    assert spent == pytest.approx(0.4 * 100_000, rel=0.01)


def test_a_halted_stock_is_sold_the_next_morning_or_is_lost():
    firm = DayModelFirm(cfg())
    names = [f"S{i}" for i in range(10)]
    prices = dict.fromkeys(names, 100.0)
    firm.run_day(buy(MONDAY, prices, prices, dict.fromkeys(names[1:], 100.0)))
    assert list(firm.broker.positions) == ["S0"]
    firm.run_day(buy(TUESDAY, {}, {"S0": 45.0}, {}, split={"S0": 2.0}, dividend={"S0": 1.0}))
    last = firm.compliance.trades[-1]
    assert not firm.broker.positions and last.exit_reason == "next_open" and last.qty == 100
    assert last.pnl == pytest.approx(100 * (45 * 0.9999 + 1 - 50.005) - 0.75, abs=0.01)
    firm.run_day(buy(WEDNESDAY, prices, {"S0": 100.0}, {}))
    assert list(firm.broker.positions) == ["S0"]
    firm.run_day(buy(date(2024, 6, 6), prices, {}, {"S0": 90.0}))                # trading again in the afternoon, and picked again:
    last = firm.compliance.trades[-1]
    assert last.pnl == pytest.approx(last.qty * (90 * 0.9999 - 100.01 - 0.01)) and not firm.silent
    firm.run_day(buy(date(2024, 6, 7), prices, {"S0": 100.0}, {}))               # sold at that close. And bought once more
    assert list(firm.broker.positions) == ["S0"]
    for i in range(1, 11):
        firm.run_day(buy(date(2024, 6, 7) + timedelta(i), {}, {}, {}))
    assert firm.compliance.trades[-1].exit_reason == "gone" and firm.broker.positions == {}


def test_brake():
    firm = DayModelFirm(cfg())
    names = [f"S{i}" for i in range(10)]
    prices = dict.fromkeys(names, 100.0)
    firm.run_day(buy(MONDAY, prices, prices, dict.fromkeys(names, 59.0)))        # half the money loses 41%
    firm.run_day(buy(TUESDAY, prices, prices, prices))
    assert firm.halted == "drawdown_brake" and len(firm.compliance.trades) == 10


# ---- an invented market ---------------------------------------------------
def sessions(start, n):
    out = []
    while len(out) < n:
        if is_session(start):
            out.append(start)
        start += timedelta(days=1)
    return out


DAYS = sessions(date(2023, 10, 2), 300)
FIRST = 285                                                                      # 19 November 2024; two short days follow
STOCKS = [f"A{chr(65 + i)}" for i in range(26)] + [f"B{chr(65 + i)}" for i in range(10)]


class World:
    """Serves invented prices the way Alpaca does, and the VIX the way Cboe does. The last six stocks trade little."""

    def __init__(self, seed=5):
        rng, self.p = random.Random(seed), {}
        self.split, self.paid, self.no_close, self.no_open, self.missing, self.quiet = {}, {}, set(), set(), set(), set()
        last = {s: 40.0 + 3 * i for i, s in enumerate(STOCKS)} | {"SPY": 500.0}
        self.vix_until = DAYS[-1]
        for d in DAYS:
            for i, s in enumerate([*STOCKS, "SPY"]):
                wild = 0.004 if s == "SPY" else 0.01 + 0.0005 * i
                early = last[s] * (1 + rng.gauss(0, wild / 2))
                o = early * (1 + rng.gauss(0, wild / 10))
                half_hour = o * (1 + rng.gauss(0, wild))
                near = half_hour * (1 + rng.gauss(0, wild / 5))
                close = near * (1 + rng.gauss(0, wild / 10))
                volume = 10 ** 9 if s == "SPY" else (10 ** 6 if i < 30 else 1000) * (1 + rng.random())
                self.p[d, s] = [early, o, half_hour, near, close, max(o, half_hour, close) * 1.002, min(o, half_hour, close) * 0.998, volume]
                last[s] = close

    def factor(self, s, day, now):
        k = 1.0
        for (d, name), r in self.split.items():
            k *= r if name == s and day < d <= now else 1
        return k

    def at(self, d, s):
        """Prices as printed that day."""
        k = self.factor(s, date.min, d)
        return [x / k for x in self.p[d, s][:7]] + [self.p[d, s][7] * k]

    def iter_bars(self, symbols, start, end, feed="sip", adjustment="all", timeframe="1Min", asof=None):
        assert timeframe == "1Day"
        for d in DAYS:
            for s in symbols if start <= d <= end else ():
                if (d, s) not in self.p or (d, s) in self.missing:
                    continue
                _, o, _, _, close, high, low, volume = self.at(d, s)
                k = 1.0
                if adjustment != "raw":
                    k /= self.factor(s, d, DAYS[-1])
                if adjustment == "all":
                    for (p, name), dollars in self.paid.items():
                        if name == s and d < p:
                            k *= 1 - dollars / self.at(DAYS[DAYS.index(p) - 1], s)[4]
                yield Bar(s, datetime.combine(d, time(9, 30)), o * k, high * k, low * k, close * k, volume)

    def auction_prints(self, symbols, start, end, codes=None, asof=None):
        assert codes == OFFICIAL
        out = {"o": {}, "c": {}}
        for d in DAYS:
            for s in symbols if start <= d <= end else ():
                if (d, s) not in self.missing:
                    _, o, _, _, close, _, _, volume = self.at(d, s)
                    if (d, s) not in self.no_open:
                        out["o"][d, s] = (volume * 0.01, o)
                    if (d, s) not in self.no_close:
                        out["c"][d, s] = (volume * 0.1, close)
        return out

    def auctions(self, *a, **k):
        return {kind: {key: price for key, (_, price) in found.items()} for kind, found in self.auction_prints(*a, **k).items()}

    def closing_prices(self, symbols, start, end):
        return self.auctions(symbols, start, end, OFFICIAL)["c"]

    def window(self, symbols, day, start, end):
        shut, out = datetime.combine(day, session_close(day)), {}
        for s in symbols:
            early, _, half_hour, near, *_ = self.at(day, s)
            quiet = 1 if (day, s) in self.quiet else 400
            for when, price in ((datetime.combine(day, time(9, 0)), early * 2), (datetime.combine(day, time(9, 20)), early),
                                (datetime.combine(day, time(9, 25)), early * 3), (shut - timedelta(minutes=35), half_hour),
                                (shut - timedelta(minutes=30), half_hour * 3), (shut - timedelta(minutes=15), near),
                                (shut - timedelta(minutes=10), near * 3)):
                if start <= when.time() <= end:
                    out.setdefault(s, []).append(Bar(s, when, price, price, price, price, quiet if when.time() < time(9, 30) else 100))
        return out

    def fetch(self, url):
        rows, d = [], date(2019, 1, 1)
        while d <= self.vix_until:
            if is_session(d):
                rows.append(f"{d:%m/%d/%Y},1,1,1,{(18 if '3M' in url else 15) + d.day / 10}")
            d += timedelta(days=1)
        return "\n".join(["DATE,OPEN,HIGH,LOW,CLOSE", *rows]).encode()


FACTS = ["gap", "vix", "late1", "auction1", "open_share1", "nights21"]


@pytest.fixture
def small(tmp_path, monkeypatch):
    """The real settings for a market of 36 stocks, and a model that likes a low gap."""
    path = tmp_path / "model.json.gz"
    model = {"facts": FACTS, "forests": 1, "trained": [], "examples": [], "trees": [[0, c / 100 - 0.5, 1.0, 0.0] for c in range(100)]}
    path.write_bytes(gzip.compress(json.dumps(model).encode()))
    monkeypatch.setattr(daymodel, "FEWEST", 15)
    monkeypatch.setattr(paper_daymodel, "FEWEST_PRICES", 21)
    c = cfg(model=str(path), most_traded=30, tradable=20)
    c.guard.max_order_notional_pct = 55
    return c


def walk(world, config, last=DAYS[-1], stops=()):
    state = None
    for until in [DAYS[FIRST], *stops, last]:
        start = date.fromisoformat(state["last_session"]) if state else until
        state, firm = DAY_MODEL.advance(state, DayModelMarket(world, world, config, STOCKS, start, until), config)
        state = json.loads(json.dumps(state, default=str))
    return state, firm


def low_gaps(world, d):
    """The rule by hand: this morning's jump, measured in usual moves, among the 30 most traded; the lowest two of the first 20."""
    i = DAYS.index(d)
    traded = {s: median(world.at(x, s)[4] * world.at(x, s)[7] for x in DAYS[i - 21:i]) for s in STOCKS}
    big = sorted(STOCKS, key=lambda s: -traded[s])[:20]

    def gap(s):
        closes = [world.at(x, s)[4] for x in DAYS[i - 22:i]]
        return (world.at(d, s)[0] / closes[-1] - 1) / stdev(b / a - 1 for a, b in pairwise(closes))
    return sorted(big, key=gap)[:2]


def test_the_program_trades_by_the_rules(small):
    world = World()
    state, firm = walk(world, small)
    trades = {}
    for t in firm.compliance.trades:
        trades.setdefault(t.entry_ts.date(), []).append(t)
    assert list(trades) == DAYS[FIRST:] and not firm.broker.positions
    money = dict(zip(DAYS[FIRST:], [100_000] + [e for _, e in firm.compliance.daily_equity]))
    for d, done in trades.items():
        assert [t.symbol for t in done] == low_gaps(world, d)
        for t in done:
            early, o, _, _, close, *_ = world.at(d, t.symbol)
            assert t.entry_price == pytest.approx(o * 1.0001) and t.exit_price == pytest.approx(close * 0.9999)
            assert t.exit_ts == datetime.combine(d, session_close(d)) and t.qty == int(money[d] / 4 / early)
    spy = [world.at(d, "SPY")[4] for d in (DAYS[FIRST], DAYS[-1])]
    assert state["benchmark_equity"][-1] == pytest.approx(100_000 * spy[1] / spy[0])


@pytest.mark.parametrize("stops", [DAYS[FIRST + 1:-1], [DAYS[290]]])
def test_daily_runs_match_one_continuous_run(small, stops):
    assert walk(World(), small, stops=stops)[0] == walk(World(), small)[0]


def test_facts_come_from_before_the_open_only(small, monkeypatch):
    """Change every price from 9:30 on that day and after it: facts and forecasts must not move."""
    seen = []
    monkeypatch.setattr(paper_daymodel, "choose", lambda *a: seen.append(a[:2]) or choose(*a))
    day, i, world = DAYS[FIRST + 2], FIRST + 2, World()
    before = DayModelMarket(world, world, small, STOCKS, day, DAYS[-1]).forecasts(day)
    rng = random.Random(9)
    for j, d in enumerate(DAYS[i:]):
        for s in STOCKS:
            p, k = world.p[d, s], rng.uniform(0.7, 1.4)
            world.p[d, s] = [p[0] if j == 0 else p[0] * k, *(x * k for x in p[1:7]), p[7] * rng.uniform(0.2, 5)]
    after = DayModelMarket(world, world, small, STOCKS, day, DAYS[-1]).forecasts(day)
    assert before == after and seen[0] == seen[1] and len(seen[0][0]) == 30


def test_facts_from_the_market_by_hand(small, monkeypatch):
    seen = []
    monkeypatch.setattr(paper_daymodel, "choose", lambda *a: seen.append(a[:2]) or choose(*a))
    world, i = World(), DAYS.index(date(2024, 12, 2))                            # the day before was a short one
    day, yesterday, s = DAYS[i], DAYS[i - 1], "AC"
    DayModelMarket(world, world, small, STOCKS, day, day).forecasts(day)
    (stocks, market), closes = seen[0], [world.at(d, s)[4] for d in DAYS[:i]]
    f, move = stocks[s], stdev(b / a - 1 for a, b in pairwise(closes[-22:]))
    early, _, half_hour, near, close, high, low, volume = [world.at(day, s)[0], *world.at(yesterday, s)[1:]]
    assert f["sigma"] == pytest.approx(move) and f["gap"] == pytest.approx((early / closes[-1] - 1) / move)
    assert f["late1"] == pytest.approx((close / half_hour - 1) / move) and f["auction1"] == pytest.approx((close / near - 1) / move)
    assert f["place1"] == pytest.approx((close - low) / (high - low))
    assert f["open_share1"] == pytest.approx(0.01) and f["close_share1"] == pytest.approx(0.1)
    assert f["r252"] == pytest.approx(math.log(closes[-22] / closes[-253]) / move / 231 ** 0.5)
    assert f["nights63"] == pytest.approx(sum(math.log(world.at(DAYS[k], s)[1] / closes[k - 1]) for k in range(i - 63, i)) / move / 63 ** 0.5)
    spy = [world.at(d, "SPY")[4] for d in DAYS[:i]]
    assert market["vix"] == pytest.approx(15 + yesterday.day / 10) and market["curve"] == pytest.approx(market["vix"] / (market["vix"] + 3))
    assert market["spy5"] == pytest.approx(sum(b / a - 1 for a, b in pairwise(spy[-6:])))
    assert market["spy_gap"] == pytest.approx(world.at(day, "SPY")[0] / spy[-1] - 1)
    assert market["left"] == sessions_left_in_month(day) and market["weekday"] == 0


def test_splits_and_dividends_change_nothing(small):
    plain = walk(World(), small)[0]
    symbol, day = low_gaps(World(), DAYS[FIRST + 4])[0], DAYS[FIRST + 4]
    split, paid = World(), World()
    split.split[day, symbol] = 4.0
    paid.paid[day, symbol] = 2.0
    for x in paid.p:                                                             # the price falls by what is paid out
        if x[1] == symbol and x[0] >= day:
            last = paid.p[DAYS[FIRST + 3], symbol][4]
            paid.p[x] = [v * (1 - 2 / last) for v in paid.p[x][:7]] + paid.p[x][7:]
    later = DAYS[FIRST + 8]
    past = [DayModelMarket(w, w, small, STOCKS, later, later) for w in (World(), split, paid)]
    for market in past:
        market._load(STOCKS)
    usual, *others = (market.past(symbol, later) for market in past)
    for other in others:                                                         # nor do the facts about its past
        assert len(other) == len(usual) == 252
        for a, b in zip(usual, other):
            assert a[:3] == pytest.approx(b[:3], abs=1e-9)
    for world in (split, paid):
        got = walk(world, small)[0]
        assert [t["symbol"] for t in got["trades"]] == [t["symbol"] for t in plain["trades"]]
        assert got["daily_equity"][-1][1] == pytest.approx(plain["daily_equity"][-1][1], rel=2e-3)   # share rounding


def test_price_corrections():
    assert became((100.0, 50.0), (50.0, 50.0), 50.5) == 2.0                      # a split
    assert became((100.0, 99.0), (99.0, 99.0), 99.2) == pytest.approx(1 / 0.99)  # a dividend of 1%
    assert became((100.0, 100.0), (101.0, 100.995), 100.0) == 1.0                # rounding
    assert became((100.0, 50.0), (101.0, 101.0), 100.5) == 1.0                   # a correction for a split that never was


def test_what_cannot_be_traded_is_not_traded(small):
    day = DAYS[FIRST]
    first, second = low_gaps(World(), day)
    world = World()
    world.quiet.add((day, first))                                                # too few shares before the open: no forecast
    assert first not in {t["symbol"] for t in walk(world, small, last=day)[0]["trades"]}
    world = World()
    world.no_open.add((day, first))
    assert [t["symbol"] for t in walk(world, small, last=day)[0]["trades"]] == [second]
    world = World()
    world.no_close.add((day, first))                                             # halted into the close: sold the next morning
    state, firm = walk(world, small, last=day)
    assert list(firm.broker.positions) == [first]
    state = walk(world, small, last=DAYS[FIRST + 1])[0]
    sold = next(t for t in state["trades"] if t["symbol"] == first)
    assert sold["exit_reason"] == "next_open" and sold["exit_price"] == pytest.approx(world.at(DAYS[FIRST + 1], first)[1] * 0.9999)


def test_refuses_missing_and_wrong_data(small):
    day = DAYS[FIRST]
    late = World()
    late.vix_until = day - timedelta(days=8)
    with pytest.raises(DataQualityError, match="no recent VIX"):
        walk(late, small, last=day)
    quiet = World()
    quiet.quiet = {(day, s) for s in STOCKS[:20]}
    with pytest.raises(DataQualityError, match="have a price before the open"):
        walk(quiet, small, last=day)
    odd = World()
    odd.auction_prints = lambda *a, **k: {kind: {key: (n, 3 * p) if key[0] == day and key[1] != "SPY" else (n, p) for key, (n, p) in v.items()}
                                          for kind, v in World.auction_prints(odd, *a, **k).items()}
    with pytest.raises(DataQualityError, match="looks wrong"):
        walk(odd, small, last=day)
    none = World()
    none.no_close = {(day, s) for s in STOCKS}
    none.closing_prices = World().closing_prices
    small.daymodel.best_share = 0.5
    with pytest.raises(DataQualityError, match="auction prices for only"):
        walk(none, small, last=day)


def test_another_model_needs_a_new_record(small):
    world = World()
    state = walk(world, small, last=DAYS[FIRST + 1])[0]
    data = json.loads(gzip.decompress(open(small.daymodel.model, "rb").read()))
    data["trees"] = data["trees"][1:]
    open(small.daymodel.model, "wb").write(gzip.compress(json.dumps(data).encode()))
    with pytest.raises(DataQualityError, match="settings changed"):
        DAY_MODEL.advance(state, DayModelMarket(world, world, small, STOCKS, DAYS[FIRST + 1], DAYS[-1]), small)


def test_command_line_is_idempotent_and_uses_completed_days_only(small, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(paper_auction, "companies", lambda web: STOCKS)
    monkeypatch.setattr(FirmConfig, "for_profile", classmethod(lambda cls, name, strategy: small))
    folder, world = tmp_path / "record", World()
    go = lambda today: DAY_MODEL.main(["--dir", str(folder)], world, world, today)  # noqa: E731
    assert go(DAYS[FIRST + 1]) == 0
    status = (folder / "STATUS.md").read_text()
    assert "Bought at the open, sold at the close: 2 stocks" in status and "too early" in status and "locked" in status
    before = (folder / "state.json").read_bytes()
    assert json.loads(before)["last_session"] == DAYS[FIRST].isoformat()         # today is not finished yet
    assert go(DAYS[FIRST + 1]) == 0 and "Nothing new" in capsys.readouterr().out
    assert (folder / "state.json").read_bytes() == before
    assert go(DAYS[FIRST + 6]) == 0
    assert json.loads((folder / "state.json").read_text()) == walk(World(), small, last=DAYS[FIRST + 5])[0]


def test_windows_of_the_day_in_new_york_time():
    pages = [{"bars": {"A": [{"t": "2024-06-03T13:20:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 5}], "X": [{}]}, "next_page_token": "n"},
             {"bars": {"A": [{"t": "2024-06-03T13:15:00Z", "o": 2, "h": 1, "l": 1, "c": 1, "v": 5}]}}]
    client, asked = AlpacaClient("k", "s"), []
    client._get = lambda params: asked.append(dict(params)) or pages[len(asked) - 1]
    got = client.window(["A"], MONDAY, time(9, 0), time(9, 24, 59))
    assert [(b.ts, b.close) for b in got["A"]] == [(datetime(2024, 6, 3, 9, 20), 1.0)] and list(got) == ["A"]     # one was no real bar
    assert (asked[0]["start"], asked[0]["end"]) == ("2024-06-03T13:00:00Z", "2024-06-03T13:24:59Z") and asked[1]["page_token"] == "n"


def test_the_main_command_points_to_the_desks_own_program(capsys):
    with pytest.raises(SystemExit):
        main(["--strategy", "daymodel"])
    assert "tradingfirm.paper_daymodel" in capsys.readouterr().err
