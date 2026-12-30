# Security and safety guardrails

What protects your keys, your data and your money, and what to do when something goes wrong.
Each guardrail listed here has an automated test in `tests/test_guardrails.py`, unless noted.

## 1. API keys

| Guardrail | Where |
|---|---|
| Keys come **only** from environment variables (`APCA_API_KEY_ID`, `APCA_API_SECRET_KEY`), never from config files or code | `data/alpaca.py` |
| Keys are never printed: error messages are redacted, and the client hides keys in logs and tracebacks | `security.redact`, `AlpacaClient.__repr__` |
| A pre-commit hook blocks any commit that looks like it contains a key | `.githooks/pre-commit` |
| The test suite fails if a key is ever committed | `test_repository_contains_no_secrets` |
| `.env` files, `*.key`, `*.pem` and `*secret*` files are git-ignored; `.env.example` holds names only | `.gitignore` |

**Turn on the pre-commit hook in every new clone:**

```bash
git config core.hooksPath .githooks
```

**Use paper-trading keys** until the live-trading gate has passed and you have signed off.
When live trading is added, use a separate key with the smallest permissions your broker offers.
Never give the bot a key that can withdraw or transfer money.

## 2. Network

- Keys are sent **only** to `https://data.alpaca.markets`. Any other address, or plain `http://`, is refused before a request is made.
- **Redirects are refused.** Python would otherwise forward the key headers to wherever a redirect points.
- Responses are size-capped (50 MB), must be valid JSON of the expected shape, and may only contain symbols that were requested.
- The stocks-in-play team, the bargain desk and the day model also read public files from Cboe, FINRA, the SEC and Nasdaq (`inplay/outside_data.py`). These requests carry **no keys and nothing about you**, use `https` only, refuse redirects, and are size-capped. A file that does not look right is rejected. Tests: `tests/test_inplay.py`.
- Every request has a 60-second timeout. Rate limits (HTTP 429) back off and retry; other errors stop.
- **No third-party runtime dependencies.** The bot uses only Python's standard library, so there is no supply chain of packages to compromise. `pytest` is only used for testing.

## 3. Data integrity

- **Every price bar is validated:**
  - Prices must be positive, finite and below the sanity cap.
  - The high must not be below the low, and the open and close must fall between them.
  - Volume must not be negative, and symbols must be well-formed (which also blocks spreadsheet-formula injection).
- **Bad or duplicate rows are skipped and counted.** If more than 1% of a file is bad, the bot refuses to trade on it.
- **Downloads are fingerprinted.** Each download writes `<file>.manifest.json` with a SHA-256 hash. A replay refuses a file that no longer matches its manifest (edited, corrupted or swapped).
- **Every run records the hash of the data it used** in `summary.json`, so any result can be traced to the exact data behind it.
- **The trained day model is plain numbers, not code** (`daymodel_2016_2026.json.gz`): loading it can't run anything. It must repeat known answers before it is used, and a paper record refuses to continue with a different model file. Tests: `tests/test_daymodel.py`.
- **An auction price far from the trades around it stops the paper run** instead of entering the record. So do a missing index level, a half-delivered day, or too few prices.
- **The stocks-in-play team trades only on complete information.** If a required fact is missing, that stock is skipped. If a whole trading day is missing from a test, the run is refused.

## 4. Trading safety

The checks are layered, so a bug in one desk can't bypass all of them:

| Layer | Guardrail |
|---|---|
| Risk manager | Sizes each trade at 0.5% of equity at risk. Exposure, position count and price limits. No entries near the close. Daily-loss kill switch at −2%. Long-only and settled-cash rules in the `india_lrs` profile. |
| Execution desk (independent of risk) | Rejects any new order over 10,000 shares or over 25% of equity, and more than 20 orders a minute. Orders that **reduce** a position are never blocked. |
| Manual kill switch | Create a file named `KILL_SWITCH` in the folder the bot runs from. The bot halts new trades and closes every position in the next minute, and stays halted while the file exists. |
| End of day | The intraday strategies close everything at the end of the session. The `swing` strategy holds overnight under its own limits: position cap, disaster stop, drawdown brake, no borrowing or shorting. |
| Live-trading lock | Live trading needs a passed paper record, an acknowledgement environment variable and a human `--live` flag. No live broker is connected yet. |

```bash
touch KILL_SWITCH    # stop trading now
rm KILL_SWITCH       # allow trading again
```

## 5. Your files

- Reports, journals and downloaded data are created readable only by you: files `0600`, folders `0700`.
- They are git-ignored, so trade history and account details never reach GitHub.
- In `trades.csv`, text that could run as a spreadsheet formula is neutralised.

## If a key leaks

1. **Revoke it immediately** in the Alpaca dashboard: regenerate the keys, which cancels the old pair.
2. Put the new keys in your environment settings, never in the repo.
3. If the key was committed, deleting the file is not enough, because it stays in git history. Treat it as compromised, even after you rewrite history.
4. Check the account's orders and activity for anything you didn't do.

## Not covered yet (to add before live trading)

- **Static IP and broker-side order limits** for the Indian market: required by SEBI for API orders.
- **Alerts:** notifying you by message when the kill switch or daily-loss limit fires.
- **Running live on a hardened server:** firewall, automatic security updates, keys in a secrets manager.
- **GitHub settings** (your side): enable **secret scanning** and **push protection** in the repository settings, and two-factor authentication on your GitHub and Alpaca accounts.
