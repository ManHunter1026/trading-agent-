"""The day-model desk: machine learning for one question. Which large stocks will do best between today's
open and today's close?

The model is a set of small decision trees. It was shown every session since February 2016: 33 facts about each
stock that were known at 9:25 that morning, and what the stock did after the open. It learned to rate stocks
against each other, not to foresee the market: on a day when everything falls, its choices fall too.

Every session:
    9:25   the 1,000 most traded US companies are compared by 26 facts: returns by night and by day over one day to
           one year, swings, volume, yesterday's last half hour and auctions, and this morning's gap and volume.
           Seven facts describe the market itself, such as the VIX and the day of the week
    9:30   the tenth with the best forecasts, about 28 stocks, is bought in the opening auction, in equal parts
    16:00  everything is sold in the closing auction. Nothing is held overnight
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
from datetime import date, datetime, timedelta
from itertools import accumulate
from pathlib import Path
from statistics import median, stdev
from typing import NamedTuple

from .auction_desk import AuctionDesk, Session
from .config import DayModelConfig, FirmConfig
from .data.alpaca import REGULAR_OPEN, session_close
from .data.holidays import sessions_left_in_month
from .models import Side

MEMORY = 252               # earlier sessions the facts look back on
FEWEST = 50                # with fewer stocks to compare than this, no trade


# ---- facts about one stock ------------------------------------------------
class Past(NamedTuple):
    """One earlier session of a stock. None = unknown."""
    total: float | None    # what it earned since the close before, splits and dividends included
    night: float | None    # ... from that close to the opening auction
    day: float | None      # ... and from the opening to the closing auction
    volume: float | None   # shares traded
    dollars: float | None  # and dollars


class Morning(NamedTuple):
    """What else is known about a stock at 9:25."""
    price: float           # the last trade before the open
    volume: float          # shares traded since 9:00
    basis: float           # yesterday's closing price, less what a split or dividend took off overnight
    close: float           # yesterday's closing price, as traded
    place: float | None         # yesterday's last trade within the day's range: 0 = the low, 1 = the high
    late: float | None          # yesterday's move from 15:30 to the closing price
    auction: float | None       # yesterday's move from 15:50 to the closing price
    open_share: float | None    # share of yesterday's volume in the opening auction ...
    close_share: float | None   # ... and in the closing auction


def _over(a: float | None, b: float | None) -> float | None:
    return a / b if a is not None and b else None


def _log(r: float | None) -> float | None:
    return None if r is None else math.log1p(min(max(r, -0.95), 5.0))


def _total(values: list[float | None], n: int, skip: int = 0) -> float | None:
    """Sum of the last n values before the last `skip`. A few may be missing: the rest speaks for them."""
    end = len(values) - skip
    known = [v for v in values[end - n:end] if v is not None]
    return sum(known) / len(known) * n if end >= n and len(known) >= 0.8 * n else None


def _middling(values: list[float | None]) -> float | None:
    known = [v for v in values if v is not None]
    return median(known) if len(known) >= 15 else None


def usual_move(past: list[Past]) -> float | None:
    """How much the stock moves on a usual day, from the last 21."""
    known = [p.total for p in past[-21:] if p.total is not None]
    move = stdev(known) if len(known) >= 18 else 0.0
    return move if move > 0.002 else None


def stock_facts(past: list[Past], now: Morning) -> dict[str, float | None]:
    """26 facts about one stock. `past`: its last 252 sessions, oldest first. Moves are measured in usual moves."""
    move = usual_move(past)
    if move is None:
        return {}
    total, night, day = ([_log(p[k]) for p in past] for k in range(3))
    dollars, squares, last = [p.dollars for p in past], [None if r is None else r * r for r in total], past[-1]

    def moves(value: float | None, sessions: float = 1) -> float | None:
        return _over(value, move * math.sqrt(sessions))

    week, quarter = _total(squares, 5), _total(squares, 63)
    path = list(accumulate(r or 0.0 for r in total))
    usual_dollars, usual_volume = _middling(dollars[-21:]), _middling([p.volume for p in past[-21:]])
    since_big = 63
    for ago in range(1, 63):
        end = len(dollars) - ago
        usual = _middling(dollars[max(end - 21, 0):end])
        if usual is not None and dollars[end] is not None and dollars[end] > 3 * usual:
            since_big = ago
            break
    return {
        "night1": moves(last.night), "day1": moves(last.day), "all1": moves(last.total),
        "r2_5": moves(_total(total, 4, skip=1), 4), "r5": moves(_total(total, 5), 5),
        "r21": moves(_total(total, 21), 21), "r63": moves(_total(total, 63), 63),
        "r252": moves(_total(total, 231, skip=21), 231),
        "nights21": moves(_total(night, 21), 21), "days21": moves(_total(day, 21), 21),
        "nights63": moves(_total(night, 63), 63),
        "sigma": move, "calm": math.sqrt(week / 5 / (quarter / 63)) if week is not None and quarter else None,
        "off_high": moves(path[-1] - max(path), 63),
        "vol1": _over(last.dollars, _middling(dollars[-22:-1])),
        "vol5_63": _over(_over(_total(dollars, 5), 5), _over(_total(dollars, 63), 63)),
        "since_big": since_big, "place1": now.place, "size": usual_dollars, "price": now.close,
        "late1": moves(now.late), "auction1": moves(now.auction),
        "open_share1": now.open_share, "close_share1": now.close_share,
        "gap": moves(now.price / now.basis - 1), "pre_vol": _over(now.volume, usual_volume)}


def market_facts(day: date, vix: float, vix_3_months: float, spy: list[float], spy_gap: float) -> dict[str, float]:
    """Seven facts that are the same for every stock. The VIX as of yesterday, `spy`: SPY's daily returns until then."""
    return {"vix": vix, "curve": vix / vix_3_months, "spy5": sum(spy[-5:]), "spy21": sum(spy[-21:]), "spy_gap": spy_gap,
            "weekday": day.weekday(), "left": sessions_left_in_month(day)}


def ranks(values: dict[str, float | None]) -> dict[str, float]:
    """Each stock's place among all: -0.5 the lowest, +0.5 the highest. Unknown ones are left out."""
    known = sorted((s for s in sorted(values) if values[s] is not None), key=lambda s: values[s])
    return {s: (i + 0.5) / len(known) - 0.5 for i, s in enumerate(known)} if len(known) > 20 else {}


# ---- the model ------------------------------------------------------------
class Model:
    """Several forests of decision trees; the forecast is their average. A tree is a number, or a question:
    [fact, cut, tree if the fact is at most the cut, tree if it is above]."""

    def __init__(self, data: dict):
        self.facts, self.forests, self.trees = data["facts"], data["forests"], data["trees"]
        self.trained = data["trained"]
        for x, answer in data["examples"]:                        # same answers as where it was trained?
            if not math.isclose(self.predict(x), answer, abs_tol=1e-6):
                raise ValueError("the day model does not give the answers it should")

    @classmethod
    def load(cls, name: str) -> "Model":
        return cls(json.loads(gzip.decompress(model_path(name).read_bytes())))

    def predict(self, x: list[float]) -> float:
        total = 0.0
        for node in self.trees:
            while type(node) is list:
                fact, cut, low, high = node
                node = low if x[fact] <= cut else high
            total += node
        return total / self.forests


def model_path(name: str) -> Path:
    """A file next to this module, or a path."""
    path = Path(__file__).parent / name
    return path if path.exists() else Path(name)


def model_hash(name: str) -> str:
    return hashlib.sha256(model_path(name).read_bytes()).hexdigest()


def choose(stocks: dict[str, dict[str, float | None]], market: dict[str, float], tradable: set[str], model: Model,
           cfg: DayModelConfig) -> dict[str, float]:
    """{symbol: forecast} of the best stocks. `stocks`: the facts of every stock that has traded this morning."""
    place = {fact: ranks({s: facts[fact] for s, facts in stocks.items()}) for fact in model.facts if fact not in market}
    rated = {s: model.predict([market[f] if f in market else place[f].get(s, 0.0) for f in model.facts])
             for s in sorted(stocks) if s in tradable}
    if len(rated) < FEWEST:
        return {}
    return dict(sorted(rated.items(), key=lambda r: -r[1])[:max(1, round(cfg.best_share * len(rated)))])


# ---- the desk -------------------------------------------------------------
class DayModelFirm(AuctionDesk):
    name = "daymodel"
    role = "Buys the stocks a trained model rates best in the opening auction and sells them the same day"

    def __init__(self, cfg: FirmConfig):
        super().__init__(cfg, cfg.daymodel)

    def trade(self, session: Session, money: float) -> None:
        cfg, stocks = self.cfg.daymodel, session.stocks
        opens = datetime.combine(session.day, REGULAR_OPEN)
        money = min(self.broker.equity() * cfg.size, money * (1 - cfg.cash_buffer_pct / 100))
        for symbol, stock in stocks.items():
            if symbol not in self.broker.positions and (qty := math.floor(money / len(stocks) / stock.price)) > 0:
                self.broker.last_price[symbol] = stock.price
                self._order(symbol, Side.BUY, qty, opens - timedelta(minutes=cfg.minutes_before_open), "day_model")
        for symbol in stocks:
            if symbol in session.open:
                self._auction(symbol, opens, session.open[symbol])
        self.broker.cancel_all()                                  # no opening auction, no trade
        for symbol in stocks:
            if symbol in self.broker.positions and symbol in session.close:
                self._sell(symbol, datetime.combine(session.day, session_close(session.day)), session.close[symbol], "close")
