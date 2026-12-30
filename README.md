# Trading Firm: a multi-agent day-trading bot (paper first)

A day-trading bot organised like a small trading firm. Each desk is an agent with
one job. Desks talk only through a message bus, and every decision is journaled.
**It paper trades only.** A compliance desk keeps live trading locked until the
paper track record passes a strict gate, and even then a human has to sign off.

## The desks

| Desk | Agent | Job |
|---|---|---|
| Market data | `DataDesk` | Ingests bars and maintains history, VWAP, ATR and the opening range. Publishes `snapshot`. |
| Research | `MomentumAnalyst`, `MeanReversionAnalyst`, `OpeningRangeAnalyst` | Each publishes its own `signal` (direction + confidence + reason). |
| Portfolio manager | `PortfolioManager` | Weighted vote of the analysts. Strong consensus becomes a `proposal` with an ATR stop and target. |
| Risk | `RiskManager` | Veto power. Sizes trades by stop distance, enforces exposure and position limits, blocks new entries near the close, and runs a daily-loss kill switch. |
| Execution | `ExecutionTrader` | The only desk that touches the broker. Routes orders, processes fills, flattens positions. |
| Compliance | `ComplianceOfficer` | Keeps the books, computes metrics and evaluates the live-trading gate. |

Each 1-minute bar flows: execution fills → data → analysts → PM → risk → execution queues → compliance marks equity.
All positions are flattened at the close, so nothing is held overnight.

The paper broker is deliberately pessimistic:
- Orders fill at the **next** bar's open, so there is no look-ahead.
- Fills include slippage and commission.
- If a bar touches both the stop and the target, the stop is assumed to hit.
- A gap through the stop fills at the open, not at the stop price.

## Run it

```bash
python3 -m tradingfirm.run --days 30 --symbols AAPL,MSFT,NVDA
python3 -m tradingfirm.download --start 2025-01-01 --end 2025-12-31   # real 1-min bars from Alpaca
python3 -m tradingfirm.run --csv data/bars.csv --end 2025-09-30         # tune on Jan-Sep
python3 -m tradingfirm.run --csv data/bars.csv --start 2025-10-01       # judge on unseen Oct-Dec
python3 -m tradingfirm.run --config my_config.json    # override any value in config.py
python3 -m pytest -q
```

### Strategies

`--strategy fast` (default) is the original minute-by-minute style. `--strategy slow` makes at most one
entry per stock per day, decided every 30 minutes by a 2-of-3 vote (`noise_breakout`, `wide_range`,
`daily_trend`), with a stop of half an average daily range, and holds until the close. It needs 20
sessions of history before `daily_trend` votes. `gap_fade` is available but not used by default.

```bash
python3 -m tradingfirm.run --csv data/bars.csv --strategy slow --profile india_lrs
```

`--strategy swing` works on daily bars: it holds up to 20 stocks from a wide list for weeks, overnight,
re-ranked monthly. The preset holds the least volatile stocks and moves to cash while the whole list is
below its 200-day average. It is long-only and never borrows, so both account profiles trade it the same way.
Judge it against simply holding SPY, not just against zero.

```bash
python3 -m tradingfirm.download --symbols sp100_2016 --asof 2016-01-04 --timeframe 1Day \
    --start 2016-01-01 --end 2021-12-31 --out data/daily.csv
python3 -m tradingfirm.download --symbols SPY --timeframe 1Day \
    --start 2016-01-01 --end 2021-12-31 --out data/spy.csv
python3 -m tradingfirm.run --strategy swing --csv data/daily.csv --trade-from 2017-01-03 --benchmark data/spy.csv
```

This strategy has its own gate. The win-rate rule is off; instead it must beat SPY after costs **and**
have a smaller worst drop, over at least 252 sessions and 20 trades. Profit factor, expectancy and the
10% drawdown limit still apply. Without `--benchmark` the SPY checks fail.

### Stocks in play (`--strategy inplay`)

A day-trading team. Each morning it ranks every liquid US stock by how unusual its first five minutes of
volume are, takes the top of that list, and trades only if the price breaks out of its opening range.
Everything is sold by the close. The base rules come from Zarattini, Barbon & Aziz, *A Profitable Day
Trading Strategy For The U.S. Equity Market* (2024).

| Desk | Checks | Source |
|---|---|---|
| Scout | Unusual opening volume, among stocks over $5 that trade 1M+ shares a day | Alpaca |
| Direction, gap, pre-market, volatility | First candle, overnight gap, activity before the open, usual daily range | Alpaca |
| Market | SPY's first minutes; the VIX fear index | Alpaca; Cboe |
| Events | Company filings (8-K) since yesterday's close, with the exact time | SEC |
| Short selling | Share of volume sold short, against its own average | FINRA |
| Cost | The live gap between bid and ask | Alpaca |
| Rules, limits | Short-sale rule, account limits, and the agreed range for each fact. A missing fact means no trade | |
| Risk, execution, compliance | Size, stops, daily loss limit, flat by the close, the live-trading gate | |

```bash
python3 -m tradingfirm.inplay.prepare --start 2021-01-04 --end 2023-12-29    # about an hour, can be resumed
python3 -m tradingfirm.run --strategy inplay --start 2021-01-04 --end 2023-12-29
```

What keeps the test honest: tickers are discovered from the price data itself, so companies that later
collapsed are in it; volumes and ranges are adjusted only for splits that had already happened; if a
breakout and its stop fall in the same minute, the stop counts; and every trade pays the bid/ask gap
that was really quoted for that stock at that time of day.

After those costs the published rules lose money, so a Forecast desk makes the final choice. It is a small
model (a weighted sum of the facts above) that learned from every stock in play of the past which facts go
with a profit after costs. It trades the best forecasts and refuses expected losers. To teach it yourself:

```bash
python3 -m tradingfirm.inplay.learn --start 2021-01-04 --end 2023-12-29 --out model.json
```

**Result: it does not make money, so do not trade it.** On 2022 and 2023, each forecast from earlier years
only, it earned +12.4% and +6.0%. On 2024-2026, which it had never seen, it lost:

| 2024-2026, after costs, run once | Return | Worst drop | Profit factor | Trades |
|---|---|---|---|---|
| `uk_us` (buys and shorts) | -23.9% | 26.4% | 0.91 | 5,403 |
| `india_lrs` (buys only) | -9.2% | 10.9% | 0.93 | 2,799 |

Why: the edge itself faded. Before costs, the stocks it picked earned 0.26% a trade on 2021-2023 (each year
forecast from the other two) but only 0.04% on 2024-2026, while the cost of a round trip rose from 0.12% to
0.15%. VIX and short-selling data made the forecasts slightly worse on 2021-2023 and were left out. Company
filings are untested.

### Index (`--strategy index`)

SPY and QQQ only, because they cost almost nothing to trade. Every 30 minutes from 10:00 it asks whether
the price has moved further from the open than it usually has by that time of day (the average of the last
14 sessions). Further up: buy. Further down: sell short. Back inside: get out. Everything is sold by the
close. The rules are those of Zarattini, Aziz & Barbon, *Beat the Market* (2024), without borrowing, plus a
far-away safety stop.

```bash
python3 -m tradingfirm.download --symbols SPY,QQQ --start 2023-12-01 --end 2026-12-24 --out data/index.csv
python3 -m tradingfirm.run --strategy index --csv data/index.csv --trade-from 2024-01-02 --profile uk_us
```

| After costs: return, worst drop | 2016-2020 (extra check) | 2021-2023 (used to choose it) | 2024-2026 (never seen, run once) |
|---|---|---|---|
| `uk_us` (buys and shorts) | +22.5%, 9.5% | +37.6%, 5.2% | +14.5%, 10.1% |
| `india_lrs` (buys only) | +8.4%, 4.6% | +19.2%, 2.7% | +0.9%, 5.3% |
| SPY, simply held (dividends included) | +114.6%, 33.8% | +32.8%, 24.5% | +61.4%, 18.8% |

Over all 11 years that is about 6% a year with shorts and 2.5% without, and 4 of the 11 years with shorts
were flat or slightly negative. The rule's authors already had the years up to early 2024, so 2024-2026 is
the fairest test: still positive, but much weaker, and chance alone can't be ruled out.

The same rule was also tried on the 14 next most traded funds (IWM, HYG, EEM, GLD, TLT, LQD, EFA, XLF, GDX,
XLK, DIA, XLE, XLV, FXI) over 2016-2023. None passed: they cost more to trade than the rule earns there.

### Indian markets: tested, not used

Both tests use index prices as a stand-in for the funds (BANKBEES, NIFTYBEES), Indian charges at 5 lakh rupees a trade, and an
**assumed** slippage. Rules were written down before any result, with nothing tuned for India. The research scripts are not in this repo.

**Same day (the `index` rule on BANK NIFTY, 2015 to April 2026):** a loss. Round trip about 6.5 bp, of which 1 bp a fill is assumed.

| After charges | 2015-2020 | 2021-2026 | Worst drop 2021-2026 |
|---|---|---|---|
| Buys and shorts | -23.4% | -36.6% | 45.6% |
| Buys only | -2.9% | -13.7% | 22.7% |

**One to five days (NIFTY 50 and BANK NIFTY, buys only, 2010-10-18 to 2018):** none of five rules passed. Round trip about 8.7 bp, of
which 3 bp a fill is assumed. A pass needed a 95% range above zero and more per day held than owning the index (4.2 bp).

| Rule | Trades | Net per trade, bp (95% range) |
|---|---|---|
| Buy a pullback | 145 | +10.0 (-30 to +54) |
| Buy after three falls | 250 | -1.5 (-30 to +25) |
| Buy a 20-day high | 263 | +15.7 (-21 to +52) |
| Hold overnight only | 4033 | +2.3 (-0.0 to +4.7) |
| Turn of the month | 198 | +22.6 (-27 to +72) |

2019-2026 was deliberately not run for the one-to-five-day rules, so it is still unseen.

### Closing auction (`tradingfirm.closing`): on paper trial, not proven

Buys large funds in the closing auction and holds them one to five days. Buys only, never borrows, so it is the
same for both account profiles. Eight published rules were run once, unchanged, on the years after their authors'
data. Pass marks were written down first. Four earned a paper trial; none met every mark for "proven".

| Rule | Unseen years, after costs | Worst drop | |
|---|---|---|---|
| `panic`: close near the day's low ([Pagonidis 2013](https://www.naaim.org/wp-content/uploads/2014/04/00V_Alexander_Pagonidis_The-IBS-Effect-Mean-Reversion-in-Equity-ETFs-1.pdf)) | +5.8% a year | 10.7% | trial |
| `panic_rsi`: steep three-day fall (same paper) | +4.2% | 17.6% | trial |
| `rsi25`: dip in a rising fund ([Connors & Alvarez 2009](https://tradingmarkets.com/recent/does-mean-reversion-still-work-1593757)) | +4.2% | 13.3% | trial |
| `month_end_bonds` ([Hartley & Schwarz 2019](https://rodneywhitecenter.wharton.upenn.edu/wp-content/uploads/2019/12/17-19.Schwarz.pdf)) | +2.4% | 5.7% | trial |
| Turn of the month, stocks | +2.7% | 26.0% | failed: could be luck |
| Opening range, QQQ | +5.7% | 34.8% | failed: could be luck |
| Front-running rebalancers | -0.8% | 13.3% | failed |
| Last half hour, SPY | -4.0% | 36.3% | failed |

This code, a quarter of the money per rule, November 2016 to December 2026: +5.7% a year, worst drop 6.5%. The rules
use only 14% of the money on average; the rest waits in a Treasury-bill fund (`BIL`) while bills pay at least 1% a
year. That interest is 1.6 of the 5.7 points. SPY held made far more (+310% in total against +76%) with a 33.7% drop.
Expect less than the test: the four rules were picked on these same years.

**Prediction models.** Next-day or same-day direction: ridge, LightGBM and Chronos-2 were all right less often than
always saying "up" (5 of 5 failed). Size of tomorrow's move: a simple model of recent swings plus the VIX clearly beat
the usual averages, but sizing this desk with it lowered the reward per risk, so it is not used. The research
scripts are not in this repo.

```bash
python3 -m tradingfirm.paper_close --test-from 2016-11-01      # repeat the test (many price requests, takes minutes)
```

### Forward paper test

`python3 -m tradingfirm.paper_day --profile uk_us --dir paper_record/uk_us` advances a simulated $100,000
account by every session completed since the last run, day trading with the index strategy. It places no
broker orders. Finished days are never recalculated, a new record can't be backdated, and it refuses to
continue if the strategy settings change. (`tradingfirm.paper` does the same for the swing strategy, `tradingfirm.paper_close` for the closing desk.)

`.github/workflows/paper.yml` runs it after each US session for both account profiles and saves the
records on the `paper-record` branch; open `STATUS.md` there to see how each is doing. To turn it on:

1. Add the repository secrets `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` (paper-account keys) under
   Settings > Secrets and variables > Actions.
2. Merge the workflow into the default branch (GitHub only runs schedules from there).
3. Start the first run from Actions > Paper trading > Run workflow.

Each run writes `reports/paper_<time>/` containing `summary.json`, `trades.csv` and `journal.jsonl` (every proposal, risk decision, order, fill and trade, with reasons).

## The live-trading gate

Live trading requires **all** of these on the paper record (`GateConfig`):

| Check | Default |
|---|---|
| Win rate ("accuracy") | ≥ 95% |
| Trades | ≥ 200 |
| Trading days | ≥ 20 |
| Profit factor | ≥ 1.5 |
| Expectancy (avg net $/trade) | > 0 |
| Max drawdown | ≤ 10% |

Then `--live --track-record <summary.json>`, plus the env var `TRADINGFIRM_LIVE_ACK`.
No live broker is connected yet (`brokers/live.py`), so live mode still refuses on purpose.

### Why accuracy alone is not the gate

A 95% win rate can still lose money: 19 wins of $10 and one loss of $1,000 is a 95% win rate and a net loss.
Strategies with very high win rates usually get there by taking small profits and letting losses run, which is the riskiest profile there is.
That is why profit factor, expectancy and drawdown are also required (see `test_gate_requires_every_criterion`).
For context, profitable day-trading systems typically win 40–60% of trades and make money because their wins are larger than their losses.
The 95% target is configurable in `GateConfig.min_win_rate`.

## Security and safety

Keys come only from environment variables and are never logged or committed. Market data is validated and fingerprinted. Orders pass two independent layers of limits. A `KILL_SWITCH` file stops everything. Details and the leaked-key procedure are in [SECURITY.md](SECURITY.md).

In every new clone, enable the secret-blocking pre-commit hook: `git config core.hooksPath .githooks`

## Status and honest caveats

- The three analysts are simple starter strategies. On the bundled synthetic data they **lose money** after costs, and that is expected: random-walk data has no edge to find.
- Synthetic data only tests the plumbing. Real evaluation needs real intraday data (CSV replay now; a live paper feed next), tested out-of-sample.
- Nothing here is financial or tax advice. Day trading real money carries real risk of loss.
- The US $25k pattern-day-trader minimum was replaced by intraday margin rules (SEC approval April 2026, effective June 2026; brokers phase in until October 2027).

## Roadmap
1. ~~Historical data from Alpaca~~ (done: `tradingfirm.download`). Next: a broker paper-trading API feed (e.g. Alpaca or IBKR paper).
2. Walk-forward / out-of-sample evaluation, so the gate is judged on unseen data.
3. Per-analyst scorecards, with the PM re-weighting analysts by their realised track record.
4. A news/sentiment analyst desk (LLM-driven).
5. A live broker adapter behind the existing gate.

## Alpaca setup

1. Create a free account at alpaca.markets and generate API keys (a paper account is fine).
2. Provide the keys as environment variables `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY`.
   Never commit them.
3. `python3 -m tradingfirm.download --start 2025-01-01 --end 2025-12-31` writes `data/bars.csv`.
   The default `--feed sip` is the full US tape, which the free plan allows for history
   (everything except the last 15 minutes). `--feed iex` is a single exchange only.
