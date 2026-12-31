# Paper trading record: day-model desk (machine learning, out by the close)

Simulated money. Rules frozen since 2026-12-29. Updated through 2026-12-30, session 2. It only buys, and only with its own money that has already settled.

| | Bot | SPY, simply held |
|---|---|---|
| Value of $100,000 | $99,177 | $99,095 |
| Return after costs | -0.82% | -0.90% |
| Worst drop | 0.82% | 0.90% |
| Trades finished, won | 47, 17% | |

**Verdict: too early. Judge it after 252 sessions (about a year).**

By now, 9 out of 10 stretches like the test years would show between -1.7% and +1.8%. It is inside that range.

## 2026-12-30

Bought at the open, sold at the close: 24 stocks, result -$607, best ABT +0.8%, worst CRCL -5.1%. 1 of 24 won.

## Live-trading gate

| Check | Now | Needs | |
|---|---|---|---|
| win_rate | 0.17 | >= 0.95 | ❌ |
| trades | 47.00 | >= 200.00 | ❌ |
| trading_days | 2.00 | >= 20.00 | ❌ |
| profit_factor | 0.15 | >= 1.50 | ❌ |
| expectancy | -17.52 | > 0.00 | ❌ |
| max_drawdown_pct | 0.82 | <= 10.00 | ✅ |

Live trading: **locked**

Drops are measured at the close. Taxes and currency costs are not included.
