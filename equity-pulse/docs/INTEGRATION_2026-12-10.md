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

## Not yet fixed (fork's Part B, suggested fixes only)

1. Reward-to-risk is always about 2.2 / 2.5 because targets are a fixed multiple of an uncapped ATR risk. Suggested: cap risk near 15% of price, reject floored short targets, anchor targets to structure.
2. SEC fails-to-deliver files are never downloaded, so `ftd_spike` is always false and the bucket 2 squeeze long never fires.
3. 8-K item 2.02 counts as positive regardless of the result; the sign should come from the price gap.
4. SEC client: no retry or back-off on 429/503/403; a missing `.env` falls back silently to a placeholder user agent.
5. FINRA download failures are swallowed.
6. The market cache never shrinks (about 0.5 GB a year).
7. The Stooq fallback now returns a browser-check page; the Telegram token can appear in printed error text.
