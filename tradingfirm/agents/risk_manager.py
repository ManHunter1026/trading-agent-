from __future__ import annotations

import math
from collections import Counter

from ..brokers.paper import PaperBroker
from ..bus import MessageBus
from ..config import RiskConfig
from ..models import Order, Proposal, RiskDecision, Side, Trade
from .base import Agent


class RiskManager(Agent):
    """Has veto power over every entry. Sizes positions so a stopped-out trade
    loses a fixed % of equity, enforces exposure and position-count limits, blocks
    new entries near the close, and halts the desk for the day past the daily
    loss limit. Exits are always approved."""
    name = "risk_manager"
    role = "Sizing, limits, kill switch"

    def __init__(self, bus: MessageBus, cfg: RiskConfig, account: PaperBroker):
        super().__init__(bus)
        self.cfg = cfg
        self.account = account          # read-only use: equity, positions, pending
        self.halted = False
        self.day_start_equity = account.equity()
        self.bar_index = 0
        self.session_len = 0
        self.day_buy_notional = 0.0
        self.day_entries: Counter[str] = Counter()
        bus.subscribe("proposal", self.review)
        bus.subscribe("trade", self._on_trade)

    def start_session(self, session_len: int) -> None:
        self.halted = False
        self.day_start_equity = self.account.equity()
        self.session_len = session_len
        self.day_buy_notional = 0.0
        self.day_entries.clear()

    def set_clock(self, bar_index: int) -> None:
        self.bar_index = bar_index

    def daily_loss_breached(self) -> bool:
        limit = self.day_start_equity * self.cfg.daily_loss_limit_pct / 100
        return self.account.equity() <= self.day_start_equity - limit

    def check_kill_switch(self) -> bool:
        """Returns True the first time the daily loss limit is breached."""
        if not self.halted and self.daily_loss_breached():
            self.halted = True
            self.publish("risk_alert", {"event": "daily_loss_limit",
                                        "equity": round(self.account.equity(), 2),
                                        "day_start_equity": round(self.day_start_equity, 2)})
            return True
        return False

    def _on_trade(self, trade: Trade) -> None:
        self.check_kill_switch()

    def review(self, p: Proposal) -> RiskDecision:
        decision = self._evaluate(p)
        self.publish("risk_decision", decision)
        if decision.approved:
            side = Side.BUY if p.direction > 0 else Side.SELL
            stop, target = (p.stop, p.target) if p.action == "enter" else (None, None)
            self.publish("order", Order(p.symbol, side, decision.qty, p.ts,
                                        f"{p.action}: {p.reason}"[:200], stop, target))
        return decision

    def _evaluate(self, p: Proposal) -> RiskDecision:
        acct = self.account
        if p.action == "exit":
            pos = acct.positions.get(p.symbol)
            if pos is None or acct.has_pending(p.symbol):
                return RiskDecision(p, False, reason="nothing to exit / exit already pending")
            return RiskDecision(p, True, abs(pos.qty), "exit approved")

        if self.halted:
            return RiskDecision(p, False, reason="desk halted: daily loss limit")
        if p.direction < 0 and not self.cfg.allow_short:
            return RiskDecision(p, False, reason="short selling not allowed for this account")
        if self.bar_index >= self.session_len - self.cfg.no_new_entries_last_bars:
            return RiskDecision(p, False, reason="too close to the close")
        if p.symbol in acct.positions or acct.has_pending(p.symbol):
            return RiskDecision(p, False, reason="already have exposure")
        limit = self.cfg.max_entries_per_symbol_per_day
        if limit and self.day_entries[p.symbol] >= limit:
            return RiskDecision(p, False, reason="daily entry limit for this symbol")
        open_count = len(set(acct.positions) | {o.symbol for o in acct.pending})
        if open_count >= self.cfg.max_open_positions:
            return RiskDecision(p, False, reason="max open positions")
        if p.ref_price < self.cfg.min_price:
            return RiskDecision(p, False, reason="price below minimum")
        if p.stop is None or abs(p.ref_price - p.stop) <= 0:
            return RiskDecision(p, False, reason="no valid stop")

        equity = acct.equity()
        risk_dollars = equity * self.cfg.risk_per_trade_pct / 100
        qty = math.floor(risk_dollars / abs(p.ref_price - p.stop))
        qty = min(qty, math.floor(equity * self.cfg.max_position_pct / 100 / p.ref_price))
        room = equity * self.cfg.max_gross_exposure_pct / 100 - acct.gross_exposure()
        qty = min(qty, math.floor(max(room, 0) / p.ref_price))
        if self.cfg.cash_account:
            # The firm is flat overnight, so the day's starting equity is settled cash.
            # Sale proceeds settle T+1 and cannot fund another buy the same day.
            settled_left = self.day_start_equity - self.day_buy_notional
            qty = min(qty, math.floor(max(settled_left, 0) / p.ref_price))
        if qty < 1:
            return RiskDecision(p, False, reason="size rounds to zero under limits")
        if self.cfg.cash_account and p.direction > 0:
            self.day_buy_notional += qty * p.ref_price
        self.day_entries[p.symbol] += 1
        return RiskDecision(p, True, qty, f"risking ${risk_dollars:,.0f}")
