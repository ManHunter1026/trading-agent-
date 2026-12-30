"""The bargain desk: buys volatile stocks that the closing auction pushes down, and sells them the next morning.

Large funds must trade at the official closing price, whatever it is. When many of them sell at once, the
auction prints below the price of a moment before, and most of that comes back overnight (Bogousslavsky &
Muravyev 2023). This desk is the patient buyer on the other side. It buys only, with its own money only.

Every session:
    9:30   everything bought the evening before is sold in the opening auction
    15:48  the 100 most volatile of the 500 most traded US companies get one order each for the closing
           auction: buy, but only if it is a tenth of a usual day's move cheaper than the price now
    16:00  13 of the 100 fill on an average day, all at the official closing price. The others expire.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from statistics import stdev

from .auction_desk import AuctionDesk, Session, Stock  # noqa: F401  (Stock: for those who build sessions)
from .config import BargainConfig, FirmConfig
from .data.alpaca import session_close
from .models import Side


# ---- the day's list -------------------------------------------------------
def most_traded(history: dict[str, list[tuple[float, float] | None]], cfg: BargainConfig) -> list[str]:
    """The companies with the most dollars traded on a middling day. `history`: close and volume of each of the
    last `lookback` sessions, None where there was no trading."""
    found = []
    for symbol, days in history.items():
        dollars = sorted(day[0] * day[1] if day else 0.0 for day in days)
        if sum(d > 0 for d in dollars) >= cfg.min_sessions and days[-1] and days[-1][0] >= cfg.min_price:
            found.append((-dollars[len(dollars) // 2], symbol))
    return [symbol for _, symbol in sorted(found)[:cfg.most_traded]]


def wildest(closes: dict[str, list[float | None]], cfg: BargainConfig) -> dict[str, float]:
    """{symbol: a usual day's move} of the most volatile, by closes adjusted for splits and dividends."""
    moves = {}
    for symbol, path in closes.items():
        steps = [b / a - 1 for a, b in zip(path, path[1:]) if a and b]
        if len(steps) >= cfg.min_sessions:
            moves[symbol] = stdev(steps)
    return {symbol: moves[symbol] for symbol in sorted(moves, key=lambda s: (-moves[s], s))[:cfg.wildest]}


# ---- the desk -------------------------------------------------------------
class BargainFirm(AuctionDesk):
    name = "bargains"
    role = "Buys volatile stocks cheaply in the closing auction and sells them the next morning"

    def __init__(self, cfg: FirmConfig):
        super().__init__(cfg, cfg.bargains)

    def trade(self, session: Session, money: float) -> None:
        cfg, close_at = self.cfg.bargains, datetime.combine(session.day, session_close(session.day))
        ts = close_at - timedelta(minutes=cfg.minutes_before_close)
        # Every order is paid for even if all of them fill: it never needs a loan
        part = money * (1 - cfg.cash_buffer_pct / 100) / cfg.wildest
        for symbol, stock in session.stocks.items():
            limit = math.floor(100 * stock.price * (1 - cfg.discount * stock.move)) / 100      # whole cents
            if symbol not in self.broker.positions and (qty := math.floor(part / limit)) > 0:
                self.broker.last_price[symbol] = stock.price
                self._order(symbol, Side.BUY, qty, ts, "bargain", limit)
        for symbol in session.stocks:
            if symbol in session.close:
                self._auction(symbol, close_at, session.close[symbol])
        self.broker.cancel_all()
