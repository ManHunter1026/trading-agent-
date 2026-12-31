"""The small-account desk: larger positions, own money only, and a record that can't be rewritten."""
import json
from dataclasses import replace

import pytest

from test_closing import DATA, FakeClient
from tradingfirm import paper_small
from tradingfirm.closing import BILLS, FUNDS, Late
from tradingfirm.config import ClosingConfig, GuardConfig
from tradingfirm.data.validation import DataQualityError
from tradingfirm.paper_small import SmallConfig, SmallDesk, advance, fingerprint, run, status_markdown

GUARD = GuardConfig(kill_switch_file="")


def desk_with(want, cfg=SmallConfig(), n=210):
    """A desk whose rules ask for `want[day]`, whatever the prices are."""
    desk = SmallDesk(cfg, GUARD)
    for s in DATA[:n]:
        desk.learn(s)
    days = iter(want)
    desk.wanted = lambda view: {**dict.fromkeys(FUNDS, 0.0), **next(days)}
    return desk


def flat(session, close=100.0, late=100.0, **more):
    return replace(session, close={**dict.fromkeys(FUNDS, close), BILLS: 90.0}, late=dict.fromkeys(FUNDS, Late(late, late, late)), **more)


def test_one_trade_worked_out_by_hand():
    desk = desk_with([{"SPY": 1.0}, {"SPY": 1.0}, {}])
    desk.run_day(flat(DATA[210]))
    assert desk.cash == 0 and desk.holdings["SPY"].shares == pytest.approx(500 * 0.9998 / 100)
    desk.run_day(flat(DATA[211], close=104.0))                                   # nothing changed: no trade
    assert desk.equity() == pytest.approx(4.999 * 104) and not desk.trades
    desk.run_day(flat(DATA[212], close=110.0, late=108.0))                       # filled at the close, not at the price seen
    assert desk.equity() == desk.cash == pytest.approx(4.999 * 110 * 0.9998 - 0.02)
    [trade] = desk.trades
    assert trade.pnl == pytest.approx(desk.cash - 500) and not desk.holdings


def test_sales_pay_for_purchases_and_nothing_is_borrowed():
    desk = desk_with([{"SPY": 0.6, "QQQ": 0.4}, {"SPY": 0.2, "TLT": 0.8}])
    desk.run_day(flat(DATA[210]))
    desk.run_day(flat(DATA[211], close=95.0))                                    # the sales bring less than expected
    assert set(desk.holdings) == {"SPY", "TLT"} and desk.cash == pytest.approx(0, abs=1e-9)
    assert desk.holdings["SPY"].shares * 100 == pytest.approx(0.2 * 499.9)         # sized with the price seen before the close
    assert sorted(t.symbol for t in desk.trades) == ["QQQ", "SPY"]
    assert sum(t.pnl for t in desk.trades) + desk.holdings["SPY"].shares * 95 - desk.holdings["SPY"].paid \
        + desk.holdings["TLT"].shares * 95 - desk.holdings["TLT"].paid == pytest.approx(desk.equity() - 500)


def test_split_and_dividend_change_no_value():
    desk = desk_with([{"SPY": 1.0}, {"SPY": 1.0}, {}])
    desk.run_day(flat(DATA[210]))
    desk.run_day(flat(DATA[211], close=49.0, late=49.0, split={"SPY": 2.0}, dividend={"SPY": 1.0}))
    assert desk.equity() == pytest.approx(4.999 * 100)
    assert desk.closes["SPY"][-2] == 50.0                                        # older prices are in today's shares
    desk.run_day(flat(DATA[212], close=49.0, late=49.0))
    assert desk.trades[0].pnl == pytest.approx(desk.equity() - 500)


def test_rules_are_added_up_but_never_beyond_all_the_money():
    desk = run(DATA, DATA[299].day, SmallConfig(), guard=GUARD)
    assert len(desk.trades) > 20 and desk.halted == ""
    assert sum(t.pnl for t in desk.trades) + sum(h.shares * desk.price[f] - h.paid for f, h in desk.holdings.items()) \
        == pytest.approx(desk.equity() - 500)
    desk, most = SmallDesk(SmallConfig(), GUARD), 0.0
    for s in DATA[:300]:
        desk.learn(s)
    for s in DATA[300:]:
        desk.run_day(s)
        most = max(most, sum(desk.share.values()))
        assert desk.cash >= -1e-9 and sum(desk.share.values()) <= 1 + 1e-9
    assert most == pytest.approx(1)


def test_shares_are_the_closing_desks_shares_added_up():
    one = {name: run(DATA[:360], DATA[299].day, SmallConfig(rules=ClosingConfig(rules=[name])), guard=GUARD).share
           for name in ClosingConfig().rules}
    total = {f: sum(share[f] for share in one.values()) for f in FUNDS}
    cap = max(sum(total.values()), 1)
    assert run(DATA[:360], DATA[299].day, SmallConfig(), guard=GUARD).share == pytest.approx({f: x / cap for f, x in total.items()})


def test_brake_and_kill_switch_sell_everything_for_good(tmp_path):
    desk = desk_with([{"SPY": 1.0}, {"SPY": 1.0}, {"SPY": 1.0}, {"SPY": 1.0}])
    for s in (flat(DATA[210]), flat(DATA[211], close=70.0, late=90.0), flat(DATA[212], close=70.0, late=70.0), flat(DATA[213])):
        desk.run_day(s)
    assert desk.halted == "drawdown_brake" and not desk.holdings and len(desk.trades) == 1
    switch = tmp_path / "STOP"
    switch.touch()
    desk = run(DATA[:310], DATA[299].day, SmallConfig(), guard=GuardConfig(kill_switch_file=str(switch)))
    switch.unlink()
    for s in DATA[310:360]:
        desk.run_day(s)
    assert desk.halted == "manual_kill_switch" and not desk.holdings and not desk.trades      # removing the file restarts nothing


@pytest.mark.parametrize("chunks", [[300, 301, 305, 340, 420], [300, 420]])
def test_daily_runs_match_one_continuous_run(chunks):
    state = None
    for n in chunks:
        state, desk = advance(state, DATA[:n], SmallConfig())
        state = json.loads(json.dumps(state, default=str))
    whole = run(DATA, DATA[298].day, SmallConfig())
    assert desk.equity() == pytest.approx(whole.equity()) and desk.daily_equity == pytest.approx(whole.daily_equity)
    assert len(desk.trades) == len(whole.trades) and desk.benchmark == pytest.approx(whole.benchmark)


def test_refuses_changed_rules_and_short_history():
    state, _ = advance(None, DATA[:300], SmallConfig())
    with pytest.raises(DataQualityError, match="settings changed"):
        advance(state, DATA[:301], SmallConfig(cost_bps=1.0))
    with pytest.raises(DataQualityError, match="last processed day"):
        advance(state, DATA[:200], SmallConfig())
    with pytest.raises(DataQualityError, match="price history"):
        advance(None, DATA[:100], SmallConfig())


def test_the_live_record_still_fits():
    """Its settings are frozen. If this fails, the daily record would stop: undo the change."""
    assert fingerprint(SmallConfig()) == "c8f156cf750f658e84363c39d710d7a0c8ec3fb147fa5d3452593b98a3d537d5"


def test_command_line_is_idempotent_and_never_restarts(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    folder, client = tmp_path / "small", FakeClient()
    go = lambda today: paper_small.main(["--dir", str(folder)], client, today)  # noqa: E731
    assert go(DATA[300].day) == 0
    before = (folder / "state.json").read_bytes()
    assert go(DATA[300].day) == 0 and "Nothing new" in capsys.readouterr().out
    assert (folder / "state.json").read_bytes() == before
    assert go(DATA[330].day) == 0
    assert len((folder / "daily.csv").read_text().splitlines()) == 1 + 31
    status = (folder / "STATUS.md").read_text()
    assert "too early" in status and "Value of $500" in status and "locked" in status
    (folder / "state.json").unlink()
    assert go(DATA[330].day) == 4
    assert paper_small.main(["--test-from", DATA[300].day.isoformat()], client, DATA[-1].day) == 0
    assert "SPY held" in capsys.readouterr().out


def test_status_of_a_halted_desk():
    desk = desk_with([{"SPY": 1.0}, {}])
    desk.run_day(flat(DATA[210]))
    desk.halted = "drawdown_brake"
    desk.run_day(flat(DATA[211], close=60.0, late=60.0))
    page = status_markdown({"started": "2027-01-04", "last_session": "2027-01-05"}, desk)
    assert "HALTED (drawdown brake)" in page and "below that range" in page and "won 0" in page
