"""The closing desk: the published rules, honest fills, own money only, and a record that can't be rewritten."""
import json
import random
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from tradingfirm import paper_close, paper_day
from tradingfirm.closing import (BILLS, BOND_FUNDS, FUNDS, RULES, STOCK_FUNDS, ClosingFirm, Late, Session, View, cutler_rsi,
                                 wilder_rsi)
from tradingfirm.config import FirmConfig
from tradingfirm.data.alpaca import AlpacaClient, AlpacaError, session_close
from tradingfirm.data.holidays import holidays, is_session, sessions_left_in_month
from tradingfirm.data.validation import DataQualityError
from tradingfirm.models import Bar
from tradingfirm.run import main


def cfg():
    c = FirmConfig.for_profile("india_lrs", "closing")
    c.guard.kill_switch_file = ""
    return c


def market(n, seed=5, start=date(2022, 1, 3)):
    """Real session dates, invented prices that swing enough for every rule to trade."""
    rng, day, out = random.Random(seed), start, []
    price = {f: 100.0 + 40 * i for i, f in enumerate(FUNDS)}
    while len(out) < n:
        if is_session(day):
            late, close, mood = {}, {}, rng.gauss(0.0006, 0.009)
            for f in FUNDS:
                was = price[f]
                now = was * (1 + mood + rng.gauss(0, 0.004))
                high, low = max(was, now) * (1 + abs(rng.gauss(0, 0.002))), min(was, now) * (1 - abs(rng.gauss(0, 0.002)))
                late[f], close[f] = Late(high, low, now), now * (1 + rng.gauss(0, 0.0008))
                price[f] = close[f]
            close[BILLS] = 90 * 1.00016 ** len(out)                              # bills that pay 4% a year
            out.append(Session(day, close, late))
        day += timedelta(days=1)
    return out


DATA = market(420)


def run(data, n=300, config=None):
    """Learn from the first n sessions, trade the rest."""
    firm = ClosingFirm(config or cfg())
    for s in data[:n]:
        firm.learn(s)
    for s in data[n:]:
        firm.run_day(s)
    return firm


def through_json(state):
    return json.loads(json.dumps(state, default=str))


# ---- the rules ------------------------------------------------------------
def test_rsi_by_hand():
    assert cutler_rsi([50, 100, 101, 99], 98, 3) == pytest.approx(25)            # moves +1 -2 -1
    assert wilder_rsi([100, 101, 99], 100, 2) == pytest.approx(100 - 100 / (1 + 0.75 / 0.5))
    assert cutler_rsi([1, 2, 3], 4, 3) == wilder_rsi([1, 2, 3], 4, 2) == 100


def ask(rule, closes, late, memory=0, left=9):
    return RULES[rule][0](cfg().closing, View({"SPY": closes}, {"SPY": late}, left), "SPY", memory)


def test_panic_buys_only_near_the_low():
    assert ask("panic", [], Late(110, 100, 102)) == (0, 1.0)
    assert ask("panic", [], Late(110, 100, 102.1)) == (0, 0.0)
    assert ask("panic", [], Late(100, 100, 100)) == (0, 0.0)                     # a day without a range says nothing


def test_panic_rsi_waits_for_the_bounce():
    falling = [100, 98, 96, 94]
    assert ask("panic_rsi", falling, Late(95, 92, 92.5)) == (1, 1.0)
    assert ask("panic_rsi", falling, Late(95, 92, 94.5)) == (0, 0.0)             # bounced: no new trade
    assert ask("panic_rsi", falling, Late(95.2, 93, 94.5), memory=1) == (1, 0.0)  # still on, but high in the range
    assert ask("panic_rsi", falling, Late(97, 92, 94.4), memory=1) == (1, 1.0)
    assert ask("panic_rsi", falling, Late(110, 92, 99), memory=1) == (0, 0.0)    # RSI above 40


def test_rsi25_buys_dips_in_two_halves_only_above_the_trend():
    rising = [100 + i * 0.2 for i in range(220)]
    top = rising[-1]
    small, deep = [*rising, top - 0.5], [*rising, top - 1, top - 2]
    assert ask("rsi25", small, Late(0, 0, top - 1.56)) == (1, 0.5)
    assert ask("rsi25", deep, Late(0, 0, top - 3)) == (2, 1.0)
    assert ask("rsi25", deep, Late(0, 0, top - 3), memory=1) == (2, 1.0)
    assert ask("rsi25", deep, Late(0, 0, 90)) == (0, 0.0)                        # below the 200-day average
    assert ask("rsi25", deep, Late(0, 0, 90), memory=2) == (2, 1.0)              # but no reason to sell
    assert ask("rsi25", deep, Late(0, 0, top + 5), memory=2) == (0, 0.0)


def test_month_end_bonds_hold_three_sessions():
    assert [ask("month_end_bonds", [], None, left=n)[1] for n in (4, 3, 2, 1, 0)] == [0, 1, 1, 1, 0]


# ---- the desk -------------------------------------------------------------
def test_every_fill_is_the_official_close_and_nothing_is_borrowed():
    firm = ClosingFirm(cfg())
    for s in DATA[:300]:
        firm.learn(s)
    for s in DATA[300:]:
        firm.run_day(s)
        assert sum(d.broker.cash for d in firm.desks) >= 0 and firm.exposure() <= 1
    close = {s.day: s.close for s in DATA}
    trades = firm.compliance.trades
    assert {t.exit_reason for t in trades} == set(RULES) and len(trades) > 60
    for t in trades:
        assert t.direction == 1 and t.exit_ts > t.entry_ts and t.exit_ts.time() == session_close(t.exit_ts.date())
        assert t.exit_price == pytest.approx(close[t.exit_ts.date()][t.symbol] * 0.9999)
        if t.exit_reason != "rsi25":                                             # that one may buy twice
            assert t.entry_price == pytest.approx(close[t.entry_ts.date()][t.symbol] * 1.0001)
    open_profit = sum(p.qty * (d.broker.last_price[f] - p.avg_price) - p.entry_fees
                      for d in firm.desks for f, p in d.broker.positions.items())
    interest = sum(d.interest for d in firm.desks)
    assert interest > 0 and firm.equity() == pytest.approx(100_000 + sum(t.pnl for t in trades) + open_profit + interest)


def test_orders_use_the_price_before_the_close_not_the_close():
    s = DATA[300]
    late = {f: Late(110, 100, 109) if f in STOCK_FUNDS else s.late[f] for f in FUNDS}
    calm = replace(s, late=late, close={**s.close, "SPY": 100.0})                # it only collapses in the auction
    assert not run([*DATA[:300], calm]).desks[0].broker.positions
    panic = replace(s, late={**late, "SPY": Late(110, 100, 101)}, close={**s.close, "SPY": 109.0})
    position = run([*DATA[:300], panic]).desks[0].broker.positions["SPY"]
    assert position.qty == int(100_000 / 4 / 5 / 101) and position.avg_price == pytest.approx(109 * 1.0001)


def test_split_changes_nothing_and_dividend_is_counted():
    plain = run(DATA)
    day = next(i for i in range(330, 420) if any("SPY" in d.broker.positions for d in run(DATA[:i]).desks))
    halved = []
    for i, s in enumerate(DATA):
        k = 2.0 if i >= day else 1.0
        halved.append(replace(s, close={**s.close, "SPY": s.close["SPY"] / k},
                              late={**s.late, "SPY": Late(*(x / k for x in s.late["SPY"]))},
                              split={"SPY": 2.0} if i == day else {}))
    split = run(halved)
    assert split.equity() == pytest.approx(plain.equity(), rel=2e-4)             # only share rounding differs
    assert split.compliance.benchmark_equity[-1] == pytest.approx(plain.compliance.benchmark_equity[-1])

    paid = [replace(s, dividend={"SPY": 3.0}) if i == day else s for i, s in enumerate(DATA)]
    shares = sum(d.broker.positions["SPY"].qty for d in run(DATA[:day]).desks if "SPY" in d.broker.positions)
    a, b = run(DATA[:day + 1]), run(paid[:day + 1])
    assert b.equity() == pytest.approx(a.equity() + 3 * shares)
    late = run(paid)
    open_profit = sum(p.qty * (d.broker.last_price[f] - p.avg_price) - p.entry_fees
                      for d in late.desks for f, p in d.broker.positions.items())
    interest = sum(d.interest for d in late.desks)
    assert late.equity() == pytest.approx(100_000 + sum(t.pnl for t in late.compliance.trades) + open_profit + interest)


def bills(data, daily, **dividend_on):
    """The same days with Treasury bills that move by `daily`, a list or one number."""
    out, price = [], 90.0
    for i, s in enumerate(data):
        price *= 1 + (daily[i] if isinstance(daily, list) else daily)
        out.append(replace(s, close={**s.close, BILLS: price}))
    return out


def test_idle_money_earns_bill_interest_worked_out_by_hand():
    alone = cfg()
    alone.closing.rules = ["month_end_bonds"]
    quiet = next(i for i in range(300, 330) if sessions_left_in_month(DATA[i].day) > 6)
    desk = run(bills(DATA, 0.0002)[:quiet + 3], n=quiet, config=alone).desks[0]
    first = 100_000 * (1 - 0.0001)                                               # day 1: all money moves in
    second = first * 1.0002                                                      # then it stays and grows
    third = second * 1.0002
    assert not desk.broker.positions and desk.broker.cash == desk.parked == pytest.approx(third, abs=1e-3)
    assert desk.interest == pytest.approx(third - 100_000, abs=1e-3)

    paid = bills(DATA, 0.0002)
    paid[quiet + 1] = replace(paid[quiet + 1], close={**paid[quiet + 1].close, BILLS: paid[quiet].close[BILLS] / 2},
                              split={BILLS: 2.0}, dividend={BILLS: paid[quiet].close[BILLS] / 2 * 0.0002})
    again = run(paid[:quiet + 2], n=quiet, config=alone).desks[0]                # the same day, paid out, with a split
    assert again.broker.cash == pytest.approx(second, abs=1e-3)


def test_bills_wait_for_a_yield_worth_the_cost_and_know_only_the_past():
    poor = run(bills(DATA, 0.00003))                                             # 0.8% a year
    assert all(d.interest == d.parked == 0 for d in poor.desks)
    jump = [0.0] * 310 + [0.003] + [0.0] * 200                                   # pays 1.2% a year only once day 310 is over
    before, after = (run(bills(DATA, jump)[:n]) for n in (311, 312))
    assert all(d.parked == 0 for d in before.desks) and sum(d.parked for d in after.desks) > 0
    off = cfg()
    off.closing.bills = False
    assert all(d.interest == d.parked == 0 for d in run(DATA, config=off).desks)


def test_bills_change_neither_the_trades_nor_their_number():
    with_bills, without = run(DATA), run(bills(DATA, 0.0))
    key = lambda firm: [(t.symbol, t.entry_ts, t.exit_ts, t.exit_reason) for t in firm.compliance.trades]  # noqa: E731
    assert key(with_bills) == key(without) and with_bills.equity() > without.equity()
    assert BILLS not in {t.symbol for t in with_bills.compliance.trades}


def crash(at, size):
    """Everything closes at its low the day before, then falls by `size` overnight."""
    def bad(s, k):
        close = {f: c * k for f, c in s.close.items()}
        return replace(s, close=close, late={f: Late(c * 1.03, c, c) for f, c in close.items()})
    return [*DATA[:at], bad(DATA[at], 0.95), *(bad(s, 0.95 * (1 - size)) for s in DATA[at + 1:])]


def test_brake_sells_everything_and_stays_out(tmp_path):
    firm = run(crash(305, 0.6)[:320])
    assert firm.halted == "drawdown_brake" and firm.exposure() == 0 and all(d.parked == 0 for d in firm.desks)
    last = max(t.exit_ts for t in firm.compliance.trades)
    assert last.date() == DATA[306].day
    assert not run(crash(305, 0.05)[:320]).halted

    switch = cfg()
    switch.guard.kill_switch_file = str(tmp_path / "STOP")
    (tmp_path / "STOP").write_text("")
    assert run(DATA[:310], config=switch).halted == "manual_kill_switch"


def test_one_rule_can_run_alone_and_unknown_rules_are_refused():
    alone = cfg()
    alone.closing.rules = ["month_end_bonds"]
    firm = run(DATA, config=alone)
    assert {t.symbol for t in firm.compliance.trades} == set(BOND_FUNDS)
    alone.closing.rules = ["crystal_ball"]
    with pytest.raises(ValueError, match="crystal_ball"):
        ClosingFirm(alone)


# ---- the record -----------------------------------------------------------
@pytest.mark.parametrize("chunks", [[1] * 100, [3, 1, 40, 56]])
def test_daily_runs_match_one_continuous_run(chunks):
    whole = run(DATA[:400], n=299)
    state, _ = paper_close.advance(None, DATA[:300], cfg())
    n = 300
    for c in chunks:
        n += c
        state, firm = paper_close.advance(through_json(state), DATA[n - c - 260:n], cfg())
    a, b = whole.compliance, firm.compliance
    assert n == 400 and state["started"] == DATA[299].day.isoformat()
    assert b.daily_equity == [(d, pytest.approx(e)) for d, e in a.daily_equity]
    assert b.benchmark_equity == pytest.approx(a.benchmark_equity)
    assert [(d.parked, d.interest) for d in firm.desks] == [pytest.approx((d.parked, d.interest)) for d in whole.desks]
    assert [(t.symbol, t.qty, t.entry_ts, t.exit_ts, t.pnl) for t in b.trades] == \
        [(t.symbol, t.qty, t.entry_ts, t.exit_ts, pytest.approx(t.pnl)) for t in a.trades]


def test_refuses_changed_rules_and_short_history():
    state, _ = paper_close.advance(None, DATA[:300], cfg())
    changed = cfg()
    changed.closing.panic_position = 0.1
    with pytest.raises(DataQualityError, match="settings changed"):
        paper_close.advance(state, DATA[:301], changed)
    with pytest.raises(DataQualityError, match="150 sessions of price history"):
        paper_close.advance(state, DATA[150:301], cfg())
    with pytest.raises(DataQualityError, match="does not include"):
        paper_close.advance(state, DATA[300:], cfg())


def test_the_live_record_of_the_index_desk_still_fits():
    """If this fails, a change here would stop the paper record that started on 2026-12-28."""
    marks = {p: paper_day.fingerprint(FirmConfig.for_profile(p, "index"))[:16] for p in ("uk_us", "india_lrs")}
    assert marks == {"uk_us": "5730ab56520ecede", "india_lrs": "c1ac613505f15f3a"}


# ---- prices ---------------------------------------------------------------
class FakeClient:
    """Serves DATA the way Alpaca does. SPY pays $1.50 on `paid`, QQQ splits 2 for 1 on `cut`."""

    def __init__(self, paid=None, cut=None, thin=None, no_auction=None, bad_auction=None, bad="all"):
        self.bad = bad
        self.paid, self.cut, self.thin, self.no_auction, self.bad_auction = paid, cut, thin, no_auction, bad_auction

    def traded(self, s, fund, x):
        return x / 2 if fund == "QQQ" and self.cut and s.day >= self.cut else x

    def iter_bars(self, symbols, start, end, adjustment, timeframe):
        assert symbols == [*FUNDS, BILLS] if timeframe == "1Day" else list(FUNDS)
        for s in DATA:
            for f in symbols if start <= s.day <= end else ():
                close = self.traded(s, f, s.close[f])
                if timeframe == "1Day":
                    k = 0.5 if f == "QQQ" and self.cut and s.day < self.cut and adjustment != "raw" else 1.0
                    if f == "SPY" and self.paid and s.day < self.paid and adjustment == "all":
                        before = [x for x in DATA if x.day < self.paid][-1].close["SPY"]
                        k *= 1 - 1.5 / before
                    yield Bar(f, datetime.combine(s.day, datetime.min.time()), close * k, close * k, close * k, close * k, 1)
                else:
                    end_at = datetime.combine(s.day, session_close(s.day))
                    late = Late(*(self.traded(s, f, x) for x in s.late[f]))
                    ts = datetime.combine(s.day, datetime.min.time()) + timedelta(hours=9.5)
                    while ts < end_at and not (self.thin == s.day and ts.hour >= 12):
                        if ts < end_at - timedelta(minutes=15):
                            yield Bar(f, ts, late.price, late.high, late.low, late.price, 1)
                        else:                              # the last 15 minutes must not be seen by the rules
                            yield Bar(f, ts, late.price, late.high * 2, late.low / 2, close * 1.0001, 1)
                        ts += timedelta(minutes=15)

    def closing_prices(self, symbols, start, end):
        return {(s.day, f): self.traded(s, f, s.close[f]) * (1.05 if s.day == self.bad_auction and self.bad in (f, "all") else 1)
                for s in DATA for f in symbols if start <= s.day <= end and s.day != self.no_auction}


def test_fetch_sees_only_the_day_so_far_and_finds_dividends_and_splits():
    half_day = next(i for i, s in enumerate(DATA) if s.day == date(2022, 11, 25))
    first, paid, cut = DATA[half_day - 3].day, DATA[half_day].day, DATA[half_day + 1].day
    got = paper_close.fetch(FakeClient(paid=paid, cut=cut), DATA[0].day, DATA[half_day + 2].day, first)
    assert [s.day for s in got] == [s.day for s in DATA[:half_day + 3]]
    for want, have in zip(DATA, got):
        assert have.late.keys() == (set(FUNDS) if have.day >= first else set())
        k = 0.5 if have.day >= cut else 1.0
        assert have.close["QQQ"] == pytest.approx(want.close["QQQ"] * k)
        if have.late:
            assert have.late["SPY"] == pytest.approx(want.late["SPY"])
            assert have.late["QQQ"] == pytest.approx([x * k for x in want.late["QQQ"]])
        assert have.dividend == ({"SPY": pytest.approx(1.5)} if have.day == paid else {})
        assert have.split == ({"QQQ": pytest.approx(2)} if have.day == cut else {})


def test_fetch_refuses_thin_days_and_odd_closing_prices():
    day, start, end = DATA[250].day, DATA[0].day, DATA[251].day
    with pytest.raises(DataQualityError, match="10 of 26 price bars"):
        paper_close.fetch(FakeClient(thin=day), start, end, day)
    with pytest.raises(DataQualityError, match="looks wrong"):
        paper_close.fetch(FakeClient(bad_auction=day), start, end, day)
    with pytest.raises(DataQualityError, match="Treasury-bill fund"):
        paper_close.fetch(FakeClient(bad_auction=day, bad=BILLS), start, end, day)
    got = paper_close.fetch(FakeClient(no_auction=day), start, end, day)         # then the last trade counts
    assert got[250].close["SPY"] == pytest.approx(DATA[250].close["SPY"] * 1.0001)


def test_command_line_is_idempotent_and_uses_completed_days_only(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    folder, client = tmp_path / "record", FakeClient()
    go = lambda today: paper_close.main(["--dir", str(folder)], client, today)  # noqa: E731
    assert go(DATA[300].day) == 0
    state = json.loads((folder / "state.json").read_text())
    assert state["started"] == DATA[299].day.isoformat()                         # today is not finished yet
    status = (folder / "STATUS.md").read_text()
    assert "too early" in status and "locked" in status and "Bonds at month end" in status
    assert "from Treasury bills" in status and "$-" not in status
    before = (folder / "state.json").read_bytes()
    assert go(DATA[300].day) == 0 and "Nothing new" in capsys.readouterr().out
    assert (folder / "state.json").read_bytes() == before
    assert go(DATA[330].day) == 0
    assert len((folder / "daily.csv").read_text().splitlines()) == 1 + 31
    whole = run(DATA[:330], n=299)
    assert json.loads((folder / "state.json").read_text())["daily_equity"][-1][1] == pytest.approx(whole.equity())
    (folder / "state.json").unlink()
    assert go(DATA[330].day) == 4                                                # never restarts over a record


def test_past_test_prints_and_saves_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert paper_close.main(["--test-from", DATA[300].day.isoformat()], FakeClient(), DATA[-1].day) == 0
    shown = capsys.readouterr().out
    assert all(rule in shown for rule in RULES) and "SPY held" in shown and not list(tmp_path.iterdir())


def test_closing_prices_takes_the_biggest_auction():
    pages = [{"auctions": {"SPY": [{"d": "2020-03-12", "c": [{"x": "T", "p": 250.0, "s": 100}, {"x": "P", "p": 248.11, "s": 9999}]}]},
              "next_page_token": "more"},
             {"auctions": {"SPY": [{"d": "2020-03-13", "o": [{"p": 1, "s": 1}]}], "EVIL": [{"d": "2020-03-13", "c": [{"p": 1, "s": 1}]}]}}]
    client = AlpacaClient("k", "s")
    client.get = lambda path, params: pages[1 if "page_token" in params else 0]
    assert client.closing_prices(["SPY"], date(2020, 3, 12), date(2020, 3, 13)) == {(date(2020, 3, 12), "SPY"): 248.11}
    client.get = lambda path, params: {"auctions": {"SPY": [{"d": "2020-03-12", "c": [{"x": "P"}]}]}}
    with pytest.raises(AlpacaError, match="malformed"):
        client.closing_prices(["SPY"], date(2020, 3, 12), date(2020, 3, 13))


def test_exchange_calendar():
    count = lambda y: sum(is_session(date(y, 1, 1) + timedelta(i)) for i in range(365 + (y % 4 == 0)))  # noqa: E731
    assert [count(y) for y in (2016, 2019, 2020, 2021, 2022, 2023, 2024)] == [252, 252, 253, 252, 251, 250, 252]
    assert {date(2024, 3, 29), date(2021, 4, 2), date(2022, 6, 20), date(2023, 1, 2)} <= set().union(
        *(holidays(y) for y in range(2021, 2025)))
    assert is_session(date(2021, 12, 31))                                        # New Year's Day 2022 was a Saturday
    assert [sessions_left_in_month(date(2024, 3, d)) for d in (22, 25, 26, 27, 28)] == [4, 3, 2, 1, 0]    # Good Friday


def test_the_main_command_points_to_the_closing_desks_own_program(capsys):
    with pytest.raises(SystemExit):
        main(["--strategy", "closing"])
    assert "tradingfirm.paper_close" in capsys.readouterr().err
