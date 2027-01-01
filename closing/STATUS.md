# Paper trading record: closing desk (holds 1 to 5 days)

Simulated money. Rules frozen since 2026-12-29. Updated through 2026-12-31, session 3. It only buys, and only with its own money, so it is the same for every account profile.

| | Bot | SPY, simply held |
|---|---|---|
| Value of $100,000 | $99,400 | $98,253 |
| Return after costs | -0.60% | -1.75% |
| Worst drop | 0.60% | 1.75% |
| Money in use now | 24% | 100% |

Included above: +$23 from Treasury bills, where money that no rule wants waits (now $75,564).

**Verdict: too early. Judge it after 252 sessions (about a year).**

By now, 9 out of 10 stretches like the test years would show between -0.8% and +0.9%. It is inside that range.

| Rule | Return | Usual range by now | Trades | Won | Holds now |
|---|---|---|---|---|---|
| Panic: buy a close near the day's low | -0.29% | -1.3% to +1.5% | 2 | 0% | nothing |
| Panic after three bad days | -0.61% | -1.3% to +1.4% | 0 | - | SPY, QQQ, IWM, EFA, EEM |
| Dip in a rising fund | +0.06% | -1.2% to +1.3% | 0 | - | nothing |
| Bonds at month end | -1.55% | -0.6% to +0.7% | 2 | 0% | nothing |

## Live-trading gate

| Check | Now | Needs | |
|---|---|---|---|
| win_rate | 0.00 | >= 0.95 | ❌ |
| trades | 4.00 | >= 200.00 | ❌ |
| trading_days | 3.00 | >= 20.00 | ❌ |
| profit_factor | 0.00 | >= 1.50 | ❌ |
| expectancy | -117.18 | > 0.00 | ❌ |
| max_drawdown_pct | 0.60 | <= 10.00 | ✅ |

Live trading: **locked**

Drops are measured at the close. Taxes and currency costs are not included.
