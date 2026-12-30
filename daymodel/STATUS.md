# Paper trading record: day-model desk (machine learning, out by the close)

Simulated money. Rules frozen since 2026-12-29. Updated through 2026-12-29, session 1. It only buys, and only with its own money that has already settled.

| | Bot | SPY, simply held |
|---|---|---|
| Value of $100,000 | $99,783 | $100,000 |
| Return after costs | -0.22% | +0.00% |
| Worst drop | 0.22% | 0.00% |
| Trades finished, won | 23, 30% | |

**Verdict: too early. Judge it after 252 sessions (about a year).**

By now, 9 out of 10 stretches like the test years would show between -1.2% and +1.3%. It is inside that range.

## 2026-12-29

Bought at the open, sold at the close: 23 stocks, result -$217, best MPC +2.5%, worst CRWV -4.6%. 7 of 23 won.

## Live-trading gate

| Check | Now | Needs | |
|---|---|---|---|
| win_rate | 0.30 | >= 0.95 | ❌ |
| trades | 23.00 | >= 200.00 | ❌ |
| trading_days | 1.00 | >= 20.00 | ❌ |
| profit_factor | 0.38 | >= 1.50 | ❌ |
| expectancy | -9.43 | > 0.00 | ❌ |
| max_drawdown_pct | 0.22 | <= 10.00 | ✅ |

Live trading: **locked**

Drops are measured at the close. Taxes and currency costs are not included.
