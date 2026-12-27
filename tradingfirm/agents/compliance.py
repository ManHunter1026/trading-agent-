"""Performance & compliance desk: keeps the books, computes the track record and
decides whether the record is good enough to even consider live trading."""
from __future__ import annotations

import math
from datetime import date

from ..bus import MessageBus
from ..config import GateConfig
from ..models import GateCheck, GateResult, Trade
from .base import Agent


def max_drawdown(equity_curve: list[float], starting_equity: float) -> float:
    peak, worst = starting_equity, 0.0
    for e in equity_curve:
        peak = max(peak, e)
        worst = max(worst, (peak - e) / peak if peak else 0.0)
    return worst


def compute_metrics(trades: list[Trade], equity_curve: list[float],
                    daily_equity: list[tuple[date, float]], starting_equity: float) -> dict:
    n = len(trades)
    wins = [t.pnl for t in trades if t.pnl > 0]
    losses = [t.pnl for t in trades if t.pnl <= 0]
    gross_win, gross_loss = sum(wins), -sum(losses)

    max_dd = max_drawdown(equity_curve, starting_equity)

    rets = []
    prev = starting_equity
    for _, e in daily_equity:
        rets.append(e / prev - 1)
        prev = e
    sharpe = 0.0
    if len(rets) > 1:
        mu = sum(rets) / len(rets)
        sd = math.sqrt(sum((r - mu) ** 2 for r in rets) / (len(rets) - 1))
        sharpe = mu / sd * math.sqrt(252) if sd else 0.0

    final = equity_curve[-1] if equity_curve else starting_equity
    exits: dict[str, int] = {}
    for t in trades:
        exits[t.exit_reason.split(":")[0]] = exits.get(t.exit_reason.split(":")[0], 0) + 1
    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": len(wins) / n if n else 0.0,
        "avg_win": gross_win / len(wins) if wins else 0.0,
        "avg_loss": -gross_loss / len(losses) if losses else 0.0,
        "profit_factor": gross_win / gross_loss if gross_loss else (math.inf if gross_win else 0.0),
        "expectancy": (gross_win - gross_loss) / n if n else 0.0,
        "net_pnl": final - starting_equity,
        "return_pct": (final / starting_equity - 1) * 100,
        "max_drawdown_pct": max_dd * 100,
        "sharpe_annualized": sharpe,
        "trading_days": len(daily_equity),
        "exit_reasons": exits,
        "final_equity": final,
    }


def evaluate_gate(m: dict, cfg: GateConfig) -> GateResult:
    checks = (
        GateCheck("win_rate", m["win_rate"], cfg.min_win_rate, m["win_rate"] >= cfg.min_win_rate),
        GateCheck("trades", m["trades"], cfg.min_trades, m["trades"] >= cfg.min_trades),
        GateCheck("trading_days", m["trading_days"], cfg.min_trading_days,
                  m["trading_days"] >= cfg.min_trading_days),
        GateCheck("profit_factor", m["profit_factor"], cfg.min_profit_factor,
                  m["profit_factor"] >= cfg.min_profit_factor),
        GateCheck("expectancy", m["expectancy"], cfg.min_expectancy,
                  m["expectancy"] > cfg.min_expectancy, ">"),
        GateCheck("max_drawdown_pct", m["max_drawdown_pct"], cfg.max_drawdown_pct,
                  m["max_drawdown_pct"] <= cfg.max_drawdown_pct, "<="),
    )
    if cfg.beat_benchmark:
        # Without benchmark data both checks fail: a missing yardstick must not unlock anything.
        ours, theirs = m["return_pct"], m.get("benchmark_return_pct")
        drop, their_drop = m["max_drawdown_pct"], m.get("benchmark_max_drawdown_pct")
        lead = 0.0 if theirs is None else ours - theirs
        checks += (GateCheck("lead_over_spy_pct", lead, 0.0, lead > 0, ">"),
                   GateCheck("drop_below_spy_pct", drop, their_drop or 0.0,
                             their_drop is not None and drop < their_drop, "<"))
    return GateResult(all(c.passed for c in checks), checks)


class ComplianceOfficer(Agent):
    name = "compliance"
    role = "Books, metrics, live-trading gate"

    def __init__(self, bus: MessageBus, cfg: GateConfig, starting_equity: float):
        super().__init__(bus)
        self.cfg = cfg
        self.starting_equity = starting_equity
        self.trades: list[Trade] = []
        self.equity_curve: list[float] = []
        self.daily_equity: list[tuple[date, float]] = []
        self.benchmark_equity: list[float] = []      # same money simply held in SPY, per day
        bus.subscribe("trade", self.trades.append)

    def mark(self, equity: float) -> None:
        self.equity_curve.append(equity)

    def close_day(self, day: date, equity: float) -> None:
        self.daily_equity.append((day, equity))
        self.publish("eod_report", {"date": day.isoformat(), "equity": round(equity, 2),
                                    "trades_to_date": len(self.trades)})

    def metrics(self) -> dict:
        m = compute_metrics(self.trades, self.equity_curve, self.daily_equity,
                            self.starting_equity)
        if self.benchmark_equity:
            start, curve = self.starting_equity, self.benchmark_equity
            m["benchmark_return_pct"] = (curve[-1] / start - 1) * 100
            m["benchmark_max_drawdown_pct"] = max_drawdown(curve, start) * 100
        return m

    def gate(self) -> GateResult:
        return evaluate_gate(self.metrics(), self.cfg)
