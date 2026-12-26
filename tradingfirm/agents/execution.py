from __future__ import annotations

from collections import deque
from datetime import timedelta

from ..bus import MessageBus
from ..config import GuardConfig
from ..models import Bar, Order, Side
from .base import Agent


class ExecutionTrader(Agent):
    """Only desk allowed to talk to the broker. Routes approved orders, runs the
    broker's bar processing (fills, stops, targets) and flattens on command.

    Before routing, every order passes independent sanity checks (fat-finger
    size, notional, order rate). They do not trust the risk manager: a bug
    upstream should not be able to send a ruinous order. Orders that only
    reduce an existing position are never blocked."""
    name = "execution"
    role = "Order routing, fills, order guardrails"

    def __init__(self, bus: MessageBus, broker, guard: GuardConfig | None = None):
        super().__init__(bus)
        self.broker = broker
        self.guard = guard or GuardConfig()
        self._recent: deque = deque()
        bus.subscribe("order", self.route)

    def _reduces_position(self, order: Order) -> bool:
        pos = self.broker.positions.get(order.symbol)
        if pos is None:
            return False
        opposite = (pos.qty > 0) == (order.side == Side.SELL)
        return opposite and order.qty <= abs(pos.qty)

    def check(self, order: Order) -> str | None:
        """Why this order must not be sent, or None if it may."""
        if self._reduces_position(order):
            return None
        g = self.guard
        if order.qty > g.max_order_qty:
            return f"qty {order.qty} above hard cap {g.max_order_qty}"
        price = self.broker.last_price.get(order.symbol)
        if not price:
            return "no reference price for this symbol"
        equity = self.broker.equity()
        if equity <= 0:
            return "account equity is not positive"
        notional = order.qty * price
        if notional > equity * g.max_order_notional_pct / 100:
            return f"order notional ${notional:,.0f} above {g.max_order_notional_pct}% of equity"
        while self._recent and order.ts - self._recent[0] >= timedelta(minutes=1):
            self._recent.popleft()
        if len(self._recent) >= g.max_orders_per_minute:
            return f"more than {g.max_orders_per_minute} orders in a minute"
        return None

    def route(self, order: Order) -> None:
        problem = self.check(order)
        if problem:
            self.publish("guard_reject", {"symbol": order.symbol, "side": order.side.value,
                                          "qty": order.qty, "reason": problem})
            return
        if not self._reduces_position(order):
            self._recent.append(order.ts)
        self.publish("order_submitted", self.broker.submit(order))

    def on_bar(self, bar: Bar) -> None:
        fills, trades = self.broker.process_bar(bar)
        self._report(fills, trades)

    def flatten_all(self, bars: dict[str, Bar], reason: str) -> None:
        self.broker.cancel_all()
        now = max(b.ts for b in bars.values())
        for sym in list(self.broker.positions):
            bar = bars.get(sym)        # a thinly traded stock may have no bar this minute
            price = bar.close if bar else self.broker.last_price[sym]
            ts = bar.ts if bar else now
            self._report(*self.broker.flatten(sym, price, ts, reason))

    def _report(self, fills, trades) -> None:
        for f in fills:
            self.publish("fill", f)
        for t in trades:
            self.publish("trade", t)
