# Paper trading record: bargain desk (holds one night)

Simulated money. Rules frozen since 2026-12-29. Updated through 2026-12-30, session 2. It only buys, and only with its own money that has already settled.

| | Bot | SPY, simply held |
|---|---|---|
| Value of $100,000 | $100,005 | $99,095 |
| Return after costs | +0.01% | -0.90% |
| Worst drop | 0.00% | 0.90% |
| Trades finished, won | 2, 100% | |

**Verdict: too early. Judge it after 252 sessions (about a year).**

By now, 9 out of 10 stretches like the test years would show between -0.6% and +0.7%. It is inside that range.

## 2026-12-30

Morning: sold 2 stocks, result +$7, best FLEX +0.4%, worst MRNA +0.4%.

Evening: 7 of 100 orders filled, 6% of the money in use: APLD, CELH, CHTR, CRWD, IREN, S, ZS.

## Live-trading gate

| Check | Now | Needs | |
|---|---|---|---|
| win_rate | 1.00 | >= 0.95 | ✅ |
| trades | 2.00 | >= 200.00 | ❌ |
| trading_days | 2.00 | >= 20.00 | ❌ |
| profit_factor | inf | >= 1.50 | ✅ |
| expectancy | 3.51 | > 0.00 | ✅ |
| max_drawdown_pct | 0.00 | <= 10.00 | ✅ |

Live trading: **locked**

Drops are measured at the close. Taxes and currency costs are not included.
