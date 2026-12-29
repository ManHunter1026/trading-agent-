"""Teach the Forecast desk from past days.

    python3 -m tradingfirm.inplay.learn --start 2021-01-04 --end 2023-12-29 --out model.json

Every stock in play that the rules allow is traded once, alone, through the same simulated
broker the team uses. The model learns which facts went with a profit after costs.
Judge it only on days it has not seen.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path

from ..brokers.paper import PaperBroker
from ..config import FirmConfig
from ..data.alpaca import NY, REGULAR_OPEN
from ..data.validation import DataQualityError
from ..models import Bar, Order, Side
from .desks import Morning, meeting
from .firm import gap_at, session_minutes
from .forecast import Model, features
from .market_data import Store
from .outside_data import OutsideFacts
from .scout import Candidate, Scout, open_scout

Example = tuple[str, dict, float]             # day, features, net profit in basis points


def trade_alone(c: Candidate, rows: list[list], gap: float, cfg: FirmConfig) -> float | None:
    """Net profit in basis points if the breakout happens, else None."""
    d, start = date.fromisoformat(c.day), cfg.inplay.range_minutes
    opened, length = datetime.combine(d, REGULAR_OPEN, NY), session_minutes(d)
    broker = PaperBroker(cfg.broker)
    broker.cash, qty = 1e9, 1000
    broker.submit(Order(c.symbol, Side.BUY if c.direction > 0 else Side.SELL, qty, opened, "", trigger=c.trigger,
                        stop_distance=cfg.inplay.stop_atr * c.atr or None))
    bar = entry = None
    for m, o, h, l, close, v in rows:
        if not start <= m < length:
            continue
        broker.spreads = {c.symbol: gap_at(gap, m, start)}
        bar = Bar(c.symbol, opened + timedelta(minutes=m), o, h, l, close, v)
        fills, trades = broker.process_bar(bar)
        if fills and entry is None:            # a stop-out is a fill, too
            entry = fills[0].price
        if trades:
            return trades[0].pnl / (qty * entry) * 1e4
    if c.symbol not in broker.positions:
        return None
    _, trades = broker.flatten(c.symbol, bar.close, bar.ts, "close")
    return trades[0].pnl / (qty * entry) * 1e4


# ---- the arithmetic ---------------------------------------------------------
def quantile(ordered: list[float], q: float) -> float:
    at = q * (len(ordered) - 1)
    i = int(at)
    return ordered[i] + (at - i) * (ordered[min(i + 1, len(ordered) - 1)] - ordered[i])


def solve(a: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination with pivoting."""
    n, m = len(b), [row[:] + [y] for row, y in zip(a, b)]
    for i in range(n):
        p = max(range(i, n), key=lambda r: abs(m[r][i]))
        m[i], m[p] = m[p], m[i]
        for r in range(i + 1, n):
            f = m[r][i] / m[i][i]
            for k in range(i, n + 1):
                m[r][k] -= f * m[i][k]
    x = [0.0] * n
    for i in reversed(range(n)):
        x[i] = (m[i][n] - sum(m[i][k] * x[k] for k in range(i + 1, n))) / m[i][i]
    return x


CAUTIONS = (0.003, 0.01, 0.03, 0.1, 0.3, 1.0, 3.0)


def study(examples: list[Example]) -> Callable[[float], dict]:
    """Ridge regression. Returns a function from `caution` (higher = trust the past less, so smaller
    weights) to a finished model. The slow part does not depend on the caution and is done once."""
    n = len(examples)
    base = sum(y for _, _, y in examples) / n
    terms, columns = [], []
    for name in examples[0][1]:
        seen = sorted(x[name] for _, x, _ in examples if x[name] is not None)
        if len(seen) < n / 2:
            continue                                                       # mostly unknown: leave it out
        low, high, usual = quantile(seen, 0.01), quantile(seen, 0.99), quantile(seen, 0.5)
        col = [min(max(usual if x[name] is None else x[name], low), high) for _, x, _ in examples]
        mean = sum(col) / n
        sd = (sum((v - mean) ** 2 for v in col) / n) ** 0.5 + 1e-9
        terms.append({"name": name, "low": low, "high": high, "usual": usual, "mean": mean, "sd": sd})
        columns.append([(v - mean) / sd for v in col])
    a = [[sum(p * q for p, q in zip(c, d)) for d in columns[:i + 1]] for i, c in enumerate(columns)]
    b = [sum(v * (y - base) for v, (_, _, y) in zip(c, examples)) for c in columns]

    def model(caution: float) -> dict:
        k = range(len(terms))
        full = [[a[max(i, j)][min(i, j)] + (caution * n if i == j else 0.0) for j in k] for i in k]
        return {"base": base, "caution": caution, "trades": n,
                "terms": [{**t, "weight": w} for t, w in zip(terms, solve(full, b))]}
    return model


def best_caution(examples: list[Example], folds: int = 5) -> float:
    """The caution that best forecasts days left out of the lessons, tried on five stretches of days."""
    days = sorted({day for day, _, _ in examples})
    fold = {day: i * folds // len(days) for i, day in enumerate(days)}
    error = dict.fromkeys(CAUTIONS, 0.0)
    for f in range(folds):
        learned = study([e for e in examples if fold[e[0]] != f])
        left_out = [e for e in examples if fold[e[0]] == f]
        for caution in CAUTIONS:
            m = Model(learned(caution))
            error[caution] += sum((y - m.predict(x)) ** 2 for _, x, y in left_out)
    return min(error, key=error.get)


def fit(examples: list[Example], caution: float | None = None) -> dict:
    if len(examples) < 1000:
        raise ValueError(f"only {len(examples)} past trades; that is too few to learn from")
    cap = quantile(sorted(abs(y) for _, _, y in examples), 0.99)         # one freak trade must not decide
    examples = [(day, x, min(max(y, -cap), cap)) for day, x, y in examples]
    return study(examples)(best_caution(examples) if caution is None else caution)


# ---- gathering the past -------------------------------------------------------
_scout: Scout | None = None
_cfg: FirmConfig | None = None
_outside: OutsideFacts | None = None


def _start(root: str, cfg: FirmConfig, first: int, last: int) -> None:
    global _scout, _cfg, _outside
    _cfg = deepcopy(cfg)
    _cfg.inplay.forecast = ""                 # the model must not choose its own lessons
    _scout = open_scout(Store(root), _cfg.inplay, first, last)
    _outside = OutsideFacts(_scout.store, _scout.book.days)


def _lessons(days: list[str]) -> list[Example]:
    desks, store, out = meeting(_cfg.inplay, allow_short=True), _scout.store, []
    for day in days:
        morning = Morning(day, store.load(f"minutes/{day}"), _outside(day), store.load(f"spreads/{day}"))
        for c in _scout.rank(day):
            for desk in desks:
                desk.review(c, morning)
                if c.objections:
                    break
            else:
                net = trade_alone(c, morning.minutes.get(c.symbol, []), morning.spreads[c.symbol], _cfg)
                if net is not None:
                    out.append((day, features(c), net))
    return out


def lessons(root: str, cfg: FirmConfig, start: date, end: date, workers: int = 2) -> list[Example]:
    days = sorted(p.name[:10] for p in (Path(root) / "minutes").glob("*.json.gz"))
    days = [d for d in days if start.isoformat() <= d <= end.isoformat()]
    blocks = [days[i:i + 48] for i in range(0, len(days), 48)]
    with ProcessPoolExecutor(workers, initializer=_start, initargs=(root, cfg, start.year, end.year)) as pool:
        return [e for part in pool.map(_lessons, blocks) for e in part]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--start", type=date.fromisoformat, required=True)
    p.add_argument("--end", type=date.fromisoformat, required=True)
    p.add_argument("--dir", default="data/inplay")
    p.add_argument("--caution", type=float, help="fixed value instead of the one that forecasts best")
    p.add_argument("--out", required=True)
    a = p.parse_args(argv)
    cfg = FirmConfig.for_profile("uk_us", "inplay")
    try:
        learned = fit(lessons(a.dir, cfg, a.start, a.end), a.caution)
    except (ValueError, DataQualityError) as e:
        print(f"Nothing learned: {e}", file=sys.stderr)
        return 4
    model = {"learned_from": [a.start.isoformat(), a.end.isoformat()], "stop_atr": cfg.inplay.stop_atr, **learned}
    Path(a.out).write_text(json.dumps(model, indent=1) + "\n")
    print(f"Learned from {model['trades']:,} past trades (average {model['base']:+.1f} bps, "
          f"caution {model['caution']}). Strongest facts:", file=sys.stderr)
    for t in sorted(model["terms"], key=lambda t: -abs(t["weight"]))[:8]:
        print(f"  {t['name']:<22} {t['weight']:+.1f}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
