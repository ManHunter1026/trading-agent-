from __future__ import annotations

from ..bus import MessageBus
from ..models import Bar, Order
from .base import Agent


class ExecutionTrader(Agent):
    """Only desk allowed to talk to the broker. Routes approved orders, runs the
    broker's bar processing (fills, stops, targets) and flattens on command."""
    name = "execution"
    role = "Order routing & fills"

    def __init__(self, bus: MessageBus, broker):
        super().__init__(bus)
        self.broker = broker
        bus.subscribe("order", self.route)

    def route(self, order: Order) -> None:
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
