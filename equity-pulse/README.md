# Equity Pulse — Daily Long/Short Equity Research Agent

Strictly **research-only** daily US equity screening, multi-agent filing synthesis, adversarial risk verification, and closed-loop SQLite signal ledger tracking.

> **Safety Boundary**: Never connect brokerage order-execution APIs. Blocked tickers (`GOOG`, `GOOGL`) are hard-enforced in `config/universe.yaml`, Stage 1 filters, and Stage 3 report validation.

## Quick Setup (Windows / PowerShell)

1. Ensure **Python 3.10+** (or `uv`) is installed:
   ```powershell
   winget install --id Python.Python.3.12 -e --source winget
   ```
2. Create a virtual environment and install dependencies:
   ```powershell
   cd equity-pulse
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
3. Copy `.env.example` to `.env` and set your `SEC_USER_AGENT` (optional: `FINNHUB_API_KEY`, `FRED_API_KEY`, webhook/SMTP keys):
   ```powershell
   Copy-Item .env.example .env
   ```

## Verification & CLI Usage

- **Run hermetic unit tests**:
  ```powershell
  pytest
  ```
- **Run live end-to-end smoke test**:
  ```powershell
  python -m src.cli grade-ledger
  python -m src.cli ingest --smoke
  python -m src.cli screen --write-sample-report
  python -m src.cli validate-report --report reports/<YYYY-MM-DD>.md --candidates data/candidates_<YYYY-MM-DD>.json
  python -m src.cli notify --report reports/<YYYY-MM-DD>.md --dry-run
  ```

## Multi-Agent Workflow & Scheduling

- **Portfolio Action Plan (Optional)**: Save a brokerage positions CSV to `data/positions.csv`. Run `python -m src.cli analyze-portfolio` to refresh core holdings (`$1,000+`), chart levels, options flow, conflicting-hedge checks, volatility-decay alerts, and taxable-account wash-sale windows. When `data/positions.csv` exists, `workflows/daily_scan.py` automatically runs `portfolio-analyst` and embeds `## Portfolio Action Plan` in the daily brief and HTML dashboard (`GOOG` stays blocked from the new-idea screen while reviewed in the portfolio section).
- **thinkorswim (ToS) Exports**: Run `python -m src.cli export-tos --report reports/<YYYY-MM-DD>.md --candidates data/candidates_<YYYY-MM-DD>.json [--portfolio data/portfolio_<YYYY-MM-DD>.json]` (also run automatically by `workflows/daily_scan.py`) to write `reports/tos_watchlist_latest.csv` (import via `Watchlist -> Gear -> Import...`) and `reports/tos_levels_latest.ts` (paste into `Charts -> Studies -> Edit Studies -> Create... -> EquityPulse_Levels`). Strictly read-only; no order routing.
- **Charles Schwab Read-Only API (Optional)**: Add `SCHWAB_APP_KEY`, `SCHWAB_APP_SECRET`, and `SCHWAB_CALLBACK_URL` to `.env`, then run `python -m src.cli schwab-auth` once every 7 days. Once connected, Equity Pulse automatically upgrades `options_flow.py` with live Schwab chains, real Greeks, and Dealer GEX Call/Put Walls (also plotted in `tos_levels_latest.ts`), syncs live positions/orders via `python -m src.cli schwab-sync`, and checks intraday Entry Zones/Stops/Targets via `python -m src.cli check-intraday`. Strictly `GET`-only (hard runtime guardrail blocks all order-routing endpoints).
- **Tier 1 Signal & Risk Upgrades**: Form 4 XML parsing separates discretionary trades from Rule `10b5-1` and tax-withholding/sell-to-cover sales; `enrich` scores year-over-year 10-Q/10-K wording shifts (*Lazy Prices*); `ingest` tracks FINRA weekly ATS dark-pool spikes; `portfolio-guard` flags direct ticker/sector concentration and illustrative 1%-risk size caps; and `daily_scan.py` runs a Stage 2.5 Bull/Bear adversarial debate (`devil-advocate-debater.md`) before the Risk Critic.
- **Antigravity Workflow**: Run `workflows/daily_scan.py` via `run_workflow` to execute Stage 1 (grade, ingest with feed-outage check, screen, enrich, shadow baseline), Stage 2 (one `catalyst-swing-analyst` / `forensic-fundamental-analyst` pass per candidate in screen-score order, plus the `open-picks-checker` news check), and Stage 3 (`risk-critic` + `repair-report` + `validate-report` + ledger recording + HTML + run log + mobile push). See [docs/INTEGRATION_2026-12-10.md](docs/INTEGRATION_2026-12-10.md) for the improvements ported from the colleague fork.
- **Schedule (08:00 ET Weekdays + Covered Call Alerts at 10:15 AM & 2:15 PM ET)**:
  - Cloud (PC powered off): GitHub Actions workflows `.github/workflows/equity-pulse-daily.yml` (`python -m src.cli cloud-daily`, supports `GEMINI_API_KEY` or `ANTHROPIC_API_KEY`) and `.github/workflows/equity-pulse-intraday.yml` deliver mobile digests and attached `.md`/`.html` reports directly to Discord via `DISCORD_WEBHOOK_URL`. On Day 6 of a Schwab 7-day token, cloud runs automatically open a private `[schwab-reauth]` GitHub Issue and ping Discord; replying with the `https://127.0.0.1/?code=...` URL triggers `.github/workflows/schwab-remote-reauth.yml` automatically (requires private repo + `EP_SECRETS_ADMIN_TOKEN` fine-grained PAT with `Secrets: Read and write`).
  - Windows Task Scheduler: `.\scripts\install_schedule.ps1` (pass `-DryRun` to preview; `-IncludeSchwabReauth` adds 6-day Schwab re-auth prompt)
  - Unix / WSL cron: `./scripts/install_schedule.sh`
  - Antigravity Automations: Use `/automation` with cron `0 8 * * 1-5` (`America/New_York`) for `workflows/daily_scan.py`, and `15 10,14 * * 1-5` (`America/New_York`) for `python -m src.cli check-covered-calls --save-portfolio`.
