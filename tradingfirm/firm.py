"""The trading firm: wires the desks to one bus and drives the session clock.

Per bar, in order:
  1. Execution  - broker fills orders queued last bar (at this bar's open),
                  then checks stops/targets.  -> fill, trade
  2. Data desk  - publishes a snapshot per symbol. -> snapshot
  3. Analysts   - react to snapshots.               -> signal
  4. PM         - turns consensus into ideas.        -> proposal
  5. Risk       - approves/sizes/vetoes.             -> risk_decision, order
  6. Execution  - queues approved orders for the next bar.
  7. Compliance - marks equity; risk checks the daily kill switch; a human can
                  halt everything by creating the KILL_SWITCH file.
End of session: everything is flattened (a day-trading desk holds nothing overnight).
"""
from __future__ import annotations

import os
from collections.abc import Iterable
from datetime import date
from pathlib import Path

from .agents import (ALL_ANALYSTS, ComplianceOfficer, DataDesk, ExecutionTrader,
                     PortfolioManager, RiskManager, SLOW_ANALYSTS)
from .brokers import PaperBroker
from .bus import MessageBus
from .config import FirmConfig
from .data.feeds import Session


class TradingFirm:
    def __init__(self, cfg: FirmConfig, journal_path: str | Path | None = None, broker=None):
        self.cfg = cfg
        self.bus = MessageBus(journal_path)
        self.broker = broker or PaperBroker(cfg.broker)
        self.data_desk = DataDesk(self.bus, cfg.strategy)
        weights = cfg.strategy.analyst_weights
        available = {a.name: a for a in (*ALL_ANALYSTS, *SLOW_ANALYSTS)}
        if unknown := set(weights) - set(available):
            raise ValueError(f"unknown analysts in analyst_weights: {sorted(unknown)}")
        self.analysts = [a(self.bus, cfg.strategy) for name, a in available.items() if name in weights]
        self.pm = PortfolioManager(self.bus, cfg.strategy)
        self.risk = RiskManager(self.bus, cfg.risk, self.broker)
        self.execution = ExecutionTrader(self.bus, self.broker, cfg.guard)
        self._kill_announced = False
        self.compliance = ComplianceOfficer(self.bus, cfg.gate, self.broker.equity())

    @property
    def desks(self):
        return [self.data_desk, *self.analysts, self.pm, self.risk, self.execution, self.compliance]

    def manual_kill_switch(self) -> bool:
        """A human can stop the firm at any moment by creating the kill-switch file.
        Trading stays halted while the file exists."""
        path = self.cfg.guard.kill_switch_file
        active = bool(path) and os.path.exists(path)
        if active and not self._kill_announced:
            self.bus.publish("risk_alert", {"event": "manual_kill_switch", "file": path}, "firm")
            self._kill_announced = True
        elif not active:
            self._kill_announced = False
        return active

    def run_session(self, day, steps) -> None:
        n = len(steps)
        self.data_desk.start_session(n)
        self.risk.start_session(n)
        for i, bars in enumerate(steps):
            self.risk.set_clock(i)
            if self.manual_kill_switch():      # checked first, before any decision this minute
                self.risk.halted = True
            for bar in bars.values():
                self.execution.on_bar(bar)
            for bar in bars.values():
                self.data_desk.on_bar(bar)
            last_bar = i == n - 1
            if not last_bar:
                self.pm.decide(self.broker.positions,
                               {o.symbol for o in self.broker.pending})
            self.risk.check_kill_switch()
            if last_bar or (self.risk.halted and (self.broker.positions or self.broker.pending)):
                self.execution.flatten_all(bars, "eod_flat" if last_bar else "kill_switch")
            self.compliance.mark(self.broker.equity())
        assert not self.broker.positions, "positions left open overnight"
        self.compliance.close_day(day, self.broker.equity())

    def watch_session(self, steps) -> None:
        """Learn from a day without trading it."""
        self.data_desk.start_session(len(steps))
        for bars in steps:
            for bar in bars.values():
                self.data_desk.on_bar(bar)
        self.pm.forget()

    def run(self, feed: Iterable[Session], on_day=None, trade_from: date | None = None) -> dict:
        try:
            for day, steps in feed:
                if steps and trade_from and day < trade_from:
                    self.watch_session(steps)
                elif steps:
                    self.run_session(day, steps)
                    if on_day:
                        on_day(day, self)
        finally:
            self.bus.close()
        return self.compliance.metrics()
