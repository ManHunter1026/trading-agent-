"""The Scout: finds the stocks in play a few minutes after the open."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field

from ..config import InPlayConfig
from ..data.validation import DataQualityError
from .market_data import DailyBook, Store


@dataclass
class Candidate:
    symbol: str
    day: str
    rank: int                      # 1 = most unusual opening volume
    relative_volume: float         # opening volume / its own recent average
    opening: list[float]           # open, high, low, close, volume of the opening range
    stats: dict                    # what was known before the open (see DailyBook.stats)
    direction: int = 0             # +1 buy a break above the range, -1 sell a break below it
    facts: dict[str, float | None] = field(default_factory=dict)   # findings of the other desks
    objections: list[str] = field(default_factory=list)            # any entry here blocks the trade

    @property
    def atr(self) -> float:
        return self.stats["atr"]

    @property
    def trigger(self) -> float:
        """Price that opens the trade: the far edge of the opening range."""
        return self.opening[1] if self.direction > 0 else self.opening[2]


class Scout:
    name, role = "scout", "Finds the stocks trading on unusual volume right after the open"

    def __init__(self, book: DailyBook, store: Store, cfg: InPlayConfig, funds: set[str] = frozenset()):
        self.book, self.store, self.cfg, self.funds = book, store, cfg, funds
        self._openings: OrderedDict[str, dict] = OrderedDict()
        # A fund label describes who uses the ticker TODAY (FB was Facebook, then became an ETF).
        self._given_up = {}
        for day, old, _ in book.renamed:
            self._given_up[old] = max(day, self._given_up.get(old, ""))

    def is_fund(self, sym: str, day: str) -> bool:
        return sym in self.funds and day >= self._given_up.get(sym, "")

    def watchlist(self, day: str) -> dict[str, dict]:
        """Liquid, volatile-enough stocks as known before the open."""
        found = {}
        for sym in self.book.screen[day]:
            if not self.is_fund(sym, day) and (st := self.book.eligible(sym, day)):
                found[sym] = st
        return found

    def openings(self, day: str) -> dict[str, list[float]]:
        if day not in self._openings:
            self._openings[day] = self.store.load(f"openings/{day}")
            while len(self._openings) > self.cfg.lookback + 2:
                self._openings.popitem(last=False)
        return self._openings[day]

    def rank(self, day: str, watchlist: dict[str, dict] | None = None) -> list[Candidate]:
        """Stocks in play, most unusual opening volume first."""
        cfg, book = self.cfg, self.book
        i = book.day_index[day]
        past = book.days[max(0, i - cfg.lookback):i]
        if len(past) < cfg.lookback:
            return []
        history = [(d, self.openings(d)) for d in past]
        today, found = self.openings(day), []
        for sym, stats in (self.watchlist(day) if watchlist is None else watchlist).items():
            bar = today.get(sym)
            if not bar or bar[0] < cfg.min_price:
                continue
            seen = [o[sym][4] * book.split_factor(sym, d, day) for d, o in history if sym in o]
            if len(seen) < cfg.lookback // 2 or not sum(seen):
                continue
            rv = bar[4] / (sum(seen) / len(seen))
            if rv >= cfg.min_relative_volume:
                found.append((rv, sym, bar, stats))
        found.sort(key=lambda f: (-f[0], f[1]))
        return [Candidate(sym, day, n, rv, bar, stats)
                for n, (rv, sym, bar, stats) in enumerate(found[:cfg.depth], 1)]


def wanted_openings(scout: Scout, days: list[str]) -> dict[str, list[str]]:
    """Which opening bars to download: a stock needs its last `lookback` openings, too."""
    index, every = scout.book.day_index, scout.book.days
    wanted: dict[str, set[str]] = {}
    for day in days:
        names = scout.watchlist(day).keys()
        for d in every[max(0, index[day] - scout.cfg.lookback):index[day] + 1]:
            wanted.setdefault(d, set()).update(names)
    return {d: sorted(s) for d, s in wanted.items()}


def open_scout(store: Store, cfg: InPlayConfig, first_year: int, last_year: int) -> Scout:
    if not store.has("funds"):
        raise DataQualityError("no list of funds: the Scout could not tell a company from an ETF")
    book = DailyBook(store, range(first_year - 1, last_year + 1), cfg)
    return Scout(book, store, cfg, set(store.load("funds")))
