"""The Forecast desk: what trades with facts like these have earned after costs.

A deliberately simple model (ridge regression: a weighted sum of the facts, with the weights
held back so that noise does not get a say). The weights live in a small JSON file made by
`python3 -m tradingfirm.inplay.learn`, so everyone can read what the team has learned.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

from .desks import Desk
from .scout import Candidate

# The VIX and short selling were tried as well: on 2021-2023 they made the forecasts slightly worse.
FACTS = ("relative_volume", "premarket_volume", "beyond_premarket", "gap_atr", "week_return", "beyond_month",
         "atr_pct", "dollar_volume_m", "market_agrees", "candle_body", "range_atr", "spread_bps", "cost_atr")
LOGS = {"relative_volume", "premarket_volume", "atr_pct", "dollar_volume_m", "spread_bps", "cost_atr", "range_atr"}
SIDED = ("gap_atr", "week_return", "beyond_month", "market_agrees")    # may matter differently for buys


def features(c: Candidate) -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    for name in FACTS:
        v = c.facts.get(name)
        out[name] = math.log(max(v, 1e-6)) if v is not None and name in LOGS else v
    buy = 1.0 if c.direction > 0 else 0.0
    out["buy"] = buy
    for name in SIDED:
        out[f"buy*{name}"] = None if out[name] is None else buy * out[name]
    return out


class Model:
    """expected net profit = base + sum of weight * (value - mean) / spread, in basis points."""

    def __init__(self, data: dict):
        self.data = data
        self.base, self.terms = data["base"], data["terms"]
        for t in self.terms:
            if not all(math.isfinite(t[k]) for k in ("low", "high", "usual", "mean", "sd", "weight")) or t["sd"] <= 0:
                raise ValueError(f"unusable numbers for {t['name']} in the forecast model")

    @classmethod
    def load(cls, name: str) -> "Model":
        """A model file next to this module, or a path."""
        path = Path(__file__).parent / name
        return cls(json.loads((path if path.exists() else Path(name)).read_text()))

    def predict(self, x: dict[str, float | None]) -> float:
        total = self.base
        for t in self.terms:
            v = x.get(t["name"])
            v = t["usual"] if v is None else min(max(v, t["low"]), t["high"])      # no wild guesses
            total += t["weight"] * (v - t["mean"]) / t["sd"]
        return total


class ForecastDesk(Desk):
    name, role = "forecast", "Expected profit after costs, learned from past trades with similar facts"

    def __init__(self, cfg, model: Model):
        super().__init__(cfg)
        self.model = model

    def review(self, c, morning):
        c.facts["forecast"] = value = self.model.predict(features(c))
        if value <= 0:
            c.objections.append(f"forecast {value:+.1f} bps after costs")
