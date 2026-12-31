# Paper trading record: closing desk (holds 1 to 5 days)

Simulated money. Rules frozen since 2026-12-29. Updated through 2026-12-30, session 2. It only buys, and only with its own money, so it is the same for every account profile.

| | Bot | SPY, simply held |
|---|---|---|
| Value of $100,000 | $99,926 | $99,095 |
| Return after costs | -0.07% | -0.90% |
| Worst drop | 0.07% | 0.90% |
| Money in use now | 54% | 100% |

Included above: +$6 from Treasury bills, where money that no rule wants waits (now $46,265).

**Verdict: too early. Judge it after 252 sessions (about a year).**

By now, 9 out of 10 stretches like the test years would show between -0.6% and +0.7%. It is inside that range.

| Rule | Return | Usual range by now | Trades | Won | Holds now |
|---|---|---|---|---|---|
| Panic: buy a close near the day's low | -0.13% | -1.1% to +1.2% | 1 | 0% | IWM |
| Panic after three bad days | -0.01% | -1.0% to +1.2% | 0 | - | SPY, QQQ, IWM, EFA, EEM |
| Dip in a rising fund | +0.01% | -1.0% to +1.0% | 0 | - | nothing |
| Bonds at month end | -0.17% | -0.5% to +0.5% | 0 | - | IEF, TLT |

## Live-trading gate

| Check | Now | Needs | |
|---|---|---|---|
| win_rate | 0.00 | >= 0.95 | ❌ |
| trades | 1.00 | >= 200.00 | ❌ |
| trading_days | 2.00 | >= 20.00 | ❌ |
| profit_factor | 0.00 | >= 1.50 | ❌ |
| expectancy | -33.56 | > 0.00 | ❌ |
| max_drawdown_pct | 0.07 | <= 10.00 | ✅ |

Live trading: **locked**

Drops are measured at the close. Taxes and currency costs are not included.
