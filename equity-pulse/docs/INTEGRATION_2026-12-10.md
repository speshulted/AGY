# Colleague fork integration — 2026-12-10

Source: https://github.com/dtiger1889-ops/equity_pulse (commit `c0f0da9`). The fork started from this repo at commit
`29a30392` and rebuilt the code under `pipeline/` with its own Claude Code runner (`run_daily.py`). Its own notes for
us are `specs/for-ted-our-changes.md` and `specs/for-ted-fixes-part-2.md` in that repo.

Branch: `integrate-colleague-improvements`. Ledger backup before migration:
`data/backup/signal_ledger_pre_integration_2026-12-10.db`.

## What was taken (all of `pipeline/src`, `pipeline/config`, and the non-runner tests)

| Area | Change |
| --- | --- |
| Analyst inputs | Each candidate carries its Form 4 rows, 8-K events, fundamentals, dilution, short interest, red flags with `applies`, and `data_gaps` (`src/screener/context.py`). |
| Free data | VIX from Yahoo `^VIX` (FRED fallback), Finnhub earnings calendar, Yahoo estimate revisions; `is_pead` and `failed_earnings_reaction` are now set. |
| Enrichment | Industry fund, small-cap sector fund and peer valuation per candidate (`src/enrich.py`, CLI `enrich`). |
| Wider screen | 200 enriched stocks (was 120), 40 slots for fast revenue growers with no price trigger, 15-minute enrichment budget. |
| Data fixes | Real trailing-12-month revenue from 4 quarters; `float_estimated` flag; 20 Form 4s per stock (was 6); in-progress intraday bar dropped. |
| Bug fixes | FINRA decimal volumes (97% of rows were dropped); alphabetical tie-break in pass-2 slots; `trust` regex removing real companies; 8-K items 1.03 / 2.04 / 3.02 / 4.01 now negative; prior-day review now lists `closed_since_last_brief`; page date bar (`dates.html`), phone-width cards, no silent cut-offs or made-up scores. |
| Fewer false flags | Industry-aware red flags (no Altman Z / accruals / runway on banks and insurers, no Altman Z on REITs, no Altman Z / accruals on small-revenue biotechs); runway cash counts short-term investments. |
| Honest grading | Next-open fills, gap-aware stops and targets, stop wins ties, tiered costs by dollar volume, total-return prices, split-adjusted levels, 40 / 120-day horizons for buckets 2 / 3 (existing picks keep 20 / 60), in-zone fill tracking, `VOID` picks, IWM benchmark (shorts also vs market), richer ledger columns, setup hash. |
| Card checks | Code writes the level lines (`repair-report`), exact (ticker, side, bucket) match, unit-aware figure check flags (not cuts), per-card cut instead of failing the day. |
| Run design | One analyst pass per candidate in screen-score order with evidence first and one retry; critic reads the evidence; critic failure publishes analysts' cards marked not reviewed; daily open-picks news check; feed-outage page; self-check. |
| Prompts | Fork prompts became our role specs in `.agents/agents/` (conviction 1-5, Sources line, untrusted-text guard, plain-English rules), plus a new `open-picks-checker.md`. |

## What was kept from this repo (deliberately not taken)

- The `do_not_trade` blocklist (`GOOG`, `GOOGL`) — the fork removed it. Restored in `config/universe.yaml`, the role specs, and `tests/test_blocklist.py`.
- The Antigravity workflow (`workflows/daily_scan.py`) instead of the fork's `run_daily.py`, Claude CLI calls, cost caps, lock and Life OS copy. The runner-only features are exposed as new CLI commands: `enrich`, `record-shadow`, `repair-report`, `open-picks`, `mark-picks-checked`, `mark-closes-reported`, `log-run`, `selfcheck`, and `render-html --banner`.
- `scripts/ted_update.py` and its tests (fork-side merge tool).

## Local adaptations

- `src/setup_stamp.py` hashes `.agents/agents/*.md` role specs and `workflows/daily_scan.py` instead of `prompts/`.
- `config/universe.yaml` `llm.model` is `antigravity-workflow` (the label stamped on ledger rows).
- `src/validate.py`: a unitless decimal quoted verbatim from a fraction field (for example `gap_pct: 0.143`) now matches, so this repo's exact-value Deterministic Drivers style is not flagged as noise.
- Tests: 36 tests that drive `run_daily.py` are skipped by `tests/conftest.py`; 8 pure-runner test files were removed. Result: 218 passed, 36 skipped.
- Candidates JSON key `scorecard_30d` is now `scorecard` (the 30-day figures are under `scorecard.ted_30d`).

## Fork Part B bugs — fixed 2026-12-10 (`tests/test_part_b_fixes.py`)

1. **Constant reward-to-risk.** New `src/screener/levels.py`: risk capped at 15% of price; target anchored to the nearest structural level (20-day high/low, 55-day high, 50-day low, 52-week extremes, 20-day measured move) that clears 2.0; the minimum target only when no level does; setups rejected when the target needs more than 20% / 35% / 60% (buckets 1 / 2 / 3) or a short target sits at or below 10% of price. Levels are measured from the entry-zone midpoint, as the validator does. Each candidate carries `target_basis` and `risk_capped`.
2. **Fails-to-deliver never downloaded.** `fetch_recent_sec_ftd` downloads the newest SEC half-month files and `ingest` passes them to `summarize_short_trends`, so `ftd_spike` and the bucket 2 squeeze long can fire.
3. **8-K 2.02 always good news.** 2.02 is now `EARNINGS`, signed by the price gap: a gap up of more than 4% is a long catalyst ("Gap N% on earnings 8-K"), a gap down of more than 4% is a short catalyst ("Earnings 8-K with gap down").
4. **SEC client.** One retry after a pause on 429 / 503 (honours `Retry-After`, max 30 s); SEC calls stop for the run after 3 refusals (403) in a row; a ticker-map failure no longer ends the ingest; a missing `SEC_USER_AGENT` prints a warning.
5. **FINRA failures swallowed.** Failed, missing and loaded days are counted, warned on, and reported in the ingest stats under `feeds`.
6. **Cache never shrinks.** `MarketCacheStore.prune` deletes run dates older than `full_scan.cache_keep_days` (45) at the start of each ingest.
7. **Off the daily path.** A Stooq browser-check page now switches the Stooq fallback off for the run (the check is never worked around). Telegram tokens and webhook URLs are removed from notification error text.


## Follow-ups after Part B — 2026-12-10 (`tests/test_integration_followups.py`)

Items from the colleague's own spec (`specs/open-pipeline-fixes.md`) that our Part B fixes did not cover yet.

1. **SMTP secrets.** SMTP error text is now redacted. The secret list also reads `SMTP_PASS` (the name the login uses), not only `SMTP_PASSWORD`.
2. **SEC contact address.** `cmd_ingest` stops with exit code 1 when `SEC_USER_AGENT` is empty or contains `example.com` (`config.require_sec_user_agent`). Self-check 11 reports it. Tests get a test contact from `tests/conftest.py`.
3. **SEC outage.** Ingest stats `feeds` carry `sec_profiles_ok`, `sec_profiles_failed`, `sec_blocked` and `sec_ticker_list`. `workflows/daily_scan.py` writes the outage page when 20 or more SEC reads were tried and fewer than half worked. Tickers with no SEC filer do not count.
4. **Saved SEC ticker list.** Each good download is saved to `data/sec_ticker_map.json`. A failed download uses that copy when it is 14 days old or less. With no list, profiles read `SEC ticker list not loaded` (unknown), not "no SEC filings".
5. **8-K sign by reaction.** 2.02 (earnings) and 8.01 (other events) have no sign of their own. 8.01 is no longer POSITIVE. Ingest signs both by the move from the close before the filing to the second session after it (±3%) (`sec_edgar.sign_events_by_reaction`). Bucket 1 uses that sign, not the same-day gap, so a bad results release followed days later by a gap up is not a long catalyst.
6. **Fails-to-deliver.** Half-month zips are saved under `data/sec_ftd/` and read from disk on later runs. A symbol's newest fail counts only when it is on one of the 5 newest settlement dates. Data that ends more than 60 days before the run date never sets `ftd_spike`. A row with a bad price keeps its quantity. A spike adds 8 points to the pass-1 squeeze score.
7. **Level distances on the card.** Each candidate carries `levels_basis`: stop and target distance (percent and ATR multiples), the target anchor, a note when the stop was capped at 15%, and the chart levels between the price and the target. The page prints it under the price ladder. The analyst and critic role specs say to name a level in the way.

Not taken from the colleague's spec: the 63-day ATR (`atr63`) bucket 3 stop, the `levels:` config block with a wide-stop policy, `scripts/levels_report.py`, and the Stooq API key (we switch Stooq off for the run instead).

Result: 253 passed, 36 skipped.
