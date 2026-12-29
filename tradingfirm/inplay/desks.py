"""The specialists who look at each stock in play before the team risks money on it.

Every desk writes down facts about a candidate. A fact can never create a trade, only stop
one: `InPlayConfig.limits` says which facts must lie in which range. If a required fact is
missing (a data source was down), the stock is skipped: no information means no trade.

"Signed" facts are measured in the direction of the trade: positive always means "agrees".
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..config import InPlayConfig
from .market_data import MARKET
from .scout import Candidate

SHORT_SALE_RULE_DROP = 0.90     # SEC Rule 201: a 10% fall restricts shorting that day and the next


@dataclass
class Morning:
    """Everything known at decision time (the end of the opening range)."""
    day: str
    minutes: dict[str, list[list]]                       # rows: [minute from open, o, h, l, c, volume]
    outside: dict = field(default_factory=dict)          # from outside_data: vix, filings, short sales
    spreads: dict[str, float] = field(default_factory=dict)      # quoted ask - bid, in dollars


class Desk:
    name = "desk"
    role = ""

    def __init__(self, cfg: InPlayConfig):
        self.cfg = cfg

    def review(self, c: Candidate, morning: Morning) -> None:
        raise NotImplementedError


class DirectionDesk(Desk):
    name, role = "direction", "Follows the first move: up candle = buy the breakout, down = sell it"

    def review(self, c, morning):
        o, h, l, close, _ = c.opening
        c.direction = (close > o) - (close < o)
        if not c.direction:
            c.objections.append("no direction: the opening candle closed where it began")
        width = h - l
        c.facts["candle_body"] = abs(close - o) / width if width else 0.0
        c.facts["range_atr"] = width / c.atr


class PremarketDesk(Desk):
    name, role = "premarket", "Trading before the open: how busy, and does it agree"

    def review(self, c, morning):
        before = [r for r in morning.minutes.get(c.symbol, ()) if r[0] < 0]
        volume = sum(r[5] for r in before)
        c.facts["premarket_volume"] = volume / c.stats["avg_volume"]
        # Breaking the pre-market high (or low) too, not just the opening range
        edge = max((r[2] for r in before), default=None) if c.direction > 0 else \
            min((r[3] for r in before), default=None)
        c.facts["beyond_premarket"] = None if edge is None else c.direction * (c.trigger - edge) / c.atr


class GapDesk(Desk):
    name, role = "gap", "Overnight gap and recent trend, in the direction of the trade"

    def review(self, c, morning):
        s = c.stats
        c.facts["gap_atr"] = c.direction * (c.opening[0] - s["prev_close"]) / c.atr
        c.facts["week_return"] = c.direction * s["week_return"]
        edge = s["month_high"] if c.direction > 0 else s["month_low"]
        c.facts["beyond_month"] = c.direction * (c.trigger - edge) / c.atr


class VolatilityDesk(Desk):
    name, role = "volatility", "How far this stock usually moves, and how unusual today is"

    def review(self, c, morning):
        c.facts["atr_pct"] = 100 * c.atr / c.stats["prev_close"]
        c.facts["relative_volume"] = c.relative_volume
        c.facts["dollar_volume_m"] = c.stats["avg_volume"] * c.stats["prev_close"] / 1e6


class MarketDesk(Desk):
    name, role = "market", "What the whole market is doing: SPY's opening and the VIX fear index"

    def review(self, c, morning):
        first = [r for r in morning.minutes.get(MARKET, ()) if 0 <= r[0] < self.cfg.range_minutes]
        c.facts["market_agrees"] = c.direction * (first[-1][4] / first[0][1] - 1) * 1e4 if first else None
        vix = morning.outside.get("vix") or {}
        c.facts["vix"] = vix.get("close")
        c.facts["vix_vs_year"] = vix["close"] / vix["median"] if vix.get("median") else None


class EventDesk(Desk):
    name, role = "events", "Company filings with the SEC since yesterday's close (earnings, deals)"

    def review(self, c, morning):
        filings = morning.outside.get("filings")
        mine = None if filings is None else filings.get(c.symbol)      # None: company not found
        c.facts["filed_news"] = None if mine is None else float(bool(mine))
        c.facts["filed_earnings"] = None if mine is None else float(any("2.02" in f for f in mine))


class ShortSellingDesk(Desk):
    name, role = "short_selling", "Yesterday's share of volume sold short (FINRA), against its own average"

    def review(self, c, morning):
        shares = morning.outside.get("short_share")
        mine = None if shares is None else shares.get(c.symbol)
        c.facts["short_share"] = None if mine is None else c.direction * mine


class CostDesk(Desk):
    name, role = "cost", "Is the trade worth its price? Expected cost against the usual daily move"

    def review(self, c, morning):
        spread = morning.spreads.get(c.symbol)
        c.facts["spread_bps"] = None if spread is None else 1e4 * spread / c.trigger
        c.facts["cost_atr"] = None if spread is None else spread / c.atr


class RulesDesk(Desk):
    name, role = "rules", "What this account and the exchanges allow"

    def __init__(self, cfg, allow_short: bool = True):
        super().__init__(cfg)
        self.allow_short = allow_short

    def review(self, c, morning):
        if c.direction >= 0:
            return
        if not self.allow_short:
            c.objections.append("short selling is not allowed for this account")
        floor = c.stats["prev_close"] * SHORT_SALE_RULE_DROP
        if c.trigger <= floor or c.stats["restricted"]:
            c.objections.append("short-sale rule: the stock fell 10% today or yesterday")


class LimitsDesk(Desk):
    name, role = "limits", "Applies the agreed limits to the facts; a missing fact means no trade"

    def review(self, c, morning):
        for fact, (low, high) in self.cfg.limits.items():
            value = c.facts.get(fact)
            if value is None:
                c.objections.append(f"{fact} unknown")
            elif (low is not None and value < low) or (high is not None and value > high):
                c.objections.append(f"{fact} {value:.3g} outside [{low}, {high}]")


ANALYSTS = (DirectionDesk, PremarketDesk, GapDesk, VolatilityDesk, MarketDesk, EventDesk,
            ShortSellingDesk, CostDesk)


def meeting(cfg: InPlayConfig, allow_short: bool = True) -> list[Desk]:
    """The desks in speaking order: facts first, then the rules, then the limits."""
    return [*(d(cfg) for d in ANALYSTS), RulesDesk(cfg, allow_short), LimitsDesk(cfg)]
