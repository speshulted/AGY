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