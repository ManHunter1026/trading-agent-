# Paper trading record: day trading SPY, QQQ (uk_us)

Simulated money. Rules frozen since 2026-12-28. Updated through 2026-12-30, session 3. Everything is sold by each close.

| | Bot | SPY, simply held |
|---|---|---|
| Value of $100,000 | $99,989 | $98,579 |
| Return after costs | -0.01% | -1.42% |
| Worst drop | 0.47% | 1.42% |

**Verdict: too early. Judge it after 120 sessions (about half a year).**

## Live-trading gate

| Check | Now | Needs | |
|---|---|---|---|
| win_rate | 0.67 | >= 0.95 | ❌ |
| trades | 3.00 | >= 200.00 | ❌ |
| trading_days | 3.00 | >= 20.00 | ❌ |
| profit_factor | 0.79 | >= 1.50 | ❌ |
| expectancy | -3.76 | > 0.00 | ❌ |
| max_drawdown_pct | 0.47 | <= 10.00 | ✅ |

Live trading: **locked**

## Trades on 2026-12-30 (3)

| Fund | | Shares | In | Out | Profit |
|---|---|---|---|---|---|
| SPY | short | 68 | 11:30 at 731.86 | 12:30 at 731.57 | $+20 |
| QQQ | short | 70 | 14:00 at 667.97 | 15:30 at 668.73 | $-54 |
| SPY | short | 68 | 13:00 at 729.98 | 15:59 at 729.63 | $+24 |

Taxes, currency costs and interest on cash are not included.
