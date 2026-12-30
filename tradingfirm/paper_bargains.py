"""Forward paper test of the bargain desk (tradingfirm.bargains). Simulated money only.

    python3 -m tradingfirm.paper_bargains --dir paper_record/bargains

See tradingfirm.paper_auction for how the record is kept.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from .auction_desk import AuctionDesk, Session, Stock
from .bargains import BargainFirm, wildest
from .data.alpaca import OFFICIAL, session_close
from .data.validation import DataQualityError
from .paper_auction import Market, Program, results

FRESH = timedelta(minutes=10)       # a stock without a trade for this long is halted: no order


class BargainMarket(Market):
    def the_list(self, day: date) -> dict[str, float]:
        """Today's stocks and their usual moves, from the sessions before `day` only."""
        cfg, i = self.cfg.bargains, self.days.index(day)
        names, past = self.busiest(day, cfg), self.days[i - cfg.lookback - 1:i]
        adjusted = {(b.ts.date(), b.symbol): b.close for b in
                    self.client.iter_bars(names, past[0], past[-1], adjustment="all", timeframe="1Day")}
        moves = wildest({s: [adjusted.get((d, s)) for d in past] for s in names}, cfg)
        if len(moves) < cfg.wildest:
            raise DataQualityError(f"only {len(moves)} stocks for {day}, expected {cfg.wildest}; try again later")
        return moves

    def before_the_close(self, day: date, symbols: list[str]) -> tuple[dict[str, float], dict[str, float]]:
        """The last trade when the orders go out, and the last regular trade of the day."""
        cutoff = datetime.combine(day, session_close(day)) - timedelta(minutes=self.cfg.bargains.minutes_before_close)
        price, last = {}, {}
        for b in self.client.iter_bars(symbols, day, day, adjustment="raw", timeframe="1Min"):
            if cutoff - FRESH <= b.ts < cutoff:                   # a bar is stamped with its first second
                price[b.symbol] = b.close
            last[b.symbol] = b.close
        return price, last

    def session(self, day: date, held: dict[str, date]) -> Session:
        moves = self.the_list(day)
        price, last = self.before_the_close(day, list(moves))
        close = {s: p for (_, s), p in self.client.auctions(list(moves), day, day, OFFICIAL)["c"].items()}
        ready = [s for s in moves if s in price and s in close]
        if len(moves) - len(ready) > max(len(moves) // 20, 1):    # one or two may be halted
            raise DataQualityError(f"prices for only {len(ready)} of {len(moves)} stocks on {day}; try again later")
        for s in ready:
            self.check(s, day, "closing", close[s], last[s])
        opened, split, dividend = self.overnight(day, held)
        return Session(day, {s: Stock(price[s], moves[s]) for s in moves if s in price}, close, opened, split, dividend,
                       self.benchmark(day))


def latest(firm: AuctionDesk, day: str) -> list[str]:
    sold = [t for t in firm.compliance.trades if t.exit_ts.date().isoformat() == day]
    bought = sorted(p.symbol for p in firm.broker.positions.values() if p.entry_ts.date().isoformat() == day)
    return [f"Morning: sold {results(sold)}." if sold else "Morning: nothing to sell.", "",
            f"Evening: {len(bought)} of {firm.cfg.bargains.wildest} orders filled, {100 * firm.exposure():.0f}% of the "
            f"money in use{': ' if bought else ''}{', '.join(bought)}.", ""]


# Tested from 2016-02-03 to 2026-12-28
BARGAINS = Program("bargains", "bargain desk (holds one night)", BargainFirm, BargainMarket, (5.0, 4.7), latest)

if __name__ == "__main__":
    raise SystemExit(BARGAINS.main())
