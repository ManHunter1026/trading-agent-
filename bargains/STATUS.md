# Paper trading record: bargain desk (holds one night)

Simulated money. Rules frozen since 2026-12-29. Updated through 2026-12-31, session 3. It only buys, and only with its own money that has already settled.

| | Bot | SPY, simply held |
|---|---|---|
| Value of $100,000 | $99,993 | $98,253 |
| Return after costs | -0.01% | -1.75% |
| Worst drop | 0.01% | 1.75% |
| Trades finished, won | 9, 56% | |

**Verdict: too early. Judge it after 252 sessions (about a year).**

By now, 9 out of 10 stretches like the test years would show between -0.8% and +0.9%. It is inside that range.

## 2026-12-31

Morning: sold 7 stocks, result -$13, best ZS +0.8%, worst IREN -0.8%.

Evening: 2 of 100 orders filled, 2% of the money in use: IONQ, MP.

## Live-trading gate

| Check | Now | Needs | |
|---|---|---|---|
| win_rate | 0.56 | >= 0.95 | ❌ |
| trades | 9.00 | >= 200.00 | ❌ |
| trading_days | 3.00 | >= 20.00 | ❌ |
| profit_factor | 0.76 | >= 1.50 | ❌ |
| expectancy | -0.68 | > 0.00 | ❌ |
| max_drawdown_pct | 0.01 | <= 10.00 | ✅ |

Live trading: **locked**

Drops are measured at the close. Taxes and currency costs are not included.
