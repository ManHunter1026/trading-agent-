"""Simulated broker. Market orders fill at the NEXT bar's open (no look-ahead),
with adverse slippage and per-share commission. Bracket stops/targets are checked
against each bar's high/low; if both could have hit in one bar, the stop wins
(the pessimistic assumption)."""
from __future__ import annotations

import itertools
from datetime import datetime

from ..config import BrokerConfig
from ..models import Bar, Fill, Order, Position, Side, Trade


class PaperBroker:
    is_live = False

    def __init__(self, cfg: BrokerConfig):
        self.cfg = cfg
        self.cash = cfg.starting_cash
        self.positions: dict[str, Position] = {}
        self.pending: list[Order] = []
        self.last_price: dict[str, float] = {}
        self.spreads: dict[str, float] = {}        # quoted ask - bid in dollars, set by the firm
        self._ids = itertools.count(1)

    # ---- account view -------------------------------------------------
    def equity(self) -> float:
        return self.cash + sum(p.qty * self.last_price.get(s, p.avg_price)
                               for s, p in self.positions.items())

    def gross_exposure(self) -> float:
        return sum(abs(p.qty) * self.last_price.get(s, p.avg_price)
                   for s, p in self.positions.items())

    def has_pending(self, symbol: str) -> bool:
        return any(o.symbol == symbol for o in self.pending)

    # ---- order entry --------------------------------------------------
    def submit(self, order: Order) -> Order:
        if order.qty <= 0:
            raise ValueError(f"order qty must be positive, got {order.qty}")
        order.id = next(self._ids)
        self.pending.append(order)
        return order

    def cancel_all(self, symbol: str | None = None) -> None:
        self.pending = [o for o in self.pending if symbol is not None and o.symbol != symbol]

    # ---- simulation ---------------------------------------------------
    def process_bar(self, bar: Bar) -> tuple[list[Fill], list[Trade]]:
        fills: list[Fill] = []
        trades: list[Trade] = []
        entered_mid_bar = False
        for order in [o for o in self.pending if o.symbol == bar.symbol]:
            price = self._entry_price(order, bar)
            if price is None:
                continue
            self.pending.remove(order)
            entered_mid_bar = price != bar.open
            f, t = self._execute(order, self._slip(price, order.side, bar.symbol), bar.ts)
            fills.append(f)
            trades += t

        pos = self.positions.get(bar.symbol)
        if pos is not None:
            hit = self._bracket_hit(pos, bar, entered_mid_bar)
            if hit:
                price, reason = hit
                side = Side.SELL if pos.qty > 0 else Side.BUY
                if reason == "stop":
                    price = self._slip(price, side, bar.symbol)
                order = Order(bar.symbol, side, abs(pos.qty), bar.ts, reason, id=next(self._ids))
                f, t = self._execute(order, price, bar.ts)
                fills.append(f)
                trades += t

        self.last_price[bar.symbol] = bar.close
        return fills, trades

    def flatten(self, symbol: str, price: float, ts: datetime, reason: str
                ) -> tuple[list[Fill], list[Trade]]:
        """Close a position immediately at `price` (plus slippage)."""
        self.cancel_all(symbol)
        pos = self.positions.get(symbol)
        if pos is None:
            return [], []
        side = Side.SELL if pos.qty > 0 else Side.BUY
        order = Order(symbol, side, abs(pos.qty), ts, reason, id=next(self._ids))
        f, t = self._execute(order, self._slip(price, side, symbol), ts)
        self.last_price[symbol] = price
        return [f], t

    # ---- internals ----------------------------------------------------
    def _slip(self, price: float, side: Side, symbol: str) -> float:
        bps = self.cfg.slippage_bps / 10_000
        gap = self.cfg.slippage_spreads * self.spreads.get(symbol, 0.0)
        return price * (1 + bps) + gap if side == Side.BUY else price * (1 - bps) - gap

    @staticmethod
    def _entry_price(order: Order, bar: Bar) -> float | None:
        """Market orders fill at the open. A triggered order waits for its price, and fills
        at the open instead if the stock has already jumped past it. A limit order takes the
        price of the auction, or nothing."""
        if order.limit is not None:
            good = bar.open <= order.limit if order.side == Side.BUY else bar.open >= order.limit
            return bar.open if good else None
        t = order.trigger
        if t is None:
            return bar.open
        if order.side == Side.BUY:
            return max(t, bar.open) if bar.high >= t else None
        return min(t, bar.open) if bar.low <= t else None

    @staticmethod
    def _bracket_hit(pos: Position, bar: Bar, entered_mid_bar: bool = False
                     ) -> tuple[float, str] | None:
        if entered_mid_bar:            # the bar's open came before we owned it: not a price we got
            if pos.stop is not None and (bar.low <= pos.stop if pos.qty > 0 else bar.high >= pos.stop):
                return pos.stop, "stop"
            return None                # a target is only counted from the next bar on
        if pos.qty > 0:
            if pos.stop is not None and bar.low <= pos.stop:
                return min(pos.stop, bar.open), "stop"
            if pos.target is not None and bar.high >= pos.target:
                return max(pos.target, bar.open), "target"
        else:
            if pos.stop is not None and bar.high >= pos.stop:
                return max(pos.stop, bar.open), "stop"
            if pos.target is not None and bar.low <= pos.target:
                return min(pos.target, bar.open), "target"
        return None

    def _execute(self, order: Order, price: float, ts: datetime) -> tuple[Fill, list[Trade]]:
        qty = order.qty
        fee = self.cfg.commission_per_share * qty
        signed = qty if order.side == Side.BUY else -qty
        self.cash -= signed * price + fee
        fill = Fill(order.id, order.symbol, order.side, qty, price, ts, fee, order.reason)

        trades: list[Trade] = []
        pos = self.positions.get(order.symbol)
        if pos is None:
            stop = order.stop
            if order.stop_distance is not None:
                stop = price - order.stop_distance if signed > 0 else price + order.stop_distance
            self.positions[order.symbol] = Position(
                order.symbol, signed, price, ts, stop, order.target, fee)
        elif (pos.qty > 0) == (signed > 0):          # adding to the same side
            new_qty = pos.qty + signed
            pos.avg_price = (pos.avg_price * abs(pos.qty) + price * qty) / abs(new_qty)
            pos.qty = new_qty
            pos.entry_fees += fee
            pos.stop = order.stop if order.stop is not None else pos.stop
            pos.target = order.target if order.target is not None else pos.target
        else:                                         # reducing / closing / reversing
            close_qty = min(qty, abs(pos.qty))
            entry_fee_part = pos.entry_fees * close_qty / abs(pos.qty)
            exit_fee_part = fee * close_qty / qty
            pnl = pos.direction * close_qty * (price - pos.avg_price) - entry_fee_part - exit_fee_part
            trades.append(Trade(order.symbol, pos.direction, close_qty, pos.avg_price, price,
                                pos.entry_ts, ts, pnl, order.reason))
            pos.entry_fees -= entry_fee_part
            remaining = abs(pos.qty) - close_qty
            if remaining:
                pos.qty = pos.direction * remaining
            else:
                del self.positions[order.symbol]
            leftover = qty - close_qty
            if leftover:
                self.positions[order.symbol] = Position(
                    order.symbol, (1 if signed > 0 else -1) * leftover, price, ts,
                    order.stop, order.target, fee * leftover / qty)
        return fill, trades
