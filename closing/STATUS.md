# Paper trading record: closing desk (holds 1 to 5 days)

Simulated money. Rules frozen since 2026-12-29. Updated through 2026-12-29, session 1. It only buys, and only with its own money, so it is the same for every account profile.

| | Bot | SPY, simply held |
|---|---|---|
| Value of $100,000 | $99,988 | $100,000 |
| Return after costs | -0.01% | +0.00% |
| Worst drop | 0.01% | 0.00% |
| Money in use now | 30% | 100% |

Included above: -$7 from Treasury bills, where money that no rule wants waits (now $70,270).

**Verdict: too early. Judge it after 252 sessions (about a year).**

By now, 9 out of 10 stretches like the test years would show between -0.5% and +0.5%. It is inside that range.

| Rule | Return | Usual range by now | Trades | Won | Holds now |
|---|---|---|---|---|---|
| Panic: buy a close near the day's low | -0.01% | -0.8% to +0.8% | 0 | - | EEM |
| Panic after three bad days | -0.01% | -0.7% to +0.8% | 0 | - | nothing |
| Dip in a rising fund | -0.01% | -0.7% to +0.7% | 0 | - | nothing |
| Bonds at month end | -0.02% | -0.3% to +0.4% | 0 | - | IEF, TLT |

## Live-trading gate

| Check | Now | Needs | |
|---|---|---|---|
| win_rate | 0.00 | >= 0.95 | ❌ |
| trades | 0.00 | >= 200.00 | ❌ |
| trading_days | 1.00 | >= 20.00 | ❌ |
| profit_factor | 0.00 | >= 1.50 | ❌ |
| expectancy | 0.00 | > 0.00 | ❌ |
| max_drawdown_pct | 0.01 | <= 10.00 | ✅ |

Live trading: **locked**

Drops are measured at the close. Taxes and currency costs are not included.
