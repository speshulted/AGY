---
name: market-screener
description: >-
  Operational runbook and CLI schema for Equity Pulse Stage 1 quantitative screening,
  ledger grading, report repair and validation, self-check, and mobile digest notification via `src/cli.py`.
  Use when running daily scans, grading signals, or validating daily reports.
---

# Market Screener CLI Runbook

Run all commands from the `equity-pulse/` directory using the project virtual environment (`.venv`).
The normal path is `workflows/daily_scan.py` through `run_workflow`; it calls these commands in this order.

## Stage 1 commands

1. **Grade historical signals and build the scorecard**:
   ```bash
   python -m src.cli grade-ledger --date YYYY-MM-DD
   ```
   Grading fills at the next day's open, handles gaps through the stop or target (stop wins a same-day tie), uses
   total-return prices, adjusts levels for splits, charges a cost per side tiered by dollar volume, and judges every
   pick against holding `IWM` (shorts also on whether they fell more than `IWM`). Ungradable picks end as `VOID`.
2. **Ingest OHLCV, options chains/flow, SEC EDGAR, FINRA Reg SHO, VIX, earnings dates and estimate revisions**:
   ```bash
   python -m src.cli ingest --date YYYY-MM-DD [--smoke] [--tickers AAPL,NVDA] [--skip-options] [--pass2-budget-sec 900]
   ```
   Prints a stats JSON last (`universe_scanned`, `pass1_ohlcv_loaded`, `iwm_as_of`). The workflow treats a stale
   `IWM` bar (more than 4 days old) or fewer than 50% of stocks priced as a feed outage.
3. **Run the deterministic 3-bucket screen**:
   ```bash
   python -m src.cli screen --date YYYY-MM-DD
   ```
   Outputs `data/candidates_YYYY-MM-DD.json` containing:
   - `macro`: `vix` (Yahoo `^VIX`, FRED fallback), `iwm_below_sma50`, `choppy_regime`
   - `scorecard`: per-bucket `critic_line`, `current_setup_critic_line`, long/short detail, and `ted_30d`
     (Win %, Avg R, mean +5d return, +20d alpha vs `IWM`). This key was `scorecard_30d` before 2026-12-10.
   - `previous_day_accuracy`: last run's picks plus `closed_since_last_brief`
   - `buckets`: `bucket_1` (1–5d), `bucket_2` (2–8w), `bucket_3` (1–6m+); each candidate carries
     `sec.form4_transactions`, `sec.eight_k_events`, `forensic_flags` (with `applies`), `fundamentals.liquid_assets`,
     `earnings.*`, `float_estimated`, `data_gaps`, `options_flow` and `options_playbook`.
4. **Enrich candidates (industry fund, small-cap sector fund, peer valuation)**:
   ```bash
   python -m src.cli enrich --candidates data/candidates_YYYY-MM-DD.json --only-if-missing [--budget-sec 900]
   ```
5. **Record the screen-alone baseline**:
   ```bash
   python -m src.cli record-shadow --candidates data/candidates_YYYY-MM-DD.json --date YYYY-MM-DD
   ```
6. **List open picks for the daily news check** (JSON):
   ```bash
   python -m src.cli open-picks --date YYYY-MM-DD --limit 30
   python -m src.cli mark-picks-checked --ids 12,15 --date YYYY-MM-DD
   ```

## Stage 3 commands

1. **Repair the critic's report** (always before validation):
   ```bash
   python -m src.cli repair-report --report reports/YYYY-MM-DD.md --candidates data/candidates_YYYY-MM-DD.json \
     [--rejected "TICKER (Bucket N): reason"] [--open-picks-file data/work/YYYY-MM-DD/open_picks_check.md]
   ```
   Rewrites every card's `Ref Price` and `Entry Zone / Stop / Target` lines from the JSON, adds a `Number Check`
   bullet for figures that match nothing in the JSON, and cuts only a failing card (listed under Rejected).
2. **Validate the final report**:
   ```bash
   python -m src.cli validate-report --report reports/YYYY-MM-DD.md --candidates data/candidates_YYYY-MM-DD.json
   ```
   Must exit `0`. Fails if any ticker is blocklisted, not an exact (ticker, side, bucket) screen candidate, lacks a
   counter-thesis, or violates `R:R >= 2.0`.
3. **Record verified survivors into the SQLite Signal Ledger**:
   ```bash
   python -m src.cli record-ledger --report reports/YYYY-MM-DD.md --candidates data/candidates_YYYY-MM-DD.json --date YYYY-MM-DD --model-id antigravity-workflow
   ```
   Stores conviction, catalyst summary, critic-reviewed flag, trigger, regime and the setup hash with each pick.
4. **Render the HTML dashboard** (`reports/YYYY-MM-DD.html`, `reports/index.html`, shared `reports/dates.html`):
   ```bash
   python -m src.cli render-html --report reports/YYYY-MM-DD.md --candidates data/candidates_YYYY-MM-DD.json [--banner "text"]
   ```
5. **Mark the closes this brief reported, and log the run**:
   ```bash
   python -m src.cli mark-closes-reported --candidates data/candidates_YYYY-MM-DD.json --date YYYY-MM-DD
   python -m src.cli log-run --date YYYY-MM-DD --outcome brief --cards N --candidates-count M
   ```
6. **Dispatch the mobile digest** (includes ready covered-call alerts when `--portfolio` is passed):
   ```bash
   python -m src.cli notify --report reports/YYYY-MM-DD.md [--portfolio data/portfolio_YYYY-MM-DD.json] [--dry-run]
   ```
7. **Check live covered-call timing during regular market hours** (deduplicated per day):
   ```bash
   python -m src.cli check-covered-calls [--positions data/positions.csv] [--require-pre-earnings] [--require-above-cost] [--save-portfolio] [--dry-run]
   ```
   Refreshes live stock prices and 20–55 DTE call chains for every uncovered 100+ share holding and dispatches alerts only when timing is `ADVANTAGEOUS_NOW` (liquid, non-crossed quotes, upper 20-day range, adequate yield, and clear of year-end tax-harvest hold-offs).
8. **Self-check (read-only)**:
   ```bash
   python -m src.cli selfcheck
   ```
   Exits `1` and prints `FAIL ...` lines when the newest run is stale, a weekday has no run line, the price funnel
   collapsed, the last runs were all empty, or grading is overdue.
