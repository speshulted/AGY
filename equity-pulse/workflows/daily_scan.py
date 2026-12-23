"""Antigravity run_workflow orchestrator for Equity Pulse (Stage 1 -> Stage 2 -> Stage 3).

Integrates the colleague fork's runner design (dtiger1889-ops/equity_pulse, run_daily.py) into the Antigravity flow:
- Stage 1: grade-ledger, ingest (with a feed-outage check), screen, enrich (industry funds and peers), shadow rows.
- Stage 2: one analyst pass per candidate, strongest screen score first, each writing evidence then a card (one retry),
  plus a daily news check over the open picks.
- Stage 3: the risk critic reads every analyst's evidence and writes the brief; `repair-report` rewrites the level
  lines from data, flags unmatched figures and cuts only a failing card; the critic gets one fix pass on validator
  errors; if the critic fails, the analysts' cards are published marked "Not reviewed by the critic today".
- Then validate-report, record-ledger, render-html, mark-closes-reported, log-run and notify.

Strictly research-only: nothing here places or routes an order.
"""

import asyncio
import copy
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

repo_root = Path(args.get("repo_root") or Path.cwd())
if not (repo_root / "src" / "cli.py").exists() and (repo_root / "equity-pulse" / "src" / "cli.py").exists():
    repo_root = repo_root / "equity-pulse"

win_py = repo_root / ".venv" / "Scripts" / "python.exe"
unix_py = repo_root / ".venv" / "bin" / "python"
python_exe = str(win_py if win_py.exists() else (unix_py if unix_py.exists() else sys.executable))

run_date = args.get("date") or dt.date.today().isoformat()
smoke = bool(args.get("smoke", False))
smoke_args = ["--smoke"] if smoke else []
tickers_args = ["--tickers", str(args["tickers"])] if args.get("tickers") else []
dry_run_args = ["--dry-run"] if args.get("dry_run_notify", False) else []
max_writeups = int(args.get("max_writeups") or 24)
analyst_concurrency = int(args.get("analyst_concurrency") or 6)
MODEL_LABEL = "antigravity-workflow"

# Optional sandbox folders (smoke tests): every CLI call inherits EP_DATA_DIR / EP_REPORTS_DIR, so the real ledger,
# candidates and reports are never touched.
if args.get("data_dir"):
    os.environ["EP_DATA_DIR"] = str(args["data_dir"])
if args.get("reports_dir"):
    os.environ["EP_REPORTS_DIR"] = str(args["reports_dir"])
data_dir = Path(os.environ.get("EP_DATA_DIR") or repo_root / "data")
reports_dir = Path(os.environ.get("EP_REPORTS_DIR") or repo_root / "reports")
candidates_path = data_dir / f"candidates_{run_date}.json"
portfolio_csv = Path(args["positions_csv"]) if args.get("positions_csv") else (data_dir / "positions.csv")
orders_csv = Path(args["orders_csv"]) if args.get("orders_csv") else (data_dir / "orders.csv")
portfolio_json = data_dir / f"portfolio_{run_date}.json"
report_path = reports_dir / f"{run_date}.md"
work_dir = data_dir / "work" / run_date
work_dir.mkdir(parents=True, exist_ok=True)
specs = repo_root / ".agents" / "agents"
rules = repo_root / ".agents" / "AGENTS.md"
forensics_skill = repo_root / ".agents" / "skills" / "sec-forensics" / "SKILL.md"
HORIZON = {1: "1-5d", 2: "2-8w", 3: "1-6m+", 4: "2-8w"}


async def run_cli(cli_args: list, label: str, check: bool = True) -> tuple:
    """Run `python -m src.cli <cli_args>` inside repo_root. Returns (exit code, stdout, stderr)."""
    log(f"Starting: {label}")
    proc = await asyncio.create_subprocess_exec(
        python_exe, "-m", "src.cli", *[str(a) for a in cli_args],
        cwd=str(repo_root), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out_b, err_b = await proc.communicate()
    out = out_b.decode("utf-8", errors="replace").strip()
    err = err_b.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0 and check:
        raise RuntimeError(f"{label} failed (exit {proc.returncode}):\n" + "\n".join(p for p in (err, out) if p))
    log(f"{'Completed' if proc.returncode == 0 else 'Finished with exit ' + str(proc.returncode)}: {label}")
    return proc.returncode, out, err


def json_tail(text: str):
    """The last JSON object printed on stdout (ingest prints its stats last)."""
    for start in [m.start() for m in re.finditer(r"^\{", text, re.MULTILINE)][::-1]:
        try:
            return json.loads(text[start:])
        except json.JSONDecodeError:
            continue
    return None


async def log_run(outcome: str, **kw) -> None:
    extra = []
    for key, flag in (("universe", "--universe"), ("with_bars", "--with-bars"), ("candidates", "--candidates-count"),
                      ("cards", "--cards"), ("calls", "--calls"), ("failed_step", "--failed-step"), ("note", "--note")):
        if kw.get(key) is not None:
            extra += [flag, kw[key]]
    if kw.get("critic_skipped"):
        extra.append("--critic-skipped")
    if kw.get("grade_failed"):
        extra.append("--grade-failed")
    await run_cli(["log-run", "--date", run_date, "--outcome", outcome, "--model-id", MODEL_LABEL, *extra],
                  f"Log run line ({outcome})", check=False)


def plain_page(summary: str, payload=None, open_check: str | None = None, portfolio_md: str | None = None,
               assessment_md: str | None = None, reminders_md: str | None = None) -> str:
    """A brief with no cards (feed outage or empty screen) that still carries every mandatory section."""
    acc = (payload or {}).get("previous_day_accuracy") or {}
    prior = acc.get("plain_english_summary") or "No prior-day recommendations were recorded."
    closed = "".join(f"- {c.get('ticker')} ({str(c.get('direction', '')).lower()}, picked {c.get('run_date')}): "
                     f"{c.get('how_closed') or 'closed'} (closed {c.get('closed_on')})\n"
                     for c in acc.get("closed_since_last_brief", []) or [])
    parts = [f"# Equity Pulse Daily Research Brief — {run_date}\n", "## Plain-English Summary\n" + summary + "\n",
             "## Prior-Day Recommendation Accuracy Review\n" + prior + "\n" + (closed and "\n" + closed)]
    if open_check:
        parts.append("## Open Picks Check\n" + open_check.strip() + "\n")
    if portfolio_md:
        parts.append("## Portfolio Action Plan\n" + portfolio_md.strip() + "\n")
    if assessment_md:
        parts.append("## Performance Assessment\n" + assessment_md.strip() + "\n")
    if reminders_md:
        parts.append("## Scheduled Reminders\n" + reminders_md.strip() + "\n")
    parts += ["## Investing Recommendations (Long)\nNo Investing (Long) setups today.\n",
              "## Short Recommendations\nNo Short setups today.\n"]
    return "\n".join(parts)


# ---------------------------------------------------------------------------------------------------------------
phase("Stage 1: Quantitative Grade, Ingest & Screen")
log(f"Running Stage 1 deterministic pipeline for {run_date} in {repo_root}")
rc, _, _ = await run_cli(["grade-ledger", "--date", run_date], "Grade historical signal ledger", check=False)
grade_failed = rc != 0

assessment_file = work_dir / "performance_assessment.md"
assessment_text = None
rc_a, a_out, _ = await run_cli(
    ["assess-performance", "--date", run_date, "--if-due", "--out-md", assessment_file],
    "Check scheduled performance assessment milestones", check=False)
a_res = json_tail(a_out) if rc_a == 0 else None
if a_res and a_res.get("ran") and assessment_file.exists():
    assessment_text = assessment_file.read_text(encoding="utf-8").strip()
    log("Milestone performance assessment triggered:", [t.get("id") for t in (a_res.get("triggers") or [])])

rc, ingest_out, ingest_err = await run_cli(["ingest", "--date", run_date, *smoke_args, *tickers_args],
                                           "Ingest market, SEC EDGAR, FINRA and macro data", check=False)
stats = json_tail(ingest_out) if rc == 0 else None
outage = None
if rc != 0:
    outage = f"the data download step stopped with an error ({(ingest_err or ingest_out)[-200:]})"
elif not stats:
    outage = "the data download step printed no summary"
else:
    iwm = stats.get("iwm_as_of")
    try:
        if iwm is None or (dt.date.fromisoformat(run_date) - dt.date.fromisoformat(str(iwm)[:10])).days > 4:
            outage = f"the newest small-cap index price is from {iwm}"
    except ValueError:
        outage = f"the small-cap index date could not be read ({iwm})"
    uni, wb = stats.get("universe_scanned"), stats.get("pass1_ohlcv_loaded")
    if not outage and (not uni or wb is None or float(wb) / float(uni) < 0.5):
        outage = f"only {wb} of {uni} stocks got prices"
    # SEC outage: the analysts and the critic lean on filings, so a run where most SEC reads failed is not a brief.
    # Tickers with no SEC filer are not counted; a small run (under 20 tickers) is never called an outage on this.
    feeds = stats.get("feeds") or {}
    sec_ok, sec_bad = feeds.get("sec_profiles_ok"), feeds.get("sec_profiles_failed")
    if not outage and isinstance(sec_ok, int) and isinstance(sec_bad, int) and sec_ok + sec_bad >= 20 \
            and sec_ok < (sec_ok + sec_bad) / 2:
        outage = f"SEC filings loaded for only {sec_ok} of {sec_ok + sec_bad} stocks"

if outage:
    log(f"FEED OUTAGE: {outage}")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(plain_page(f"Today's market data could not be loaded ({outage}), so there is no research "
                                      "brief today. Open picks keep their grades; nothing was added."), encoding="utf-8")
    await run_cli(["render-html", "--report", report_path, "--banner",
                   f"Data feed outage on {run_date}: {outage}."], "Render outage page", check=False)
    await log_run("outage", note=outage, grade_failed=grade_failed,
                  universe=(stats or {}).get("universe_scanned"), with_bars=(stats or {}).get("pass1_ohlcv_loaded"))
    await run_cli(["notify", "--report", report_path, *dry_run_args], "Dispatch outage notice", check=False)
    raise RuntimeError(f"Feed outage on {run_date}: {outage}. Outage page written to {report_path}.")

universe_n, with_bars_n = stats.get("universe_scanned"), stats.get("pass1_ohlcv_loaded")
await run_cli(["screen", "--date", run_date], "Run deterministic 3-bucket screener")
rc, _, err = await run_cli(["enrich", "--candidates", candidates_path, "--only-if-missing", "--budget-sec", 900],
                           "Enrich candidates (industry funds, small-cap fund, peers)", check=False)
if rc != 0:
    log(f"warning: enrichment failed; analysts will see 'not available' industry figures: {err[-300:]}")
await run_cli(["record-shadow", "--candidates", candidates_path, "--date", run_date],
              "Record screen-alone baseline rows", check=False)

portfolio_fallback_md = work_dir / "portfolio_fallback.md"
has_portfolio = False
if (data_dir / "schwab_tokens.json").exists() and not args.get("positions_csv"):
    rc_sy, _, err_sy = await run_cli(
        ["schwab-sync", "--positions", portfolio_csv, "--orders", orders_csv],
        "Sync live read-only Schwab positions and open orders", check=False)
    if rc_sy != 0:
        log(f"warning: Schwab read-only sync skipped/failed (falling back to existing CSV): {err_sy[-250:]}")
if portfolio_csv.exists():
    port_cmd = [
        "analyze-portfolio", "--date", run_date, "--positions", portfolio_csv, "--candidates", candidates_path,
        "--output", portfolio_json, "--write-markdown", portfolio_fallback_md,
    ]
    if orders_csv.exists():
        port_cmd += ["--orders", orders_csv]
    rc_p, _, err_p = await run_cli(
        port_cmd,
        "Analyze current portfolio holdings (live prices, open orders, options, tax & risk diagnostics)", check=False)
    has_portfolio = rc_p == 0 and portfolio_json.exists()
    if not has_portfolio:
        log(f"warning: portfolio analysis failed: {err_p[-300:]}")
else:
    log(f"No portfolio file at {portfolio_csv}; skipping Portfolio Action Plan")

guard_cmd = ["portfolio-guard", "--candidates", candidates_path]
if has_portfolio:
    guard_cmd += ["--portfolio", portfolio_json]
await run_cli(guard_cmd, "Apply portfolio correlation and 1%-risk sizing guard", check=False)

reminders_file = work_dir / "scheduled_reminders.md"
reminders_text = None
rem_cmd = ["reminders", "check-due", "--date", run_date, "--out-md", reminders_file, "--mark-triggered"]
if has_portfolio:
    rem_cmd += ["--portfolio", portfolio_json]
rc_rem, rem_out, _ = await run_cli(rem_cmd, "Check due scheduled reminders", check=False)
rem_res = json_tail(rem_out) if rc_rem == 0 else None
if rem_res and rem_res.get("due_count") and reminders_file.exists():
    reminders_text = reminders_file.read_text(encoding="utf-8").strip()
    log("Scheduled reminders triggered:", [r.get("id") for r in (rem_res.get("due") or [])])

schwab_reauth_file = work_dir / "schwab_reauth.md"
rc_sr, sr_out, _ = await run_cli(
    ["schwab-reauth-check", "--notify", "--out-md", schwab_reauth_file, *dry_run_args],
    "Check 7-day Schwab OAuth token freshness", check=False)
sr_res = json_tail(sr_out) if rc_sr == 0 else None
if sr_res and sr_res.get("reauth_needed") and schwab_reauth_file.exists():
    sr_md = schwab_reauth_file.read_text(encoding="utf-8").strip()
    if sr_md:
        reminders_text = (reminders_text + "\n" + sr_md) if reminders_text else sr_md
        reminders_file.write_text(reminders_text + "\n", encoding="utf-8")
        log(f"Schwab 7-day re-auth alert queued: {sr_res.get('status_code')}")

payload = json.loads(candidates_path.read_text(encoding="utf-8"))
cands = [c for k in ("bucket_1", "bucket_2", "bucket_3", "bucket_4") for c in (payload.get("buckets", {}).get(k) or [])]
log("Stage 1 candidate counts:", {k: len(v or []) for k, v in payload.get("buckets", {}).items()})
order = sorted(cands, key=lambda c: -float(c.get("score") or 0.0))  # strongest first, across buckets
written, over = order[:max_writeups], order[max_writeups:]

_, picks_out, _ = await run_cli(["open-picks", "--date", run_date, "--limit", 30], "List open picks", check=False)
open_picks = (json_tail(picks_out) or {}).get("open_picks") or []
log(f"{len(written)} candidates to write up ({len(over)} over the cap), {len(open_picks)} open picks to news-check")

# ---------------------------------------------------------------------------------------------------------------
phase("Stage 2: Per-Candidate Analyst Passes & Open-Picks Check")
sem = asyncio.Semaphore(analyst_concurrency)


def _prune_empty(obj):
    if isinstance(obj, dict):
        return {k: _prune_empty(v) for k, v in obj.items() if v is not None and v != "" and v != [] and v != {}}
    if isinstance(obj, list):
        return [_prune_empty(x) for x in obj]
    return obj


def _compact_cand(c: dict) -> dict:
    trimmed = copy.deepcopy(c)
    opt = trimmed.get("options_flow")
    if isinstance(opt, dict):
        opt.pop("chain_quotes", None)
    pb = trimmed.get("options_playbook")
    if isinstance(pb, dict):
        pb.pop("steps", None)
    met = trimmed.get("metrics")
    if isinstance(met, dict):
        met.pop("recent_ohlc", None)
    sec = trimmed.get("sec")
    if isinstance(sec, dict) and isinstance(sec.get("form4_transactions"), list):
        txs = sec["form4_transactions"]
        disc = [t for t in txs if isinstance(t, dict) and t.get("is_discretionary")]
        sec["form4_transactions"] = (disc or txs)[:5]
    return _prune_empty(trimmed)


def _compact_json(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), default=str)


def analyst_prompt(c: dict) -> str:
    b = int(c["bucket"])
    if b == 4:
        spec = specs / "etf-macro-analyst.md"
    elif b == 3:
        spec = specs / "forensic-fundamental-analyst.md"
    else:
        spec = specs / "catalyst-swing-analyst.md"
    hz = c.get("horizon") or HORIZON[b]
    one = {"run_date": payload.get("run_date"), "macro": payload.get("macro"), "buckets": {f"bucket_{b}": [_compact_cand(c)]}}
    extra_skill = f", plus `{forensics_skill}`" if b != 4 else ""
    return (
        f"Follow the role spec in `{spec}` exactly (read it first){extra_skill} and the standing rules in "
        f"`{rules}`. Research ONE candidate: {c['ticker']} ({c['direction']}, Bucket {b}, {hz}).\n"
        "Do not edit any file. Return, via finish, your `#### Evidence — TICKER` section followed by the card "
        "(or the `DROPPED: TICKER — reason` line), in the exact output format of the spec.\n\n"
        "# candidates JSON\n```json\n" + _compact_json(one) + "\n```\n"
    )


async def analyst(c: dict):
    async with sem:
        tier = "inherit" if int(c["bucket"]) == 3 else "flash"
        for attempt in (1, 2):
            try:
                text = await agent(analyst_prompt(c), schema={"type": "string"},
                                   role=f"Analyst {c['ticker']} (B{c['bucket']} {c['direction']})",
                                   type_name="self", model=tier)
                if text and text.strip():
                    return c, True, text
            except Exception as exc:  # one retry, then the candidate is listed as write-up failed
                log(f"warning: analyst pass {attempt} failed for {c['ticker']}: {exc}")
        return c, False, ""


async def open_picks_check():
    if not open_picks:
        return None
    spec = specs / "open-picks-checker.md"
    try:
        text = await agent(
            f"Follow the role spec in `{spec}` exactly (read it first). Do not edit any file. Return the bullets "
            "via finish.\n\n# open picks JSON\n```json\n"
            + _compact_json({"run_date": run_date, "open_picks": open_picks}) + "\n```\n",
            schema={"type": "string"}, role="Open Picks News Check", type_name="self", model="flash")
    except Exception as exc:
        log(f"warning: open-picks check failed: {exc}")
        return "The open picks could not be checked for news today."
    ids = ",".join(str(p["id"]) for p in open_picks if p.get("id") is not None)
    if ids:
        await run_cli(["mark-picks-checked", "--ids", ids, "--date", run_date], "Mark open picks checked", check=False)
    return text.strip()


async def portfolio_review():
    if not has_portfolio:
        return None
    spec = specs / "portfolio-analyst.md"
    port_data = json.loads(portfolio_json.read_text(encoding="utf-8"))
    brief_input = copy.deepcopy({
        "run_date": run_date,
        "macro": payload.get("macro"),
        "portfolio": {
            k: port_data[k]
            for k in ("account_label", "csv_as_of", "orders_source", "taxable_account", "core_min_usd", "summary",
                      "risk_diagnostics", "core_positions", "small_cleanup_groups")
            if k in port_data
        },
    })
    for pos in (brief_input.get("portfolio") or {}).get("core_positions") or []:
        if isinstance(pos, dict) and isinstance(pos.get("options_flow"), dict):
            pos["options_flow"].pop("chain_quotes", None)
    try:
        text = await agent(
            f"Follow the role spec in `{spec}` exactly (read it first). Do not edit any file. Return the "
            "Markdown body for `## Portfolio Action Plan` via finish (no `#`, `##`, or `###` headings).\n\n"
            "# portfolio JSON\n```json\n" + _compact_json(brief_input) + "\n```\n",
            schema={"type": "string"}, role="Portfolio Action Plan Analyst", type_name="self", model="flash")
        if text and text.strip():
            return text.strip()
    except Exception as exc:
        log(f"warning: portfolio analyst failed (using deterministic fallback): {exc}")
    if portfolio_fallback_md.exists():
        return portfolio_fallback_md.read_text(encoding="utf-8").strip()
    return None


portfolio_html_args = ["--portfolio", portfolio_json] if has_portfolio else []

if not written:
    check_text, port_text = await parallel(
        ["open_picks", "portfolio"],
        lambda k: open_picks_check() if k == "open_picks" else portfolio_review(),
    )
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(plain_page("No stocks passed today's screen, so there are no new research ideas today.",
                                      payload, check_text, port_text, assessment_text, reminders_text), encoding="utf-8")
    await run_cli(["validate-report", "--report", report_path, "--candidates", candidates_path], "Validate empty brief")
    await run_cli(["export-tos", "--report", report_path, "--candidates", candidates_path, *portfolio_html_args,
                   "--output-dir", reports_dir], "Export thinkorswim watchlist and thinkScript overlay", check=False)
    await run_cli(["render-html", "--report", report_path, "--candidates", candidates_path, *portfolio_html_args],
                  "Render HTML dashboard")
    await run_cli(["mark-closes-reported", "--candidates", candidates_path, "--date", run_date],
                  "Mark reported closes", check=False)
    await log_run("screen_empty", universe=universe_n, with_bars=with_bars_n, candidates=0, grade_failed=grade_failed)
    await run_cli(["notify", "--report", report_path, *portfolio_html_args, *dry_run_args], "Dispatch daily mobile digest")
    log(f"Daily scan complete (screen empty): {report_path}")
else:
    tasks_stage2 = [*written, "__OPEN_PICKS__", "__PORTFOLIO__"]
    results = await parallel(
        tasks_stage2,
        lambda item: open_picks_check() if item == "__OPEN_PICKS__" else (
            portfolio_review() if item == "__PORTFOLIO__" else analyst(item)
        ),
    )
    outs, check_text, port_text = results[:-2], results[-2], results[-1]
    failed = [c for c, ok, _ in outs if not ok]
    good = [(c, t) for c, ok, t in outs if ok]
    if not good:
        await log_run("error", failed_step="write-ups", candidates=len(cands), grade_failed=grade_failed)
        raise RuntimeError("Every analyst pass failed; no brief written.")

    # -----------------------------------------------------------------------------------------------------------
    phase("Stage 2.5: Structured Bull vs. Bear Debate")
    debate_targets = [(c, t) for c, t in good if "### [" in t]

    async def debater(pair):
        c, analyst_text = pair
        side_role = "Bear Prosecutor" if str(c.get("direction", "")).upper() == "LONG" else "Bull Defender"
        b = int(c["bucket"])
        one = {"run_date": payload.get("run_date"), "macro": payload.get("macro"), "buckets": {f"bucket_{b}": [_compact_cand(c)]}}
        prompt = (
            f"Follow the role spec in `{specs / 'devil-advocate-debater.md'}` exactly (read it first) and the standing "
            f"rules in `{rules}`. Act as the {side_role} against the analyst's draft card for {c['ticker']} "
            f"({c['direction']}, Bucket {b}). Do not edit any file. Return your `#### Adversarial Debate — {c['ticker']}` "
            "block via finish.\n\n# Analyst Draft & Evidence\n"
            + analyst_text
            + "\n\n# Candidate JSON\n```json\n"
            + _compact_json(one)
            + "\n```\n"
        )
        async with sem:
            try:
                text = await agent(
                    prompt,
                    schema={"type": "string"},
                    role=f"Debater {c['ticker']} ({side_role})",
                    type_name="self",
                    model="flash",
                )
                return id(c), (text or "").strip()
            except Exception as exc:
                log(f"warning: Stage 2.5 debate failed for {c['ticker']}: {exc}")
                return id(c), ""

    debate_by_id: dict[int, str] = {}
    if debate_targets:
        debate_results = await parallel(debate_targets, debater)
        debate_by_id = {cid: txt for cid, txt in debate_results if txt}
        if debate_by_id:
            (work_dir / "debate_notes.md").write_text("\n\n".join(debate_by_id.values()) + "\n", encoding="utf-8")
        log(f"Completed Stage 2.5 Bull/Bear debate on {len(debate_by_id)} of {len(debate_targets)} draft cards")

    # -----------------------------------------------------------------------------------------------------------
    phase("Stage 3: Adversarial Risk Critic & Deterministic Validation")
    # The critic's JSON: only candidates that survived Stage 2 with a draft card, with the full scorecard
    # minus the figures that judge shorts against holding IWM (fork review item 6).
    draft_good = [(c, t) for c, t in good if "### [" in t]
    dropped_by_analyst = []
    for c, t in good:
        if "### [" not in t:
            dm = re.search(r"^DROPPED:\s*(.+)$", t, re.MULTILINE)
            reason = dm.group(1).strip() if dm else "no card written"
            dropped_by_analyst.append(f"{c['ticker']} (Bucket {c['bucket']}): dropped by the analyst: {reason}")
    keep = {id(c) for c, _ in draft_good}
    view = dict(payload, buckets={k: [_compact_cand(c) for c in (v or []) if id(c) in keep] for k, v in payload["buckets"].items()})
    sc = json.loads(json.dumps(view.get("scorecard") or {}))
    for entry in (sc.get("buckets") or {}).values():
        if isinstance(entry, dict):
            for k in ("pct_beat", "n_beat", "mean_excess"):
                entry.pop(k, None)
            if isinstance(entry.get("short"), dict):
                entry["short"].pop("mean", None)
            cur = entry.get("current_setup")
            if isinstance(cur, dict):
                entry["current_setup"] = {k: cur.get(k) for k in ("since", "since_text") if k in cur}
    view["scorecard"] = sc
    critic_json = work_dir / "critic_view.json"
    critic_json.write_text(_compact_json(view), encoding="utf-8")

    parts = ["# Analyst write-ups (surviving draft cards only)\n\nOne per surviving candidate: the analyst's "
             "evidence notes, draft card, and Stage 2.5 adversarial debate.\n"]
    for c, t in draft_good:
        b_i = int(c["bucket"])
        who = (
            "ETF & Multi-Asset Analyst"
            if b_i == 4
            else ("Forensic Fundamental Analyst" if b_i == 3 else "Catalyst & Swing Analyst")
        )
        debate_txt = debate_by_id.get(id(c), "")
        parts.append(f"\n## {c['ticker']} ({c['direction']}, Bucket {c['bucket']}) — {who}\n{t}\n"
                     + (f"\n{debate_txt}\n" if debate_txt else ""))
    writeups = "".join(parts)
    (work_dir / "analyst_writeups.md").write_text(writeups, encoding="utf-8")

    rejected_lines = dropped_by_analyst + [
        f"{c['ticker']} (Bucket {c['bucket']}): write-up failed (the analyst pass failed twice), so it "
        "was not reviewed today." for c in failed
    ] + [
        f"{c['ticker']} (Bucket {c['bucket']}): not written up: over today's write-up cap "
        "(lower screen score)." for c in over
    ]
    open_file = work_dir / "open_picks_check.md"
    open_file.write_text(check_text or "", encoding="utf-8")
    portfolio_file = work_dir / "portfolio_action_plan.md"
    portfolio_file.write_text(port_text or "", encoding="utf-8")

    async def repair_and_validate() -> tuple:
        rep_args = ["repair-report", "--report", report_path, "--candidates", candidates_path]
        for ln in rejected_lines:
            rep_args += ["--rejected", ln]
        if check_text:
            rep_args += ["--open-picks-file", open_file]
        if port_text:
            rep_args += ["--portfolio-file", portfolio_file]
        if assessment_text:
            rep_args += ["--assessment-file", assessment_file]
        if reminders_text:
            rep_args += ["--reminders-file", reminders_file]
        _, notes_out, _ = await run_cli(rep_args, "Repair report (code-written levels, figure check, per-card cut)")
        notes = json_tail(notes_out) or {}
        if notes.get("dropped"):
            log("Cards cut by the page's own checks:", [f"{d['ticker']} (B{d['bucket']})" for d in notes["dropped"]])
        if notes.get("flagged"):
            log("Figures flagged for the reader:", notes["flagged"])
        rc, out, _ = await run_cli(["validate-report", "--report", report_path, "--candidates", candidates_path],
                                   "Validate daily report against facts and invariants", check=False)
        res = json_tail(out) or {"ok": False, "cards_checked": 0, "errors": ["validator printed nothing"]}
        return rc == 0, res

    critic = agent(
        f"Follow the role spec in `{specs / 'risk-critic.md'}` exactly (read it first) and the standing rules in "
        f"`{rules}`. You are the Stage 3 risk critic for {run_date}.",
        schema={"type": "string"}, role="Risk Critic & Report Finalizer", type_name="self")
    critic_prompt = (
        f"Read the day's candidates JSON (only the written-up candidates, with the scorecard) at `{critic_json}` and "
        f"the do_not_trade list in `{repo_root / 'config' / 'universe.yaml'}`. Falsify the analysts' work below and "
        f"write the final brief to `{report_path}` in the spec's exact format, including `## Plain-English Summary`, "
        "`## Prior-Day Recommendation Accuracy Review` (from `previous_day_accuracy`, including "
        "`closed_since_last_brief`), `## Regime & Scorecard`, `## Investing Recommendations (Long)`, "
        "`## Short Recommendations` and `## Rejected / Filtered Candidates`. Do not write the Ref Price, Entry Zone, "
        "or How to Lay This Trade lines: the program writes them. Return a short summary via finish.\n\n" + writeups
    )
    ok, res, critic_skipped = False, {}, False
    try:
        summary = await critic(critic_prompt)
        log("Risk critic summary:", summary)
        if report_path.exists():
            ok, res = await repair_and_validate()
            if not ok:
                errs = "\n".join(f"- {e}" for e in res.get("errors", []))
                log("Validator errors; asking the critic for one fix pass:", res.get("errors"))
                await critic(f"The validator rejected `{report_path}`. Fix exactly these errors, rewrite the whole "
                             f"brief to the same path, and return a short summary.\n\n# Validator errors to fix\n{errs}\n")
                ok, res = await repair_and_validate()
    except Exception as exc:
        log(f"warning: risk critic failed: {exc}")

    if not ok:
        # No usable critic brief: publish the analysts' own cards, marked not reviewed (levels written by code).
        longs, shorts, dropped = [], [], []
        for c, t in good:
            at = t.find("### [")
            if at < 0:
                m = re.search(r"^DROPPED:\s*(.+)$", t, re.MULTILINE)
                dropped.append(f"- {c['ticker']} (Bucket {c['bucket']}): dropped by the analyst: "
                               f"{m.group(1).strip() if m else 'no card written'}")
                continue
            card = re.sub(r"^#{1,2}\s.*$", "", t[at:], flags=re.MULTILINE).strip()
            nl = card.find("\n")
            card = (card[:nl] + "\n- **Review**: Not reviewed by the critic today: this is the analyst's card."
                    + card[nl:]) if nl > 0 else card
            (shorts if card.startswith("### [SHORT]") else longs).append(card)
        if longs or shorts:
            critic_skipped = True
            report_path.write_text(
                plain_page("The final review step did not finish today, so these cards are the analysts' write-ups, "
                           "not reviewed by the critic. Their prices and levels are written by the program from the "
                           "screen data, and they are recorded and graded as usual.", payload)
                .replace("No Investing (Long) setups today.", "\n\n".join(longs) or "No Investing (Long) setups today.")
                .replace("No Short setups today.", "\n\n".join(shorts) or "No Short setups today.")
                + ("\n## Rejected / Filtered Candidates\n" + "\n".join(dropped) + "\n" if dropped else ""),
                encoding="utf-8")
            ok, res = await repair_and_validate()

    if not ok:
        await log_run("failed_checks", universe=universe_n, with_bars=with_bars_n, candidates=len(cands),
                      grade_failed=grade_failed, note="; ".join(res.get("errors", []))[:500])
        raise RuntimeError(f"Report failed validation: {res.get('errors')}")

    cards = int(res.get("cards_checked") or 0)
    if cards:
        await run_cli(["record-ledger", "--report", report_path, "--candidates", candidates_path, "--date", run_date,
                       "--model-id", MODEL_LABEL], "Record verified signals into SQLite ledger")
    banner_args = ["--banner", "The critic review did not finish today: these are the analysts' cards, not reviewed."] \
        if critic_skipped else []
    await run_cli(["export-tos", "--report", report_path, "--candidates", candidates_path, *portfolio_html_args,
                   "--output-dir", reports_dir], "Export thinkorswim watchlist and thinkScript overlay", check=False)
    await run_cli(["render-html", "--report", report_path, "--candidates", candidates_path, *portfolio_html_args, *banner_args],
                  "Render graphic HTML web dashboard for daily report")
    await run_cli(["mark-closes-reported", "--candidates", candidates_path, "--date", run_date],
                  "Mark reported closes", check=False)
    await log_run("brief" if cards else "all_rejected", universe=universe_n, with_bars=with_bars_n,
                  candidates=len(cands), cards=cards,
                  calls=len(written) + len(debate_targets) + 1 + (1 if open_picks else 0) + (1 if has_portfolio else 0),
                  critic_skipped=critic_skipped, grade_failed=grade_failed)
    await run_cli(["notify", "--report", report_path, *portfolio_html_args, *dry_run_args], "Dispatch daily mobile digest")
    _, chk, _ = await run_cli(["selfcheck"], "Pipeline self-check", check=False)
    log("Self-check:\n" + chk)
    log(f"Daily scan complete: {report_path} ({cards} cards)")
