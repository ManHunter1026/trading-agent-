# Paper trading record: day-model desk (machine learning, out by the close)

Simulated money. Rules frozen since 2026-12-29. Updated through 2026-12-31, session 3. It only buys, and only with its own money that has already settled.

| | Bot | SPY, simply held |
|---|---|---|
| Value of $100,000 | $99,053 | $98,253 |
| Return after costs | -0.95% | -1.75% |
| Worst drop | 0.95% | 1.75% |
| Trades finished, won | 69, 26% | |

**Verdict: too early. Judge it after 252 sessions (about a year).**

By now, 9 out of 10 stretches like the test years would show between -2.1% and +2.2%. It is inside that range.

## 2026-12-31

Bought at the open, sold at the close: 22 stocks, result -$124, best SE +2.9%, worst CRCL -2.5%. 10 of 22 won.

## Live-trading gate

| Check | Now | Needs | |
|---|---|---|---|
| win_rate | 0.26 | >= 0.95 | ❌ |
| trades | 69.00 | >= 200.00 | ❌ |
| trading_days | 3.00 | >= 20.00 | ❌ |
| profit_factor | 0.26 | >= 1.50 | ❌ |
| expectancy | -13.73 | > 0.00 | ❌ |
| max_drawdown_pct | 0.95 | <= 10.00 | ✅ |

Live trading: **locked**

Drops are measured at the close. Taxes and currency costs are not included.
