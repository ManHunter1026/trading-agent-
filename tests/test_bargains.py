"""The bargain desk: a fair list, honest auction fills, own settled money only, and a record that can't be rewritten."""
import json
import random
from datetime import date, datetime, time, timedelta
from statistics import stdev

import pytest

from tradingfirm import paper_auction
from tradingfirm.auction_desk import Session, Stock
from tradingfirm.bargains import BargainFirm, most_traded, wildest
from tradingfirm.config import FirmConfig
from tradingfirm.data.alpaca import OFFICIAL, AlpacaClient, session_close
from tradingfirm.data.holidays import is_session
from tradingfirm.data.validation import DataQualityError
from tradingfirm.inplay.outside_data import parse_companies
from tradingfirm.models import Bar
from tradingfirm.paper_bargains import BARGAINS, BargainMarket
from tradingfirm.run import main

MONDAY, TUESDAY, WEDNESDAY = date(2024, 6, 3), date(2024, 6, 4), date(2024, 6, 5)


def cfg(orders=4, profile="india_lrs"):
    """The real settings with a shorter list, so that a few invented stocks are enough."""
    c = FirmConfig.for_profile(profile, "bargains")
    c.guard.kill_switch_file = ""
    c.guard.max_order_notional_pct = 150 / orders
    c.bargains.wildest, c.bargains.most_traded = orders, 3 * orders
    return c


def buy(day, prices, closes, **more):
    return Session(day, {s: Stock(p, 0.05) for s, p in prices.items()}, closes, **more)


# ---- the list -------------------------------------------------------------
def test_the_list_by_hand():
    c = cfg()
    c.bargains.most_traded, c.bargains.lookback, c.bargains.min_sessions = 2, 5, 3
    busy = [(10.0, 100)] * 5
    history = {"BUSY": busy, "BUSIER": [(10.0, 1000)] * 5,
               "ONE_BIG_DAY": [(10.0, 1)] * 4 + [(10.0, 10**9)],                 # its middling day is tiny
               "PENNY": [(10.0, 10**6)] * 4 + [(4.99, 10**6)],                   # fell below $5 yesterday
               "NEW": [None, None, None, (10.0, 10**6), (10.0, 10**6)],
               "GONE": [(10.0, 10**6)] * 4 + [None]}
    assert most_traded(history, c.bargains) == ["BUSIER", "BUSY"]
    c.bargains.wildest = 2
    closes = {"CALM": [100, 100.1, 100, 100.1, 100, 100.1], "WILD": [100, 110, 100, 110, 100, 110],
              "WILDER": [100, 150, 100, 150, 100, 150], "YOUNG": [None, None, None, 100, 200, 100]}
    moves = wildest(closes, c.bargains)
    assert list(moves) == ["WILDER", "WILD"]
    assert moves["WILD"] == pytest.approx(stdev([0.1, -1 / 11, 0.1, -1 / 11, 0.1]))


# ---- the desk -------------------------------------------------------------
def test_buys_only_at_a_real_discount_and_sells_the_next_morning():
    firm = BargainFirm(cfg())
    # A tenth of 5% below 100 is 99.50: at that price it buys, a cent above it does not
    firm.run_day(buy(MONDAY, {"AT": 100.0, "ABOVE": 100.0, "CRASH": 100.0, "UP": 100.0},
                     {"AT": 99.50, "ABOVE": 99.51, "CRASH": 90.0, "UP": 120.0}))
    part = 100_000 * 0.995 / 4
    assert {s: p.qty for s, p in firm.broker.positions.items()} == {"AT": int(part / 99.5), "CRASH": int(part / 99.5)}
    assert firm.broker.positions["CRASH"].avg_price == pytest.approx(90 * 1.0001) and not firm.broker.pending
    firm.run_day(buy(TUESDAY, {}, {}, open={"AT": 101.0, "CRASH": 89.0}))
    assert not firm.broker.positions
    trades = {t.symbol: t for t in firm.compliance.trades}
    assert trades["AT"].exit_price == pytest.approx(101 * 0.9999) and trades["AT"].exit_ts == datetime.combine(TUESDAY, time(9, 30))
    assert trades["AT"].entry_ts == datetime.combine(MONDAY, time(16))
    assert trades["AT"].pnl == pytest.approx(int(part / 99.5) * (101 * 0.9999 - 99.5 * 1.0001 - 0.01))
    assert firm.broker.equity() == firm.broker.cash == pytest.approx(100_000 + sum(t.pnl for t in trades.values()))


def test_the_limit_is_never_rounded_up():
    firm = BargainFirm(cfg())
    firm.run_day(Session(MONDAY, {"A": Stock(100.0, 0.0502), "B": Stock(100.0, 0.0502)}, {"A": 99.50, "B": 99.49}))
    assert list(firm.broker.positions) == ["B"]                                  # the limit is 99.498


def test_orders_go_out_before_the_close_even_on_a_short_day():
    firm, sent = BargainFirm(cfg()), []
    firm.bus.subscribe("order", sent.append)
    firm.run_day(buy(date(2024, 11, 29), {"A": 50.0}, {"A": 40.0}))              # the market shuts at 13:00
    assert [(o.ts.time(), o.limit) for o in sent] == [(time(12, 48), 49.75)]
    assert firm.broker.positions["A"].entry_ts.time() == time(13)


@pytest.mark.parametrize("profile, shares", [("uk_us", 142), ("india_lrs", 1)])
def test_every_order_can_fill_without_a_loan(profile, shares):
    names = [f"S{i}" for i in range(100)]
    firm = BargainFirm(cfg(100, profile))
    for day in (MONDAY, TUESDAY, WEDNESDAY):                                     # everything fills, every day
        firm.run_day(buy(day, dict.fromkeys(names, 7.0), dict.fromkeys(names, 6.95), open=dict.fromkeys(names, 6.95)))
        assert firm.broker.cash >= 0
    # On Tuesday a cash account has only small change: Monday's stocks were sold that morning
    assert [t.qty for t in firm.compliance.trades if t.entry_ts.date() == TUESDAY] == [shares] * 100


def test_a_cash_account_waits_for_sales_to_settle():
    def after_two_days(profile):
        firm = BargainFirm(cfg(profile=profile))
        names = ["A", "B", "C", "D"]
        firm.run_day(buy(MONDAY, dict.fromkeys(names, 100.0), {"A": 90.0, "B": 90.0, "C": 101.0, "D": 101.0}))
        firm.run_day(buy(TUESDAY, dict.fromkeys(names, 100.0), dict.fromkeys(names, 90.0), open={"A": 90.0, "B": 90.0}))
        return firm.broker.positions["C"].qty
    whole = int(100_000 * 0.995 / 4 / 99.5)
    assert after_two_days("uk_us") == pytest.approx(whole, abs=1)
    settled = 100_000 - 2 * whole * 90                                           # what was not in A and B overnight
    assert after_two_days("india_lrs") == pytest.approx(settled * 0.995 / 4 / 99.5, abs=1)


def test_splits_and_dividends_overnight_are_not_profits():
    def value(**night):
        firm = BargainFirm(cfg())
        firm.run_day(buy(MONDAY, {"A": 100.0}, {"A": 99.0}))
        firm.run_day(buy(TUESDAY, {}, {}, **night))
        assert firm.broker.equity() == pytest.approx(100_000 + firm.compliance.trades[0].pnl, abs=1e-6)
        return firm.broker.equity()
    plain = value(open={"A": 99.0})
    assert value(open={"A": 49.5}, split={"A": 2.0}) == pytest.approx(plain, abs=3)
    assert value(open={"A": 97.0}, dividend={"A": 2.0}) == pytest.approx(plain, abs=3)
    assert value(open={"A": 47.5}, split={"A": 2.0}, dividend={"A": 2.0}) == pytest.approx(plain, abs=3)
    assert value(open={"A": 990.0}, split={"A": 0.1}) == pytest.approx(plain, abs=3)


def test_a_halted_stock_is_kept_then_counted_as_worthless():
    firm, day = BargainFirm(cfg()), MONDAY
    firm.run_day(buy(day, {"A": 100.0, "B": 100.0}, {"A": 90.0, "B": 90.0}))
    paid = 100_000 - firm.broker.cash
    for i in range(1, 10):
        firm.run_day(buy(day + timedelta(i), {"A": 100.0}, {"A": 90.0}, open={"B": 90.0} if i == 1 else {}))
        assert list(firm.broker.positions) == ["A"] and firm.silent == {"A": i}  # and no second order for it
    firm.run_day(buy(day + timedelta(10), {}, {}))
    assert not firm.broker.positions and not firm.silent
    lost = firm.compliance.trades[-1]
    assert lost.exit_reason == "gone" and lost.exit_price == 0 and lost.pnl == pytest.approx(-paid / 2, rel=0.01)

    firm = BargainFirm(cfg())
    firm.run_day(buy(MONDAY, {"A": 100.0}, {"A": 90.0}))
    firm.run_day(buy(TUESDAY, {}, {}))
    firm.run_day(buy(WEDNESDAY, {}, {}, open={"A": 95.0}))                       # it trades again: sold at once
    assert not firm.broker.positions and not firm.silent and firm.compliance.trades[0].won


def test_brake_and_kill_switch_stop_the_buying_but_not_the_selling(tmp_path):
    firm = BargainFirm(cfg())
    names = ["A", "B", "C", "D"]
    firm.run_day(buy(MONDAY, dict.fromkeys(names, 100.0), dict.fromkeys(names, 90.0)))
    firm.run_day(buy(TUESDAY, dict.fromkeys(names, 60.0), dict.fromkeys(names, 50.0), open=dict.fromkeys(names, 60.0)))
    assert firm.halted == "drawdown_brake" and not firm.broker.positions and len(firm.compliance.trades) == 4
    firm.run_day(buy(WEDNESDAY, {"A": 60.0}, {"A": 50.0}))
    assert not firm.broker.positions

    switch = cfg()
    switch.guard.kill_switch_file = str(tmp_path / "STOP")
    firm = BargainFirm(switch)
    firm.run_day(buy(MONDAY, {"A": 100.0}, {"A": 90.0}))
    (tmp_path / "STOP").write_text("")
    firm.run_day(buy(TUESDAY, {"A": 100.0}, {"A": 90.0}, open={"A": 91.0}))
    assert firm.halted == "manual_kill_switch" and not firm.broker.positions


# ---- an invented market ---------------------------------------------------
def sessions(start, n):
    out = []
    while len(out) < n:
        if is_session(start):
            out.append(start)
        start += timedelta(days=1)
    return out


DAYS = sessions(date(2024, 10, 1), 70)                                           # with two short days, 29 Nov and 24 Dec
STOCKS = [f"AA{chr(65 + i)}" for i in range(16)]
FIRST = 40                                                                       # the first session the desk trades


class World:
    """Serves invented prices the way Alpaca does. Later letters move more; the first four trade little."""

    def __init__(self, seed=8):
        rng, self.prices, self.requests = random.Random(seed), {}, []
        self.split, self.paid, self.halted, self.renamed = {}, {}, set(), {}
        self.no_volume, self.missing, self.wrong = set(), set(), {}
        last = {s: 50.0 + 5 * i for i, s in enumerate(STOCKS)} | {"SPY": 500.0}
        for d in DAYS:
            for i, s in enumerate([*STOCKS, "SPY"]):
                wild = 0.004 if s == "SPY" else 0.01 + 0.004 * i
                o = last[s] * (1 + rng.gauss(0.001, wild / 2))
                late = o * (1 + rng.gauss(0, wild))
                close = late * (1 + rng.gauss(0, wild / 6))
                last[s] = round(close, 2)
                volume = 10 ** 9 if s == "SPY" else 1000 * (i + 1) if i < 4 else 10 ** 6 + rng.randrange(1000)
                self.prices[d, s] = (round(o, 2), round(late, 2), round(close, 2), volume)

    def factor(self, s, day, now):
        """Shares per share of `day` by `now`, from splits in between."""
        k = 1.0
        for (d, name), r in self.split.items():
            k *= r if name == s and day < d <= now else 1
        return k

    def traded(self, d, s):
        """(open, late, close) as printed that day: after a split everything is cheaper."""
        k = self.factor(s, date.min, d)
        return [round(x / k, 4) for x in self.prices[d, s][:3]]

    def name(self, s, d, asof):
        """The ticker a company answers to, or None: after a change only `asof` still finds the old one."""
        return None if s in self.renamed and d >= self.renamed[s] and not (asof and asof < self.renamed[s]) else s

    def iter_bars(self, symbols, start, end, feed="sip", adjustment="all", timeframe="1Min", asof=None):
        self.requests.append((timeframe, adjustment, tuple(symbols), start, end))
        for d in DAYS:
            for s in symbols if start <= d <= end else ():
                if (d, s) not in self.prices or self.name(s, d, asof) is None or (d, s) in self.halted | self.missing:
                    continue
                o, late, close = self.traded(d, s)
                if timeframe == "1Day":
                    k = 1.0
                    if adjustment != "raw":
                        k /= self.factor(s, d, DAYS[-1])
                    if adjustment == "all":
                        for (p, name), dollars in self.paid.items():
                            if name == s and d < p:
                                before = DAYS[DAYS.index(p) - 1]
                                k *= 1 - dollars / (self.traded(before, s)[2] / self.factor(s, before, p))
                    volume = 0 if (d, s) in self.no_volume else self.prices[d, s][3]
                    o *= 1.001                                                   # the first ordinary trade, not the auction
                    yield Bar(s, datetime.combine(d, time(9, 30)), o * k, max(o, close) * k, min(o, close) * k, close * k, volume)
                else:
                    shut = datetime.combine(d, session_close(d))
                    for minutes, price in ((300, o), (20, o), (13, late), (12, close * 3), (1, close)):   # 12: too late to be seen
                        yield Bar(s, shut - timedelta(minutes=minutes), price, price, price, price, 5)

    def auctions(self, symbols, start, end, codes=None, asof=None):
        assert codes == OFFICIAL
        out = {"o": {}, "c": {}}
        for d in DAYS:
            for s in symbols if start <= d <= end else ():
                if self.name(s, d, asof) and (d, s) not in self.halted | self.no_volume | self.missing:
                    o, _, close = self.traded(d, s)
                    out["o"][d, s], out["c"][d, s] = o * self.wrong.get((d, s, "o"), 1), close * self.wrong.get((d, s, "c"), 1)
        return out

    def closing_prices(self, symbols, start, end):
        return self.auctions(symbols, start, end, OFFICIAL)["c"]


def walk(world, last=DAYS[-1], stops=(), config=None):
    """Trade from FIRST to `last`, saving and reloading the record after each day in `stops`."""
    c, state = config or cfg(), None
    for until in [DAYS[FIRST], *stops, last]:
        market = BargainMarket(world, None, c, STOCKS, DAYS[0], until)
        state, firm = BARGAINS.advance(state, market, c)
        state = json.loads(json.dumps(state, default=str))
    return state, firm


def test_the_program_trades_by_the_rules_and_only_with_what_was_known():
    world = World()
    state, firm = walk(world)
    c = cfg().bargains
    assert len(firm.compliance.daily_equity) == len(DAYS) - FIRST and len(firm.compliance.trades) > 25
    assert not {t.symbol for t in firm.compliance.trades} & set(STOCKS[:4])      # hardly traded, never on the list
    for t in firm.compliance.trades:
        bought, sold = t.entry_ts.date(), t.exit_ts.date()
        i = DAYS.index(bought)
        assert sold == DAYS[i + 1]
        closes = [world.traded(d, t.symbol)[2] for d in DAYS[i - c.lookback - 1:i]]     # sessions before that day only
        move = stdev(b / a - 1 for a, b in zip(closes, closes[1:]))
        _, late, close = world.traded(bought, t.symbol)
        assert close <= late * (1 - 0.1 * move) and t.entry_price == pytest.approx(close * 1.0001)
        assert t.exit_price == pytest.approx(world.traded(sold, t.symbol)[0] * 0.9999)
    for i in (FIRST, len(DAYS) - 1):                                             # the list itself, by hand
        closes = {s: [world.traded(d, s)[2] for d in DAYS[i - c.lookback - 1:i]] for s in STOCKS[4:]}
        moves = {s: stdev(b / a - 1 for a, b in zip(path, path[1:])) for s, path in closes.items()}
        listed = BargainMarket(world, None, cfg(), STOCKS, DAYS[i], DAYS[-1]).the_list(DAYS[i])
        assert listed == pytest.approx({s: moves[s] for s in sorted(moves, key=lambda s: -moves[s])[:c.wildest]})
    spy = [world.traded(d, "SPY")[2] for d in (DAYS[FIRST], DAYS[-1])]
    assert state["benchmark_equity"][-1] == pytest.approx(100_000 * spy[1] / spy[0])


@pytest.mark.parametrize("stops", [DAYS[FIRST + 1:-1], [DAYS[45], DAYS[46], DAYS[60]]])
def test_daily_runs_match_one_continuous_run(stops):
    assert walk(World(), stops=stops)[0] == walk(World())[0]


def night_owned(world):
    """A stock that is owned overnight, and the morning after."""
    t = next(t for t in walk(world)[1].compliance.trades if t.entry_ts.date() > DAYS[FIRST + 5])
    return t.symbol, t.exit_ts.date()


def test_splits_dividends_and_new_tickers_change_nothing():
    plain, (symbol, day) = walk(World())[0], night_owned(World())
    split, paid, renamed = World(), World(), World()
    split.split[day, symbol] = 2.0
    state = walk(split)[0]
    assert state["daily_equity"][-1][1] == pytest.approx(plain["daily_equity"][-1][1], rel=2e-3)     # share rounding
    paid.paid[day, symbol] = 1.0
    i = DAYS.index(day) - FIRST
    qty = next(t["qty"] for t in plain["trades"] if t["symbol"] == symbol and t["exit_ts"].startswith(day.isoformat()))
    assert walk(paid, last=day)[0]["daily_equity"][i][1] == pytest.approx(plain["daily_equity"][i][1] + qty, abs=1)
    renamed.renamed[symbol] = day                                                # sold under its old name, then unknown
    sold = [t for t in walk(renamed)[0]["trades"] if t["symbol"] == symbol]
    assert sold[-1] == next(t for t in plain["trades"] if t["symbol"] == symbol and t["exit_ts"].startswith(day.isoformat()))


def test_a_price_without_trading_is_no_price():
    """Signature Bank, March 2023: shut over the weekend, and on Monday the data still showed Friday's price."""
    symbol, day = night_owned(World())
    shut = World()
    for d in DAYS[DAYS.index(day):]:
        shut.no_volume.add((d, symbol))
    state, firm = walk(shut, last=DAYS[DAYS.index(day) + 12])
    lost = next(t for t in state["trades"] if t["exit_reason"] == "gone")
    assert lost["symbol"] == symbol and lost["exit_price"] == 0
    state, firm = walk(shut, last=day)
    assert symbol in firm.broker.positions and f"still held: {symbol}" in BARGAINS.status_markdown(state, firm)


def test_refuses_half_delivered_days_and_wrong_prices():
    day = DAYS[FIRST]
    half = World()
    half.missing = {(DAYS[FIRST - 1], s) for s in STOCKS[8:]}
    with pytest.raises(DataQualityError, match="half delivered"):
        walk(half, last=day)
    late = World()
    late.missing = {(day, s) for s in STOCKS[8:]}
    with pytest.raises(DataQualityError, match="prices for only"):
        walk(late, last=day)
    for kind, word in (("c", "closing"), ("o", "opening")):
        odd, (symbol, morning) = World(), night_owned(World())
        d = morning if kind == "o" else DAYS[DAYS.index(morning) - 1]
        odd.wrong[d, symbol, kind] = 10.0
        with pytest.raises(DataQualityError, match=f"the {word} price of {symbol} on {d} looks wrong"):
            walk(odd)


def test_refuses_changed_rules_and_missing_history():
    world, c = World(), cfg()
    state, _ = walk(world, last=DAYS[FIRST + 1])
    changed = cfg()
    changed.bargains.discount = 0.2
    with pytest.raises(DataQualityError, match="settings changed"):
        BARGAINS.advance(state, BargainMarket(world, None, c, STOCKS, DAYS[0], DAYS[-1]), changed)
    with pytest.raises(DataQualityError, match="does not include"):
        BARGAINS.advance(state, BargainMarket(world, None, c, STOCKS, DAYS[FIRST + 2] + timedelta(days=paper_auction.HISTORY_DAYS), DAYS[-1]), c)
    with pytest.raises(DataQualityError, match="sessions of price history before"):
        BARGAINS.advance(state, BargainMarket(world, None, c, STOCKS, DAYS[FIRST - 5] + timedelta(days=paper_auction.HISTORY_DAYS), DAYS[-1]), c)


DIRECTORY = "\n".join([
    "Nasdaq Traded|Symbol|Security Name|Listing Exchange|Market Category|ETF|Round Lot Size|Test Issue|Financial Status|CQS Symbol|NASDAQ Symbol|NextShares",
    "Y|AAPL|Apple Inc. - Common Stock|Q|Q|N|100|N|N||AAPL|N", "Y|BRK.B|Berkshire Hathaway Inc.|N| |N|100|N||BRK.B|BRK.B|N",
    "Y|SPY|SPDR S&P 500|P| |Y|100|N||SPY|SPY|N", "Y|ZVZZT|Test Stock|Q|Q|N|100|Y|N||ZVZZT|N",
    "Y|VXX|iPath Series B Short-Term Futures ETN|Z| |N|100|N||VXX|VXX|N", "Y|BAC$L|Bank of America Preferred|N| |N|100|N||BACpL|BAC-L|N",
    "File Creation Time: 1229202621:32|||||"])


def test_the_directory_gives_companies_only():
    assert parse_companies(DIRECTORY) == ["AAPL", "BRK.B"]


def test_command_line_is_idempotent_and_uses_completed_days_only(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(paper_auction, "companies", lambda web: STOCKS)
    short = cfg()
    monkeypatch.setattr(FirmConfig, "for_profile", classmethod(lambda cls, name, strategy: short))
    folder, world = tmp_path / "record", World()
    go = lambda today: BARGAINS.main(["--dir", str(folder)], world, object(), today)  # noqa: E731
    assert go(DAYS[FIRST + 1]) == 0
    state = json.loads((folder / "state.json").read_text())
    assert state["started"] == DAYS[FIRST].isoformat()                           # today is not finished yet
    status = (folder / "STATUS.md").read_text()
    assert "too early" in status and "locked" in status and "orders filled" in status and "$-" not in status
    before = (folder / "state.json").read_bytes()
    assert go(DAYS[FIRST + 1]) == 0 and "Nothing new" in capsys.readouterr().out
    assert (folder / "state.json").read_bytes() == before
    assert go(DAYS[60]) == 0
    assert json.loads((folder / "state.json").read_text()) == walk(World(), last=DAYS[59], config=short)[0]
    assert len((folder / "daily.csv").read_text().splitlines()) == 1 + 20
    (folder / "state.json").unlink()
    assert go(DAYS[60]) == 4                                                     # never restarts over a record


def test_a_short_company_list_or_no_answer_stops_the_run(tmp_path, capsys):
    class Web:
        def fetch(self, url):
            return DIRECTORY.encode()
    assert BARGAINS.main(["--dir", str(tmp_path / "r")], World(), Web(), DAYS[50]) == 1
    assert "does not look right" in capsys.readouterr().err and not (tmp_path / "r").exists()


def test_official_auction_prints_only():
    page = {"auctions": {"A": [{"d": "2024-06-03", "o": [{"p": 9.0, "s": 5, "c": "Q"}, {"p": 1.0, "s": 999}],
                                "c": [{"p": 10.0, "s": 50, "c": "6"}, {"p": 11.0, "s": 60, "c": "M"}, {"p": 2.0, "s": 9999, "c": "X"}]}]}}
    client, asked = AlpacaClient("k", "s"), []
    client.get = lambda path, params: asked.append(params) or page
    got = client.auctions(["A"], MONDAY, MONDAY, OFFICIAL, asof=MONDAY)
    assert got == {"o": {(MONDAY, "A"): 9.0}, "c": {(MONDAY, "A"): 11.0}} and asked[0]["asof"] == "2024-06-03"


def test_the_main_command_points_to_the_desks_own_program(capsys):
    with pytest.raises(SystemExit):
        main(["--strategy", "bargains"])
    assert "tradingfirm.paper_bargains" in capsys.readouterr().err
