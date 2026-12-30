"""Forward paper test of the day-model desk (tradingfirm.daymodel). Simulated money only.

    python3 -m tradingfirm.paper_daymodel --dir paper_record/daymodel

See tradingfirm.paper_auction for how the record is kept.
"""
from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta
from itertools import pairwise
from typing import NamedTuple

from .auction_desk import AuctionDesk, Session, Stock
from .data.alpaca import OFFICIAL, AlpacaClient, session_close
from .data.validation import DataQualityError
from .config import FirmConfig
from .daymodel import MEMORY, DayModelFirm, Model, Morning, Past, choose, market_facts, model_hash, stock_facts
from .inplay.outside_data import VIX_3_MONTHS_URL, VIX_URL, Web, parse_vix
from .models import Bar
from .paper_auction import BENCHMARK, Market, Program, results

MEMORY_DAYS = 385          # calendar days that hold MEMORY sessions and one more
AUCTIONS = 64              # sessions back for which the facts need auction prices
FEWEST_PRICES = 100        # stocks with a price before the open; the thinnest morning since 2016 had 135


class Row(NamedTuple):
    """One stock on one day. An auction is (shares, price)."""
    bar: Bar                                       # the regular session, as traded
    became: float                                  # what one share of the day before became: splits and dividends
    open: tuple[float, float] | None
    close: tuple[float, float] | None

    @property
    def price(self) -> float:
        """The official closing price, or else the last trade."""
        return self.close[1] if self.close else self.bar.close


def became(old: tuple[float, float], new: tuple[float, float], opened: float) -> float:
    """Shares and dividends by which one share grew overnight, from closes (as traded, adjusted) on both days."""
    factor = new[1] / old[1] / (new[0] / old[0])
    if abs(factor - 1) <= 0.0101 / min(old[1], new[1]):               # a cent of rounding
        return 1.0
    # A big one must explain the morning's price. If it makes the jump bigger, the correction is wrong.
    jump = abs(math.log(opened / old[0]))
    return factor if abs(factor - 1) < 0.03 or abs(math.log(opened * factor / old[0])) <= jump else 1.0


class DayModelMarket(Market):
    def __init__(self, client: AlpacaClient, web: Web, cfg: FirmConfig, symbols: list[str], start: date, end: date):
        super().__init__(client, web, cfg, symbols, start, end)
        self.model = Model.load(cfg.daymodel.model)
        self.sessions = sorted({b.ts.date() for b in client.iter_bars([BENCHMARK], start - timedelta(days=MEMORY_DAYS), end,
                                                                      timeframe="1Day")})
        self.rows: dict[str, dict[date, Row]] = {}
        self.vix, self.vix_3_months = (parse_vix(web.fetch(u).decode()) for u in (VIX_URL, VIX_3_MONTHS_URL))

    def _load(self, names: list[str]) -> None:
        """The whole history of these stocks, once in a run. What is used on a day is only what came before it."""
        new, first, last = [s for s in names if s not in self.rows], self.sessions[0], self.sessions[-1]
        if not new:
            return
        raw, adjusted = ({(b.symbol, b.ts.date()): b for b in
                          self.client.iter_bars(new, first, last, adjustment=how, timeframe="1Day") if b.volume > 0}
                         for how in ("raw", "all"))
        after = self.sessions[max(0, self.sessions.index(self.days[0]) - 1 - AUCTIONS)]
        prints = self.client.auction_prints(new, after, last, OFFICIAL)
        for s in new:
            closes = [(d, (raw[s, d].close, adjusted[s, d].close)) for d in self.sessions if (s, d) in raw and (s, d) in adjusted]
            grew = {d: became(old, now, raw[s, d].open) for (_, old), (d, now) in pairwise(closes)}
            self.rows[s] = {d: Row(raw[s, d], grew.get(d, 1.0), prints["o"].get((d, s)), prints["c"].get((d, s)))
                            for d, _ in closes}

    def past(self, symbol: str, day: date) -> list[Past]:
        """The sessions before `day`, oldest first."""
        i, rows = self.sessions.index(day), self.rows[symbol]
        out = []
        for d, before in zip(self.sessions[max(i - MEMORY, 1):i], self.sessions[max(i - MEMORY, 1) - 1:]):
            row, old = rows.get(d), rows.get(before)
            if row is None:
                out.append(Past(None, None, None, None, None))
                continue
            basis = old.price / row.became if old else None
            opened = row.open[1] if row.open else None
            out.append(Past(row.price / basis - 1 if basis else None, opened / basis - 1 if basis and opened else None,
                            row.price / opened - 1 if opened else None, row.bar.volume, row.bar.volume * row.bar.close))
        return out

    def forecasts(self, day: date) -> dict[str, tuple[float, float]]:
        """{symbol: (price at 9:25, forecast)} of the stocks to buy. Uses nothing from after 9:25 that day,
        except that a split or dividend announced for the day is read from the finished day's prices."""
        cfg, yesterday = self.cfg.daymodel, self.before(day)
        names = self.busiest(day, cfg)
        self._load([*names, BENCHMARK])
        shut, everyone = datetime.combine(yesterday, session_close(yesterday)), [*names, BENCHMARK]
        ago = lambda minutes: (shut - timedelta(minutes=minutes)).time()  # noqa: E731
        early = self.client.window(everyone, day, time(9, 0), time(9, 24, 59))
        half_hour, near = (self.client.window(names, yesterday, ago(a), ago(b)) for a, b in ((35, 31), (15, 11)))

        def morning(symbol: str) -> Morning | None:
            last, today, bars = self.rows[symbol].get(yesterday), self.rows[symbol].get(day), early.get(symbol)
            if not last or not bars:
                return None
            bar, volume = last.bar, sum(b.volume for b in bars)
            move = lambda at, price: price / at[symbol][-1].close - 1 if symbol in at else None  # noqa: E731
            return Morning(bars[-1].close, volume, last.price / (today.became if today else 1.0), last.price,
                           (bar.close - bar.low) / (bar.high - bar.low) if bar.high > bar.low else None,
                           move(half_hour, last.price), move(near, last.close[1]) if last.close else None,
                           (last.open[0] if last.open else 0.0) / bar.volume, (last.close[0] if last.close else 0.0) / bar.volume)

        now = {s: m for s in everyone if (m := morning(s)) and m.volume >= cfg.min_premarket_volume and m.price / m.basis > 0.6}
        if BENCHMARK not in now or len(now) < FEWEST_PRICES:
            raise DataQualityError(f"only {len(now)} stocks have a price before the open on {day}; try again later")
        spy = now.pop(BENCHMARK)
        facts = {s: f for s, m in now.items() if (f := stock_facts(self.past(s, day), m))}
        market = market_facts(day, self._level(self.vix, day), self._level(self.vix_3_months, day),
                              [p.total or 0.0 for p in self.past(BENCHMARK, day)], spy.price / spy.basis - 1)
        best = choose(facts, market, set(names[:cfg.tradable]), self.model, cfg)
        return {s: (now[s].price, forecast) for s, forecast in best.items()}

    @staticmethod
    def _level(rows: list[list], day: date) -> float:
        """The index as of the evening before `day`."""
        known = [(d, v) for d, v in rows if d < day.isoformat()]
        if not known or date.fromisoformat(known[-1][0]) < day - timedelta(days=6):
            raise DataQualityError(f"no recent VIX for {day}; try again later")
        return known[-1][1]

    def session(self, day: date, held: dict[str, date]) -> Session:
        picks, opened, closed = self.forecasts(day), {}, {}
        for s in picks:
            row = self.rows[s].get(day)
            for found, auction, near, what in (((opened, row.open, row.bar.open, "opening"), (closed, row.close, row.bar.close, "closing"))
                                               if row else ()):
                if auction:
                    self.check(s, day, what, auction[1], near)
                    found[s] = auction[1]
        if len(picks) - min(len(opened), len(closed)) > max(len(picks) // 20, 2):       # one or two may be halted
            raise DataQualityError(f"auction prices for only {len(opened)} and {len(closed)} of {len(picks)} stocks on {day}; "
                                   "try again later")
        overnight, split, dividend = self.overnight(day, held)
        return Session(day, {s: Stock(price) for s, (price, _) in picks.items()}, closed, {**opened, **overnight}, split,
                       dividend, self.benchmark(day))


def latest(firm: AuctionDesk, day: str) -> list[str]:
    done = [t for t in firm.compliance.trades if t.exit_ts.date().isoformat() == day]
    return [f"Bought at the open, sold at the close: {results(done)}. {sum(t.won for t in done)} of {len(done)} won."
            if done else "No trades.", ""]


# Tested from 2021-01-04 to 2026-12-28, each year with a model that had seen only the years before
DAY_MODEL = Program("daymodel", "day-model desk (machine learning, out by the close)", DayModelFirm, DayModelMarket,
                    (8.0, 12.0), latest, lambda cfg: [model_hash(cfg.daymodel.model)])

if __name__ == "__main__":
    raise SystemExit(DAY_MODEL.main())
