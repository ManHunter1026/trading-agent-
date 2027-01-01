# Paper trading record: day trading SPY, QQQ (uk_us)

Simulated money. Rules frozen since 2026-12-28. Updated through 2026-12-31, session 4. Everything is sold by each close.

| | Bot | SPY, simply held |
|---|---|---|
| Value of $100,000 | $100,172 | $97,703 |
| Return after costs | +0.17% | -2.30% |
| Worst drop | 0.73% | 2.30% |

**Verdict: too early. Judge it after 120 sessions (about half a year).**

## Live-trading gate

| Check | Now | Needs | |
|---|---|---|---|
| win_rate | 0.80 | >= 0.95 | ❌ |
| trades | 5.00 | >= 200.00 | ❌ |
| trading_days | 4.00 | >= 20.00 | ❌ |
| profit_factor | 4.16 | >= 1.50 | ✅ |
| expectancy | 34.33 | > 0.00 | ✅ |
| max_drawdown_pct | 0.73 | <= 10.00 | ✅ |

Live trading: **locked**

## Trades on 2026-12-31 (2)

| Fund | | Shares | In | Out | Profit |
|---|---|---|---|---|---|
| QQQ | short | 70 | 10:30 at 663.96 | 15:30 at 662.97 | $+68 |
| SPY | short | 68 | 10:30 at 725.16 | 15:30 at 723.47 | $+115 |

Taxes, currency costs and interest on cash are not included.
