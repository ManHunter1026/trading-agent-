"""Security and safety guardrails. Fake secrets are assembled at runtime so this
file itself never looks like it contains one."""
import io
import json
import os
import stat
import urllib.error
from datetime import date, datetime, timedelta

import pytest

from tradingfirm import security
from tradingfirm.agents.execution import ExecutionTrader
from tradingfirm.brokers import PaperBroker
from tradingfirm.bus import MessageBus
from tradingfirm.config import BrokerConfig, FirmConfig, GuardConfig
from tradingfirm.data import CSVFeed, DataQualityError, SyntheticFeed
from tradingfirm.data.alpaca import AlpacaClient, AlpacaError, download_csv, manifest_path_for
from tradingfirm.firm import TradingFirm
from tradingfirm.models import Bar, Order, Side
from tradingfirm.run import main as run_main

T0 = datetime(2026, 1, 5, 10, 0)
FAKE_KEY = "PK" + "TESTONLY" + "ABCDEFGH1234"
FAKE_SECRET = "s3cr3t" + "Value" * 6


# ---- secrets ---------------------------------------------------------------
def test_scanner_flags_keys_but_not_placeholders():
    assert security.scan_text(f"key = {FAKE_KEY}")
    assert security.scan_text(f"APCA_API_SECRET_KEY={FAKE_SECRET}")
    assert not security.scan_text("APCA_API_SECRET_KEY=your-paper-secret")


def test_repository_contains_no_secrets():
    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    files = [p for p in security.tracked_files(root) if p.is_file()]
    assert security.scan_files(files) == {}


def test_errors_and_repr_never_show_keys():
    body = f'{{"message": "bad key {FAKE_SECRET}"}}'.encode()
    err = urllib.error.HTTPError("u", 401, "Unauthorized", {}, io.BytesIO(body))
    client = AlpacaClient(FAKE_KEY, FAKE_SECRET, opener=lambda *a, **k: (_ for _ in ()).throw(err))
    with pytest.raises(AlpacaError) as exc:
        list(client.iter_bars(["X"], date(2025, 1, 2), date(2025, 1, 2)))
    assert FAKE_SECRET not in str(exc.value) and "[REDACTED]" in str(exc.value)
    assert FAKE_KEY not in repr(client) and FAKE_SECRET not in repr(client)


# ---- network ---------------------------------------------------------------
@pytest.mark.parametrize("url", ["http://data.alpaca.markets/v2/stocks/bars",
                                 "https://evil.example.com/v2/stocks/bars",
                                 "https://data.alpaca.markets.evil.com/v2"])
def test_keys_only_go_to_alpaca_over_https(url):
    with pytest.raises(ValueError):
        AlpacaClient(FAKE_KEY, FAKE_SECRET, base_url=url)


def test_redirects_are_refused():
    err = urllib.error.HTTPError("u", 302, "Found", {"Location": "https://evil.example"}, io.BytesIO(b""))
    client = AlpacaClient("i", "s", opener=lambda *a, **k: (_ for _ in ()).throw(err))
    with pytest.raises(AlpacaError, match="redirect"):
        list(client.iter_bars(["X"], date(2025, 1, 2), date(2025, 1, 2)))


def test_unrequested_symbols_and_garbage_responses_are_refused():
    page = {"bars": {"EVIL": [{"t": "2025-01-02T14:30:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}]}}
    client = AlpacaClient("i", "s", opener=lambda *a, **k: io.BytesIO(json.dumps(page).encode()))
    with pytest.raises(AlpacaError, match="not requested"):
        list(client.iter_bars(["X"], date(2025, 1, 2), date(2025, 1, 2)))
    client = AlpacaClient("i", "s", opener=lambda *a, **k: io.BytesIO(b"<html>"))
    with pytest.raises(AlpacaError, match="not JSON"):
        list(client.iter_bars(["X"], date(2025, 1, 2), date(2025, 1, 2)))


# ---- data integrity --------------------------------------------------------
def _write_csv(path, rows):
    path.write_text("symbol,timestamp,open,high,low,close,volume\n" + "\n".join(rows) + "\n")


def _good_rows(n, sym="AAA"):
    return [f"{sym},2025-01-02T{9 + (30 + i) // 60:02d}:{(30 + i) % 60:02d}:00,100,101,99,100.5,1000"
            for i in range(n)]


def test_bad_rows_are_skipped_and_counted(tmp_path):
    f = tmp_path / "bars.csv"
    rows = _good_rows(300) + [
        "AAA,2025-01-02T15:00:00,100,99,101,100,10",      # low above high
        "AAA,2025-01-02T09:30:00,100,101,99,100.5,1000",  # duplicate
    ]
    _write_csv(f, rows)
    feed = CSVFeed(f)
    sessions = list(feed)
    assert len(sessions[0][1]) == 300
    assert feed.rejected == {"low above high": 1, "duplicate bar": 1}


def test_mostly_bad_file_is_refused(tmp_path):
    f = tmp_path / "bars.csv"
    _write_csv(f, _good_rows(10) + ["AAA,2025-01-02T15:00:00,-5,1,1,1,1"] * 5
               + ["=CMD(),2025-01-02T15:01:00,1,1,1,1,1"])
    with pytest.raises(DataQualityError):
        list(CSVFeed(f))


def test_tampered_download_is_refused(tmp_path, monkeypatch):
    def page(*a, **k):
        bars = [{"t": f"2025-01-02T14:{30 + m}:00Z", "o": 100, "h": 101, "l": 99, "c": 100, "v": 5}
                for m in range(20)]
        return io.BytesIO(json.dumps({"bars": {"AAA": bars}}).encode())
    out = tmp_path / "data" / "bars.csv"
    download_csv(AlpacaClient("i", "s", opener=page), ["AAA"], date(2025, 1, 2), date(2025, 1, 2), out)
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
    assert json.loads(manifest_path_for(out).read_text())["sha256"] == security.sha256_file(out)

    reports = tmp_path / "reports"
    assert run_main(["--csv", str(out), "--out", str(reports)]) == 0
    with out.open("a") as f:
        f.write("AAA,2025-01-02T15:00:00,1,1,1,1,1\n")
    assert run_main(["--csv", str(out), "--out", str(reports)]) == 4


def test_reports_are_private_and_formula_safe(tmp_path):
    assert security.csv_safe("=HYPERLINK(\"x\")").startswith("'")
    assert security.csv_safe("AAPL") == "AAPL"
    out = tmp_path / "reports"
    assert run_main(["--days", "1", "--out", str(out)]) == 0
    run_dir = next(out.iterdir())
    assert stat.S_IMODE(os.stat(run_dir).st_mode) == 0o700
    for f in run_dir.iterdir():
        assert stat.S_IMODE(os.stat(f).st_mode) == 0o600


# ---- trading safety --------------------------------------------------------
def _exec(guard=None):
    b = PaperBroker(BrokerConfig(starting_cash=100_000, commission_per_share=0, slippage_bps=0))
    b.last_price["X"] = 100.0
    bus = MessageBus()
    rejects = []
    bus.subscribe("guard_reject", rejects.append)
    return ExecutionTrader(bus, b, guard or GuardConfig()), b, rejects


def test_fat_finger_orders_are_blocked():
    ex, b, rejects = _exec()
    ex.route(Order("X", Side.BUY, 20_000, T0))                 # above hard share cap
    ex.route(Order("X", Side.BUY, 300, T0))                    # $30k > 25% of equity
    assert len(rejects) == 2 and not b.pending
    ex.route(Order("X", Side.BUY, 200, T0))                    # $20k is fine
    assert len(b.pending) == 1


def test_order_rate_brake_but_exits_always_allowed():
    ex, b, rejects = _exec(GuardConfig(max_orders_per_minute=3))
    for i in range(5):
        ex.route(Order(f"X", Side.BUY, 1, T0 + timedelta(seconds=i)))
    assert len(b.pending) == 3 and len(rejects) == 2
    b.process_bar(Bar("X", T0, 100, 100, 100, 100, 1))         # fills 3 shares
    for _ in range(3):                                         # still inside the minute
        ex.route(Order("X", Side.SELL, 1, T0 + timedelta(seconds=30)))
    assert len(b.pending) == 3                                 # exits not rate-limited


def test_kill_switch_file_halts_and_flattens(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "KILL_SWITCH").write_text("stop")
    firm = TradingFirm(FirmConfig())
    firm.run(SyntheticFeed(["AAA", "BBB"], days=2, seed=1))
    assert firm.bus.counts["order_submitted"] == 0
    assert firm.compliance.trades == []
